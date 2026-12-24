from __future__ import annotations

import asyncio
import json
import re
import secrets
import string
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

from raven.core.agent.registry import AgentRegistry
from raven.core.agents.orchestrator import AgentOrchestrator
from raven.core.auth import RBAC, Permission, Role
from raven.core.cache.llm_cache import LLMCache
from raven.core.cache.rate_limiter import InMemoryRateLimiter, RedisRateLimiter
from raven.core.cache.redis_client import RedisClient
from raven.core.cache.session_store import SessionStore
from raven.core.circuit_breaker import CircuitBreaker, CircuitBreakerOpenError
from raven.core.config import settings
from raven.core.context_window import ContextWindowConfig, ContextWindowManager
from raven.core.events import EventBus
from raven.core.features import FeatureFlags
from raven.core.gateway.channel_manager import ChannelManager
from raven.core.gateway.commands.base import CommandContext
from raven.core.gateway.commands.registry import CommandRegistry
from raven.core.gateway.health_monitor import HealthMonitor
from raven.core.gateway.mcp_bridge import MCPBridge
from raven.core.gateway.message_processor import MessageProcessor, usage_line
from raven.core.gateway.task_orchestrator import TaskOrchestrator
from raven.core.services import Chunker, EntityExtractor
from raven.core.services.persister import get_persister
from raven.core.workspace import workspace_root

if TYPE_CHECKING:
    from raven.channels.base import BaseChannel
from raven.core.asyncdb import is_postgres_dsn
from raven.core.audit import audit_logger
from raven.core.channel_guardian import ChannelGuardian
from raven.core.failover import ModelFailover
from raven.core.llm import LLMRouter
from raven.core.logging import bind_context, clear_context, get_correlation_id, set_correlation_id
from raven.core.metrics import MetricsServer, metrics
from raven.core.models import IncomingMessage, Message
from raven.core.outbox import Outbox
from raven.core.plugin_loader import PluginLoader
from raven.core.sandbox import Sandbox, get_sandbox_config
from raven.core.security.context_filter import ContextVisibility, filter_context_by_visibility, redact_pii
from raven.core.security.rate_limiter import RateLimiter
from raven.core.security.sandbox_policy import (
    MAIN_SESSION_POLICY,
    get_policy_for_channel,
)
from raven.core.self_heal import self_healer
from raven.core.skills import Skill, skills_registry
from raven.core.task_engine.store import TaskStore
from raven.core.tracing import TracingManager, get_tracer

PREFS_PLUGIN_ID = "gateway:prefs"
PREF_CACHE_MAX = 2048


def orchestrator_report(
    emitter: Any,
    result: Any,
    *,
    verbose: bool,
    trace: bool,
    usage_mode: str,
) -> str:
    """What `/verbose`, `/trace` and `/usage` add to a profile run, from what it recorded.

    The status stream itself is left alone: the console renders it over the websocket, and the
    preference is about the chat text. Sent after the answer, in its own message, so the stored
    history keeps only what the model said."""
    lines: list[str] = []
    if verbose:
        for entry in emitter.events:
            if entry.get("event") in ("tool_call", "tool_result"):
                profile = entry.get("profile", "")
                detail = entry.get("detail", "")
                lines.append(f"[{profile}] {detail}")
    if trace:
        lines.append(f"[trace {result.iterations} iterations | {result.duration:.1f}s | {result.tokens_used} tokens]")
    usage = usage_line(usage_mode, {"total": result.tokens_used}, rounds=result.iterations)
    if usage:
        lines.append(usage)
    return "\n".join(lines)


class Gateway:
    def __init__(self, db: Any, plugin_loader: PluginLoader, redis_url: str | None = None):
        self.db = db
        self._redis_url = redis_url
        self._redis_client: RedisClient | None = None
        self._session_store: SessionStore | None = None
        self._llm_cache: LLMCache | None = None
        self.llm = LLMRouter()
        self.failover = ModelFailover(self.llm)
        self.plugin_loader = plugin_loader
        self.channels = ChannelManager()
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._bg_semaphore = asyncio.Semaphore(100)
        self._running = False
        self.registry = AgentRegistry(db, self.llm, plugin_loader.tools)
        self.sandbox = Sandbox(get_sandbox_config())
        self._skill_dirs: list[str] = []
        self._monitor_engine: Any = None
        self._rbac = RBAC()
        self._message_cb = CircuitBreaker("gateway.handle_message", failure_threshold=5, recovery_timeout=30.0)
        self._guardian = ChannelGuardian(on_channel_dead=self._on_channel_dead)
        self.mcp = MCPBridge(send_fn=self._send)
        self._metrics_server = MetricsServer(port=settings.metrics_port)
        self.event_bus = EventBus()
        self.features = FeatureFlags.get()
        self._tracing = TracingManager(service_name="raven-gateway", otlp_endpoint=settings.otlp_endpoint or None)
        self._tracer = get_tracer("raven.gateway")
        self._outbox = Outbox(self._outbox_path(), self._send_now)
        self._send_semaphores: dict[str, asyncio.Semaphore] = {}
        self._send_cbs: dict[str, CircuitBreaker] = {}
        self._prefs: OrderedDict[str, dict[str, str]] = OrderedDict()
        self._send_state_lock = asyncio.Lock()
        self._prefs_lock = threading.Lock()

        self._ctxmgr: ContextWindowManager | None = None
        if settings.context_window_enabled and settings.context_window_max_tokens > 0:
            ctx_cfg = ContextWindowConfig(
                max_tokens=settings.context_window_max_tokens,
                warning_threshold=settings.context_window_warning_threshold,
                summarization_threshold=settings.context_window_summarization_threshold,
                hard_limit_threshold=settings.context_window_hard_limit,
                reserved_tokens=settings.context_window_reserved_tokens,
                sliding_window_size=settings.context_window_sliding_size,
            )
            self._ctxmgr = ContextWindowManager(self.llm, ctx_cfg)
        self.tasks = TaskOrchestrator(
            db=self.db,
            llm=self.llm,
            mcp_pool=self.mcp.pool,
            send_notification=self._send,
            event_bus=self.event_bus,
        )
        self._health = HealthMonitor(
            db_check=self.db.health_check,
            llm_check=self._llm_health_check,
            db_restart=self._db_restart,
            llm_restart=self._llm_restart,
        )
        self._llm_health_last_check = 0.0
        self._llm_health_result = True
        self._llm_health_ttl = 60.0
        self._rate_limiter = RateLimiter()
        self._redis_rate_limiter: RedisRateLimiter | None = None
        self._init_stores()
        self._extractor = EntityExtractor(llm_provider=self.llm)
        self._chunker = Chunker(max_chars=800, overlap=100)
        self._persister = get_persister()
        self.commands = CommandRegistry()
        self._register_commands()
        from raven.tools.register_all import create_tool_registry

        self._agent_orchestrator = AgentOrchestrator(
            llm=self.llm,
            tool_registry=create_tool_registry(),
            send_fn=lambda data: self._send("webchat", "orchestrator", data, streaming=True),
            max_total_iterations=50,
            max_handoffs=5,
        )
        self._message_processor = MessageProcessor(
            db=self.db,
            registry=self.registry,
            channels=self.channels,
            ctxmgr=self._ctxmgr,
            metrics=metrics,
            send_fn=self._send,
            get_pref_fn=self.get_pref,
        )

    async def set_pref(self, channel: str, user_id: str, key: str, value: str) -> None:
        """A preference has to outlive the process and stay bounded: this dict used to grow one
        entry per user with nothing evicting it, and a restart quietly reset everyone."""
        await self.db.save_plugin_state(PREFS_PLUGIN_ID, f"{channel}:{user_id}:{key}", value)
        self._cache_pref(channel, user_id, key, value)

    def _cache_pref(self, channel: str, user_id: str, key: str, value: str) -> None:
        with self._prefs_lock:
            entry = self._prefs.setdefault(f"{channel}:{user_id}", {})
            entry[key] = value
            self._prefs.move_to_end(f"{channel}:{user_id}")
            while len(self._prefs) > PREF_CACHE_MAX:
                self._prefs.popitem(last=False)

    async def get_pref(self, channel: str, user_id: str, key: str, default: str = "") -> str:
        holder = f"{channel}:{user_id}"
        with self._prefs_lock:
            cached = self._prefs.get(holder)
            if cached is not None and key in cached:
                self._prefs.move_to_end(holder)
                return cached[key]
        stored = await self.db.get_plugin_state(PREFS_PLUGIN_ID, f"{holder}:{key}")
        if stored is None:
            return default
        self._cache_pref(channel, user_id, key, str(stored))
        return str(stored)

    def _outbox_path(self) -> str:
        db_path: Any = getattr(self.db, "db_path", None)
        if db_path:
            if is_postgres_dsn(str(db_path)):
                return str(db_path)
            return str(Path(db_path).parent / "outbox.db")
        return str(settings.resolved_data_dir / "outbox.db")

    async def register_channel(self, channel: BaseChannel):
        await self.channels.register(channel)
        self._guardian.register(channel)
        await self.event_bus.publish("channel.registered", channel_id=channel.channel_id)

    def load_skills(self, skills_path: str | None = None):
        from pathlib import Path

        paths = [skills_path] if skills_path else []
        base = Path(__file__).parent.parent.parent
        ws = base / "workspace" / "skills"
        if ws.exists():
            paths.append(str(ws))
        for p in paths:
            skills_registry.register_from_dir(Path(p))

    def register_skill(self, skill: Skill):
        skills_registry.register(skill)

    def _init_stores(self) -> None:
        from raven.core.monitor.store import MonitorStore
        from raven.core.routine.store import RoutineStore

        self._monitor_store = MonitorStore(self.db.db_path)
        self._routine_store = RoutineStore(self.db.db_path)

    async def _extract_and_store(self, text: str, channel: str, user_id: str) -> None:
        try:
            result = await self._extractor.extract(text)
            if not result.entities:
                return
            chunks = self._chunker.chunk(text, strategy="semantic")
            doc_id = await self._persister.insert(
                "messages",
                {
                    "channel": channel,
                    "user_id": user_id,
                    "text": text[:500],
                    "entity_count": len(result.entities),
                    "chunk_count": len(chunks.chunks),
                },
            )
            for entity in result.entities:
                await self._persister.insert(
                    "entities",
                    {
                        "doc_id": doc_id,
                        "text": entity.text,
                        "label": entity.label,
                        "score": entity.score,
                    },
                )
        except Exception as exc:
            logger.debug("[services] extract_and_store failed: {}", exc)

    def _register_commands(self) -> None:
        from raven.core.gateway.commands.agent import AgentCommand, AgentStatusCommand
        from raven.core.gateway.commands.code import CodeCommand
        from raven.core.gateway.commands.compact import CompactCommand
        from raven.core.gateway.commands.help import HelpCommand
        from raven.core.gateway.commands.mcp import MCPCommand
        from raven.core.gateway.commands.monitor import MonitorCommand
        from raven.core.gateway.commands.new_session import NewSessionCommand
        from raven.core.gateway.commands.reset import ResetCommand
        from raven.core.gateway.commands.routine import RoutineCommand
        from raven.core.gateway.commands.settings import (
            ActivationCommand,
            RestartCommand,
            ThinkCommand,
            TraceCommand,
            UsageCommand,
            VerboseCommand,
        )
        from raven.core.gateway.commands.skills import SkillsCommand
        from raven.core.gateway.commands.status import StatusCommand
        from raven.core.gateway.commands.task import TaskCommand
        from raven.core.gateway.commands.voice import VoiceCommand

        self.commands.register(AgentCommand(self))
        self.commands.register(AgentStatusCommand(self))
        self.commands.register(StatusCommand(self))
        self.commands.register(NewSessionCommand(self))
        self.commands.register(ResetCommand(self))
        self.commands.register(CompactCommand(self))
        self.commands.register(ThinkCommand(self))
        self.commands.register(VerboseCommand(self))
        self.commands.register(TraceCommand(self))
        self.commands.register(UsageCommand(self))
        self.commands.register(RestartCommand(self))
        self.commands.register(ActivationCommand(self))
        self.commands.register(HelpCommand(self))
        self.commands.register(SkillsCommand(self))
        self.commands.register(TaskCommand(self))
        self.commands.register(MCPCommand(self))
        self.commands.register(MonitorCommand(self))
        self.commands.register(CodeCommand(self))
        self.commands.register(RoutineCommand(self))
        self.commands.register(VoiceCommand(self))
        self._register_artifact_commands()

    def _register_artifact_commands(self) -> None:
        from raven.core.artifacts import get_artifact_manager
        from raven.core.artifacts.commands import BundleCommandHandler

        root = workspace_root()
        try:
            self._artifact_root = root
            manager = get_artifact_manager(cwd=root)
            for index in manager.commands_index():
                self.commands.register(BundleCommandHandler(self, manager.load_command(index), manager))
        except Exception as e:
            logger.warning("Artifact commands not loaded: {}", e)

    async def start(self):
        if self._running:
            raise RuntimeError("Gateway already running")
        self.registry.setup_defaults()
        channel_count = len(await self.channels.list_ids())
        logger.info("Starting gateway with {} channels, {} agents", channel_count, len(self.registry.list_agents()))
        self._running = True
        started: list[str] = []

        if self._redis_url:
            logger.info("redis_url_configured_attempting_connection")
            self._redis_client = RedisClient(url=self._redis_url)
            is_connected = await self._redis_client.connect()
            if is_connected:
                logger.info("redis_connected_enabling_distributed_features")
                self._session_store = SessionStore(self._redis_client, ttl=3600)
                self._llm_cache = LLMCache(self._redis_client, ttl=300)
                self.llm = LLMRouter(llm_cache=self._llm_cache)
                self.failover = ModelFailover(self.llm)
                self._propagate_llm()
                self._redis_rate_limiter = RedisRateLimiter(self._redis_client, InMemoryRateLimiter())
            else:
                logger.warning("redis_connection_failed_falling_back_to_in_memory")
        else:
            logger.info("redis_not_configured_using_in_memory")

        try:
            await self._metrics_server.start()
            started.append("metrics")
            await self._tracing.start()
            started.append("tracing")
            await self.tasks.start()
            started.append("tasks")
            await self.channels.start_all()
            started.append("channels")
            self.load_skills()
            self._register_skill_handlers()
            self._health.register_checks()
            self_healer.start()
            await self.mcp.start(plugin_loader=self.plugin_loader)
            started.append("mcp")
            await self._guardian.start()
            await self._outbox.start()
            started.append("outbox")
            await self.event_bus.publish("gateway.started", channels=channel_count)
        except Exception:
            logger.error("Gateway start failed, rolling back {} components", len(started))
            await self._partial_stop(started)
            self._running = False
            raise

    async def _partial_stop(self, components: list[str]) -> None:
        if self._redis_client:
            try:
                await self._redis_client.disconnect()
            except Exception as e:
                logger.debug("redis stop during rollback: {}", e)
        if "guardian" in components:
            try:
                await self._guardian.stop()
            except Exception as e:
                logger.debug("guardian stop during rollback: {}", e)
        if "outbox" in components:
            try:
                await self._outbox.stop()
            except Exception as e:
                logger.debug("outbox stop during rollback: {}", e)
        if "mcp" in components:
            try:
                await self.mcp.stop()
            except Exception as e:
                logger.debug("mcp stop during rollback: {}", e)
        if "channels" in components:
            try:
                await self.channels.stop_all()
            except Exception as e:
                logger.debug("channels stop during rollback: {}", e)
        if "tasks" in components:
            try:
                await self.tasks.stop()
            except Exception as e:
                logger.debug("tasks stop during rollback: {}", e)
        if "tracing" in components:
            try:
                await self._tracing.stop()
            except Exception as e:
                logger.debug("tracing stop during rollback: {}", e)
        if "metrics" in components:
            try:
                await self._metrics_server.stop()
            except Exception as e:
                logger.debug("metrics stop during rollback: {}", e)

    async def stop(self):
        if not self._running:
            logger.warning("Gateway already stopped")
            return
        logger.info("Stopping gateway...")
        self._running = False
        await self.event_bus.publish("gateway.stopping")
        try:
            await self_healer.stop()
        except Exception as e:
            logger.warning("self-healer stop error: {}", e)
        for task in list(self._bg_tasks):
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
            self._bg_tasks.clear()
        try:
            await self._guardian.stop()
        except Exception as e:
            logger.warning("guardian stop error: {}", e)
        try:
            await self._outbox.stop()
        except Exception as e:
            logger.warning("outbox stop error: {}", e)
        if self._redis_client:
            try:
                await self._redis_client.disconnect()
            except Exception as e:
                logger.warning("redis disconnect error: {}", e)
        try:
            await self.tasks.stop()
        except Exception as e:
            logger.warning("tasks stop error: {}", e)
        try:
            await self.mcp.stop()
        except Exception as e:
            logger.warning("mcp stop error: {}", e)
        try:
            await self.channels.stop_all()
        except Exception as e:
            logger.warning("channels stop error: {}", e)
        try:
            await self._tracing.stop()
        except Exception as e:
            logger.warning("tracing stop error: {}", e)
        try:
            await self._metrics_server.stop()
        except Exception as e:
            logger.warning("metrics stop error: {}", e)
        try:
            await self._persister.close()
        except Exception as e:
            logger.warning("persister close error: {}", e)
        try:
            await self._monitor_store.close()
        except Exception as e:
            logger.warning("monitor store close error: {}", e)
        try:
            await self._routine_store.close()
        except Exception as e:
            logger.warning("routine store close error: {}", e)

    def _get_skill(self, name: str) -> Any:
        return skills_registry.get(name)

    def _register_skill_handlers(self):
        async def _morning_briefing(user_id: str, channel: str) -> str:
            try:
                monitors_info = ""
                monitors = await self._monitor_store.list_monitors(user_id=user_id)
                if monitors:
                    statuses = [
                        f"{m.name}[{m.type.value}]:{'🟢' if m.status.value == 'active' else '⏸'}" for m in monitors[:5]
                    ]
                    monitors_info = "Monitors: " + ", ".join(statuses)

                tstore = self.tasks._store if self.tasks._store else TaskStore(self.db.db_path)
                try:
                    tasks = await tstore.list_tasks(user_id=user_id, limit=5)
                finally:
                    if tstore is not self.tasks._store:
                        await tstore.close()
                tasks_info = ""
                if tasks:
                    pending = [t for t in tasks if t.status.value in ("pending", "running")]
                    tasks_info = f"Tasks: {len(pending)} pending of {len(tasks)} total"

                prompt = (
                    f"Generate a friendly morning briefing (2-3 paragraphs) for the user.\n"
                    f"{monitors_info}\n{tasks_info}\n"
                    f"Keep it concise and warm."
                )
                result = ""
                async for token in self.llm.complete_stream(
                    [{"role": "user", "content": prompt}],
                    model=settings.default_model,
                ):
                    result += token
                return result.strip() or "Good morning! Everything is running smoothly."
            except Exception as e:
                logger.error("Morning briefing error: {}", e)
                return "Good morning! I had trouble gathering your briefing. Everything appears to be running."

        skill = skills_registry.get("morning_briefing")
        if skill:
            skill._handler = _morning_briefing
            logger.info("Registered morning_briefing skill handler")

    async def _llm_health_check(self) -> bool:
        now = time.monotonic()
        if now - self._llm_health_last_check < self._llm_health_ttl:
            return self._llm_health_result
        try:
            result = await self.llm.complete([{"role": "user", "content": "ping"}], model=settings.default_model)
            healthy = bool(result.content)
        except Exception as e:
            logger.warning("LLM health check failed: {}", e)
            healthy = False
        self._llm_health_last_check = now
        self._llm_health_result = healthy
        return healthy

    async def _db_restart(self) -> None:
        await self.db.disconnect()
        await self.db.connect()

    async def _llm_restart(self) -> None:
        self.llm = LLMRouter()
        self.failover = ModelFailover(self.llm)
        self._propagate_llm()
        self._llm_health_last_check = 0.0

    def _propagate_llm(self) -> None:
        self.registry.llm = self.llm
        self.tasks._llm = self.llm
        self._extractor._llm = self.llm
        self._agent_orchestrator._llm = self.llm
        if self._ctxmgr is not None:
            self._ctxmgr._llm = self.llm

    async def handle_message(self, event: IncomingMessage):
        if not self._running:
            logger.warning("Gateway not running, dropping message from {}[{}]", event.channel, event.user_id)
            return
        if not get_correlation_id():
            set_correlation_id()
        cid = get_correlation_id()[:8]
        logger.info("[{}] Incoming message from {}[{}]: {}", cid, event.channel, event.user_id, event.text[:80])
        metrics.inc("messages_received", {"channel": event.channel})
        await self.event_bus.publish(
            "gateway.message_received",
            channel=event.channel,
            user_id=event.user_id,
            session_id=event.session_id or "",
        )
        with self._tracer.start_as_current_span("handle_message") as span:
            span.set_attribute("channel", event.channel)
            span.set_attribute("user_id", event.user_id)
            span.set_attribute("session_id", event.session_id or "")
            span.set_attribute("message_id", cid)

            if not await self._rate_limiter.check_rate_limit(event.channel, event.user_id, channel_type=event.channel):
                metrics.inc("messages_rate_limited", {"channel": event.channel, "reason": "rate_limiter"})
                await self._send(event.channel, event.session_id, "Please slow down.")
                return

            if not await self._guardian.check_rate_limit(event.channel, event.user_id):
                metrics.inc("messages_rate_limited", {"channel": event.channel, "reason": "guardian"})
                await self._send(event.channel, event.session_id, "Please slow down.")
                return

            if self._redis_rate_limiter and not await self._redis_rate_limiter.is_allowed(
                f"msg:{event.channel}:{event.user_id}", 30, 60
            ):
                metrics.inc("messages_rate_limited", {"channel": event.channel, "reason": "distributed"})
                await self._send(event.channel, event.session_id, "Please slow down.")
                return

            try:
                await self._message_cb.call(self._handle_message_inner, event, cid)
            except CircuitBreakerOpenError:
                logger.warning("[{}] Message rejected, circuit breaker open", cid)
                metrics.inc("message_errors", {"channel": event.channel, "reason": "circuit_breaker"})
                await self._send(event.channel, event.session_id, f"Service temporarily unavailable (ref: {cid}).")
            except Exception as e:
                logger.error("[{}] handle_message error: {}", cid, e)
                metrics.inc("message_errors", {"channel": event.channel, "reason": "handler"})
                await self._send(event.channel, event.session_id, f"Sorry, an error occurred (ref: {cid}).")

    async def _bg_task(self, coro: Any) -> asyncio.Task[None]:
        await self._bg_semaphore.acquire()
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task[None]) -> None:
            self._bg_tasks.discard(t)
            self._bg_semaphore.release()
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None:
                logger.error("Background task failed: {}", exc)

        task.add_done_callback(_done)
        return task

    async def _handle_message_inner(self, event: IncomingMessage, cid: str = ""):
        bind_context(channel_id=event.channel, user_id=event.user_id, session_id=event.session_id or "")
        # A generated 12-hex coding-session ID can look like a phone number. Preserve
        # only a complete, exact status/end command for routing; normal message/LLM
        # text still passes through PII redaction, even if the command is not handled.
        code_id_command = (
            event.model_copy()
            if re.fullmatch(r"/code\s+(?:status|end)\s+[0-9a-f]{12}", event.text.strip(), re.IGNORECASE)
            else None
        )
        event.text = redact_pii(event.text)
        try:
            logger.info("[{}] Processing message from {}[{}]", cid, event.channel, event.user_id)
            user = await self.db.find_or_create_user(event.channel, event.user_id)
            # The WebChat account has already been authenticated by its server. The local
            # channel user row defaults to "user" and must not silently promote a viewer.
            # A local ban still wins; other channels continue to use their own stored roles.
            if event.channel == "webchat" and event.authenticated_role is not None and user.get("role") != Role.BANNED:
                user = {**user, "role": event.authenticated_role}

            if not await self._is_user_allowed(event, user):
                return

            if not await self._enforce_sandbox_policy(event, user):
                return

            handled = await self._handle_command(code_id_command if code_id_command is not None else event, user)
            if handled:
                return

            intent_handled = await self._handle_intent(event)
            if intent_handled:
                return

            if not await self._is_activated(event):
                metrics.inc("messages_activation_skipped", {"channel": event.channel})
                return

            session_id = event.session_id or f"{event.channel}:{event.user_id}:default"
            agent_profile = user.get("agent_profile", "") if isinstance(user, dict) else ""
            if agent_profile in ("architect", "planner", "coder", "reviewer", "debugger", "qa"):
                await self._handle_with_orchestrator(event, session_id, agent_profile)
            else:
                await self._message_processor.process(event, session_id)
        finally:
            clear_context()

        _t = await self._bg_task(self._extract_and_store(event.text, event.channel, event.user_id))

    async def _is_activated(self, event: IncomingMessage) -> bool:
        """`/activation mention` (the default the command reports) means the agent answers when the
        bot is addressed; `/activation always` answers in a group whatever the addressee. Commands
        and intents are already handled by the time this runs, so nobody loses `/help`.

        A channel that records neither the chat type nor a mention is left alone: inventing an
        answer here would silence chats that used to be answered."""
        mode = await self.get_pref(event.channel, event.user_id, "activation_mode", "mention")
        if mode == "always":
            return True
        meta = event.metadata or {}
        if meta.get("chat_type") not in ("group", "supergroup", "channel"):
            return True
        return bool(meta.get("mentioned"))

    async def _handle_with_orchestrator(self, event: IncomingMessage, session_id: str, profile: str) -> None:
        from raven.core.agent.agent import THINK_INSTRUCTIONS
        from raven.core.agents.orchestrator import StatusEmitter

        channel_obj = await self.channels.get(event.channel)
        send_stream = getattr(channel_obj, "send_stream", None) if channel_obj else None
        verbose = await self.get_pref(event.channel, event.user_id, "verbose", "off") == "on"
        trace = await self.get_pref(event.channel, event.user_id, "trace", "off") == "on"
        usage_mode = await self.get_pref(event.channel, event.user_id, "usage_mode", "off")
        think_level = await self.get_pref(event.channel, event.user_id, "think_level", "high")
        context = {"additional_context": f"Channel: {event.channel}, User: {event.user_id}"}
        instruction = THINK_INSTRUCTIONS.get(think_level, "")
        if instruction:
            context["additional_context"] += "\n\n" + instruction

        async def send_status(data: str) -> None:
            if send_stream is not None:
                from contextlib import suppress

                with suppress(Exception):
                    await send_stream(session_id, data)

        emitter = StatusEmitter(send_status if send_stream is not None else None)
        full_tokens: list[str] = []

        def on_token(t: str) -> None:
            full_tokens.append(t)

        try:
            result = await self._agent_orchestrator.execute(
                query=event.text,
                context=context,
                profile_override=profile,
                on_token=on_token,
                status_emitter=emitter,
            )
            response_text = "".join(full_tokens) or result.content
            if send_stream is not None and response_text:
                await self._send(event.channel, session_id, response_text, streaming=True)
            elif response_text:
                await self._send(event.channel, session_id, response_text)
            self._message_processor.metrics.inc("messages_sent", {"channel": event.channel})
            report = orchestrator_report(
                emitter,
                result,
                verbose=verbose,
                trace=trace,
                usage_mode=usage_mode,
            )
            if report:
                await self._send(event.channel, session_id, report)
        except Exception as e:
            logger.error("Orchestrator error for {}[{}]: {}", event.channel, event.user_id, e)
            await self._send(event.channel, session_id, "An error occurred while processing your request.")

    def _apply_context_filter(self, event, user: dict[str, Any], text: str) -> str:
        visibility = ContextVisibility(settings.context_visibility)
        is_allowlisted = bool(user.get("is_allowed")) or settings.dm_policy == "open"
        return filter_context_by_visibility(text, visibility, is_allowlisted, user.get("id", ""))

    async def _enforce_sandbox_policy(self, event: IncomingMessage, user: dict[str, object]) -> bool:
        policy = get_policy_for_channel(event.channel)
        if policy is MAIN_SESSION_POLICY:
            return True
        if policy.allowed_tools is not None and len(policy.allowed_tools) == 0:
            logger.warning("[sandbox] Channel {} has empty allowed_tools — all actions blocked", event.channel)
            await self._send(event.channel, event.session_id, "Access denied: channel policy blocks all actions.")
            return False
        logger.debug("[sandbox] Policy '{}' enforced for channel {}", policy.name, event.channel)
        return True

    async def _handle_intent(self, event: IncomingMessage) -> bool:
        from raven.core.gateway.intents import handle_intent

        return await handle_intent(self, event)

    async def _record_pairing_request(self, event: IncomingMessage, user: dict[str, Any]) -> None:
        """Log that somebody wants in, and tell them nothing they can spend on themselves.

        The code is the operator's credential, not the stranger's: it only travels to the host,
        where `raven pairing list` shows it and `raven pairing approve <code>` turns it into access.
        A user who already has a live code keeps it, so nagging does not roll a new one.
        """
        if not user.get("pairing_code"):
            code = "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(6))
            await self.db.set_pairing_code(user["id"], code)
            await audit_logger.sensitive("pairing_request", event.user_id, user["id"], True)
            metrics.inc("pairing_requested", {"channel": event.channel})
        await self._send(
            event.channel,
            event.session_id,
            "Access request recorded. The operator approves it on this host: `raven pairing approve`.",
        )

    async def _is_user_allowed(self, event: IncomingMessage, user: dict[str, Any]) -> bool:
        policy = settings.dm_policy
        allow_from_raw = settings.channel_allow_from
        if allow_from_raw:
            try:
                allow_map = json.loads(allow_from_raw)
                channel_rules = allow_map.get(event.channel, [])
                if channel_rules and "*" not in channel_rules and event.user_id not in channel_rules:
                    metrics.inc("messages_blocked", {"channel": event.channel, "reason": "allowlist"})
                    await self._send(event.channel, event.session_id, "Access denied. You are not on the allowlist.")
                    return False
            except (json.JSONDecodeError, TypeError, AttributeError) as exc:
                logger.warning("Failed to parse channel_allow_from config: {}", exc)

        if policy == "closed" and not user.get("is_allowed"):
            metrics.inc("messages_blocked", {"channel": event.channel, "reason": "policy_closed"})
            await self._send(event.channel, event.session_id, "Access denied. You are not authorized.")
            return False

        if policy == "pairing" and not user.get("is_allowed"):
            await self._record_pairing_request(event, user)
            return False

        return True

    async def _handle_command(self, event: IncomingMessage, user: dict[str, Any]) -> bool:
        text = event.text.strip()
        if not text or not text.startswith("/"):
            return False
        parts = text.split()
        cmd_name = parts[0][1:].lower()
        args = parts[1:] if len(parts) > 1 else []
        ctx = CommandContext(event=event, user=user, args=args)
        return await self.commands.execute(cmd_name, ctx)

    async def _on_channel_dead(self, channel_id: str) -> None:
        channel = await self.channels.remove(channel_id)
        async with self._send_state_lock:
            self._send_semaphores.pop(channel_id, None)
            self._send_cbs.pop(channel_id, None)
        if channel:
            logger.error("Channel {} removed from gateway (dead)", channel_id)
            metrics.inc("channels_dead", {"channel": channel_id})
            try:
                await channel.stop()
            except Exception as e:
                logger.error("Error stopping dead channel {}: {}", channel_id, e)
        remaining = await self.channels.list_ids()
        if remaining:
            alert = f"[Alert] Channel '{channel_id}' is dead and has been removed. Remaining: {', '.join(remaining)}"
            logger.warning(alert)
            for cid in remaining:
                try:
                    await self._send(cid, f"alert:{cid}", alert)
                except Exception as e:
                    logger.debug("Failed to send dead-channel alert to {}: {}", cid, e)

    def _check_permission(self, user: dict[str, Any], permission: Permission) -> bool:
        role = user.get("role", "user")
        return self._rbac.has_permission(role, permission)

    async def _send(self, channel_id: str, session_id: str, text: str, streaming: bool = False):
        async with self._send_state_lock:
            cb = self._send_cbs.get(channel_id)
            if cb is None:
                cb = CircuitBreaker(
                    f"send:{channel_id}",
                    failure_threshold=settings.channel_send_failure_threshold,
                    recovery_timeout=settings.channel_send_recovery_timeout,
                )
                self._send_cbs[channel_id] = cb
        if not await cb.try_acquire():
            metrics.inc("send_circuit_open", {"channel": channel_id})
            if streaming or self._outbox is None or not self._outbox.healthy:
                logger.warning(
                    "Send circuit open for channel {} — dropping message (streaming or outbox unavailable)",
                    channel_id,
                )
                await self._guardian.record_error(channel_id)
                return
            logger.warning("Send circuit open for channel {}, enqueueing to outbox", channel_id)
            await self._guardian.record_error(channel_id)
            await self._outbox.enqueue(channel_id, session_id, text)
            return
        try:
            await self._send_now(channel_id, session_id, text, streaming)
            await cb.on_success()
        except Exception as e:
            metrics.inc("send_errors", {"channel": channel_id})
            await cb.on_failure()
            if streaming or self._outbox is None or not self._outbox.healthy:
                logger.error("Send failed for channel {}: {}", channel_id, e)
                await self._guardian.record_error(channel_id)
                return
            logger.warning("Send failed for channel {}, enqueueing to outbox: {}", channel_id, e)
            await self._guardian.record_error(channel_id)
            await self._outbox.enqueue(channel_id, session_id, text)

    async def _send_now(self, channel_id: str, session_id: str, text: str, streaming: bool = False):
        with self._tracer.start_as_current_span("send") as span:
            span.set_attribute("channel_id", channel_id)
            span.set_attribute("session_id", session_id)
            span.set_attribute("text_length", len(text))
            span.set_attribute("streaming", str(streaming))
            sem = self._send_semaphores.get(channel_id)
            if sem is None:
                async with self._send_state_lock:
                    sem = self._send_semaphores.get(channel_id)
                    if sem is None:
                        sem = asyncio.Semaphore(settings.channel_send_concurrency)
                        self._send_semaphores[channel_id] = sem
            timeout = settings.channel_send_timeout
            async with sem:
                channel = await self.channels.get(channel_id)
                if channel is None:
                    raise RuntimeError(f"Channel '{channel_id}' not found for send")
                if streaming:
                    send_stream = getattr(channel, "send_stream", None)
                    if send_stream:
                        await asyncio.wait_for(send_stream(session_id, text), timeout=timeout)
                        await self._guardian.record_success(channel_id)
                        return
                msg = Message(session_id=session_id, channel=channel_id, role="assistant", content=text)
                await asyncio.wait_for(channel.send(session_id, msg), timeout=timeout)
                await self._guardian.record_success(channel_id)

    def _clean_text(self, channel: str, text: str) -> str:
        if channel == "discord":
            text = re.sub(r"<@!?\d+>", "", text).strip()
        return text
