from __future__ import annotations

import asyncio
import contextvars
import json
import math
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self

from loguru import logger

from raven.core.agents.truthful_orchestrator import TruthfulResult
from raven.core.llm.protocol import LLMClientProtocol
from ravencode.api.client import AIOSClient
from ravencode.core.prompts import get_prompt
from ravencode.runtime.context import Conversation, MemoryStore
from ravencode.runtime.permissions import PermissionManager, default_deny_rules
from ravencode.runtime.question import QuestionError
from ravencode.runtime.tools import (
    execute_tool,
    get_tool_definitions,
    is_dangerous,
    set_permission_checker,
    smart_truncate,
)

# Runtime-only objects cannot be restored from a JSON session file.
_RUNTIME_CONFIG_FIELDS = frozenset({"event_emitter", "confirm_callback", "on_step", "on_message"})


# ---------------------------------------------------------------------------
# event system
# ---------------------------------------------------------------------------


@dataclass
class AgentEvent:
    type: str
    data: dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)


class EventEmitter:
    def __init__(self) -> None:
        self._handlers: dict[str, list[Callable[[AgentEvent], Awaitable[None]]]] = {}

    def on(self, event_type: str, handler: Callable[[AgentEvent], Awaitable[None]]) -> None:
        self._handlers.setdefault(event_type, []).append(handler)

    async def emit(self, event: AgentEvent) -> None:
        handlers = self._handlers.get(event.type, [])
        if len(handlers) <= 1:
            for handler in handlers:
                try:
                    await handler(event)
                except Exception as exc:
                    logger.exception("Event handler failed for {}: {}", event.type, exc)
            return
        results = await asyncio.gather(
            *(self._safe_handle(h, event) for h in handlers),
            return_exceptions=True,
        )
        for _h, res in zip(handlers, results, strict=True):
            if isinstance(res, Exception):
                logger.exception("Event handler failed for {}: {}", event.type, res)

    @staticmethod
    async def _safe_handle(handler: Callable[[AgentEvent], Awaitable[None]], event: AgentEvent) -> None:
        await handler(event)


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------


class AgentConfig:
    def __init__(
        self,
        max_steps: int = 30,
        max_tool_retries: int = 3,
        confirm_dangerous: bool = True,
        confirm_callback: Callable[[str, dict[str, Any]], Awaitable[bool]] | None = None,
        diff_preview: bool = True,
        proactive_scan: bool = True,
        structured_output: bool = False,
        memory_path: str | None = None,
        llm_timeout: int = 120,
        event_emitter: EventEmitter | None = None,
        on_step: Callable[[str, int], Awaitable[None]] | None = None,
        on_message: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        plan_mode: bool = False,
        permissions: PermissionManager | None = None,
        use_cache: bool = True,
        auto_format: bool = True,
        stream_tokens: bool = False,
        repo_map: bool = False,
        priority: str = "normal",
        auto_checkpoint: bool = True,
        token_cost: tuple[float, float] | None = None,
        git_context: bool = True,
    ):
        self.max_steps = max_steps
        self.max_tool_retries = max_tool_retries
        self.confirm_dangerous = confirm_dangerous
        self.confirm_callback = confirm_callback
        self.diff_preview = diff_preview
        self.proactive_scan = proactive_scan
        self.structured_output = structured_output
        self.memory_path = memory_path
        self.llm_timeout = llm_timeout
        self.event_emitter = event_emitter
        self.on_step = on_step
        self.on_message = on_message
        self.plan_mode = plan_mode
        self.permissions = permissions
        self.use_cache = use_cache
        self.auto_format = auto_format
        self.stream_tokens = stream_tokens
        self.repo_map = repo_map
        self.priority = priority
        self.auto_checkpoint = auto_checkpoint
        # Optional (input, output) USD per 1M tokens for cost estimation.
        self.token_cost = token_cost
        self.git_context = git_context

    @classmethod
    def safe(cls) -> Self:
        return cls(confirm_dangerous=True, diff_preview=True, proactive_scan=True, max_steps=30, repo_map=True)

    @classmethod
    def fast(cls) -> Self:
        return cls(confirm_dangerous=False, diff_preview=False, proactive_scan=False, max_steps=50, repo_map=True)

    @classmethod
    def autonomous(cls) -> Self:
        return cls(confirm_dangerous=False, diff_preview=True, proactive_scan=True, max_steps=100, repo_map=True)

    @classmethod
    def plan(cls) -> Self:
        return cls(
            plan_mode=True,
            confirm_dangerous=False,
            diff_preview=False,
            proactive_scan=True,
            max_steps=30,
            structured_output=True,
        )


# ---------------------------------------------------------------------------
# ReActAgent
# ---------------------------------------------------------------------------

_MAX_PARALLEL_TOOLS = 8

# Per-run bound on cached read-only tool results (FIFO eviction).
_TOOL_CACHE_MAX_ENTRIES = 64

# Non-"dangerous" tools that still change state the cache reflects.
_CACHE_INVALIDATING = frozenset({"create_artifact"})

_LLM_MAX_ATTEMPTS = 3

# Speculative pre-read: files mentioned in the task are read before the
# first LLM call (see _proactive_scan).
_FILE_HINT_RE = re.compile(
    r"[\w@./\\-]+\.(?:py|ts|tsx|js|jsx|mjs|go|rs|java|rb|php|c|h|cpp|hpp|cs|sh|sql|md|rst|json|ya?ml|toml|ini|cfg|txt)\b"
)
_PREREAD_MAX_FILES = 3
_PREREAD_MAX_CHARS_PER_FILE = 2000

# Errors that will never succeed on retry: bad request, auth, unknown model.
_LLM_PERMANENT_STATUS = {400, 401, 403, 404}


def _config_priority(name: str) -> float:
    from raven.core.llm.queue import PRIORITY_HIGH, PRIORITY_LOW, PRIORITY_NORMAL

    return {"high": PRIORITY_HIGH, "low": PRIORITY_LOW}.get(name, PRIORITY_NORMAL)


class _AdaptiveRateLimiter:
    """Process-wide LLM throttle that learns from HTTP 429 responses.

    After a rate-limit hit every subsequent LLM call (across all sessions of
    this process) waits out the penalty window first, so parallel agents do
    not keep slamming an exhausted quota. Repeated 429s escalate the penalty
    up to ``max_penalty``; a successful call resets it.
    """

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        max_penalty: float = 60.0,
    ) -> None:
        self._clock = clock
        self._max_penalty = max_penalty
        self._lock = asyncio.Lock()
        self._until = 0.0
        self._penalty = 0.0

    async def acquire(self) -> None:
        while True:
            async with self._lock:
                wait = self._until - self._clock()
                if wait <= 0:
                    return
            await asyncio.sleep(min(wait, 0.25))

    async def penalize(self, delay: float) -> None:
        async with self._lock:
            now = self._clock()
            self._penalty = min(max(self._penalty * 2, delay), self._max_penalty) if self._penalty else delay
            self._until = max(self._until, now + self._penalty)

    async def reset(self) -> None:
        async with self._lock:
            self._penalty = 0.0
            self._until = 0.0

    @property
    def penalty(self) -> float:
        return self._penalty


_llm_rate_limiter = _AdaptiveRateLimiter()


@dataclass
class _ToolLoopStats:
    fail_tally: dict[str, int] = field(default_factory=dict)
    last_sig: str | None = None
    consecutive_identical: int = 0
    total_calls: int = 0
    successful_calls: int = 0


_last_agent_var: contextvars.ContextVar[ReActAgent | None] = contextvars.ContextVar("_last_agent", default=None)


class ReActAgent:
    @classmethod
    def last_agent(cls) -> ReActAgent | None:
        return _last_agent_var.get()

    def __init__(
        self,
        config: AgentConfig | None = None,
        conversation: Conversation | None = None,
        llm_provider: Any = None,
        name: str = "raven",
        max_steps: int | None = None,
    ):
        self.config = config or AgentConfig()
        if max_steps is not None:
            self.config.max_steps = max_steps
        self.name = name
        if conversation is None:
            memory = MemoryStore(path=self.config.memory_path) if self.config.memory_path else None
            self.conversation = Conversation(system_prompt=self._build_system_prompt(), memory=memory)
        else:
            self.conversation = conversation
        self.llm_provider = llm_provider
        self._lock = asyncio.Lock()
        self._aborted = False
        self._task: asyncio.Task[Any] | None = None
        self._tool_cache: dict[str, str] = {}
        self._usage: dict[str, float] = {"prompt_tokens": 0, "completion_tokens": 0, "llm_calls": 0, "tool_calls": 0}
        self._git_ctx_done = False

        # Expose the memory store to tool handlers (memory_remember/recall)
        # via contextvar so delegated sub-tasks inherit it automatically.
        if self.config.memory_path and conversation is None:
            try:
                from ravencode.runtime.tools import set_agent_memory_store

                set_agent_memory_store(self.conversation.memory)
            except Exception as exc:
                logger.debug("memory store wiring skipped: {}", exc)

        # Bind the checkpoint manager to the real workspace root so
        # checkpoint_save/undo_changes operate on the agent's files.
        try:
            from ravencode.runtime.checkpoints import get_checkpoint_manager
            from ravencode.runtime.workspace import get_workspace_root

            ws = get_workspace_root()
            if ws is not None:
                get_checkpoint_manager(workspace=str(ws))
        except Exception as exc:
            logger.debug("checkpoint manager wiring skipped: {}", exc)

        self._init_permissions()

    def _init_permissions(self) -> None:
        if self.config.plan_mode:
            denier = PermissionManager(rules=default_deny_rules())
            set_permission_checker(lambda name, args: denier.is_allowed(name, args))
        elif self.config.permissions is not None:
            pm = self.config.permissions
            set_permission_checker(lambda name, args: pm.is_allowed(name, args))
        else:
            set_permission_checker(lambda name, args: (True, ""))

    # -----------------------------------------------------------------------
    # system prompt
    # -----------------------------------------------------------------------

    def _build_system_prompt(self) -> str:
        prompt = Path(__file__).parent.parent / "agents" / "AGENTS.md"
        base = prompt.read_text(encoding="utf-8") if prompt.is_file() else self._default_system_prompt()
        extras = []
        if self.config.structured_output:
            extras.append(get_prompt("structured_output_instruction"))
        if self.config.plan_mode:
            extras.append(get_prompt("plan_mode_instruction"))
        if self.config.proactive_scan:
            extras.append(get_prompt("proactive_scan_instruction"))
        if self.config.diff_preview:
            extras.append(get_prompt("diff_preview_instruction"))
        if extras:
            base += "\n\n" + "\n".join(extras)
        base += self._artifact_blocks()
        if self.config.repo_map:
            try:
                from ravencode.runtime.repo_map import repo_map_block

                base += repo_map_block()
            except Exception as exc:
                logger.debug("repo map unavailable: {}", exc)
        memory_ctx = self._memory_context()
        if memory_ctx:
            base += f"\n\nPrevious session context you can build on:\n{memory_ctx}"
        return base

    def _memory_context(self) -> str:
        if not self.config.memory_path:
            return ""
        try:
            from ravencode.runtime.context import MemoryStore

            store = MemoryStore(path=self.config.memory_path)
            parts: list[str] = []
            if "milestones" in store:
                ms = store["milestones"]
                if isinstance(ms, list) and ms:
                    parts.append("Milestones already achieved: " + "; ".join(str(m)[:120] for m in ms[-5:]))
            if "tasks" in store:
                tasks = store["tasks"]
                if isinstance(tasks, list) and tasks:
                    done = [t for t in tasks if isinstance(t, dict) and t.get("status") == "done"]
                    if done:
                        parts.append(
                            "Completed tasks: " + "; ".join(str(t.get("description", ""))[:100] for t in done[-5:])
                        )
            recent_key = "recent_work"
            if recent_key in store:
                rw = store[recent_key]
                if isinstance(rw, list) and rw:
                    parts.append("Recent work: " + "; ".join(str(x)[:100] for x in rw[-5:]))
            return "\n".join(parts)
        except Exception as exc:
            logger.debug("Memory context unavailable: {}", exc)
            return ""

    def _artifact_blocks(self) -> str:
        try:
            from raven.core.artifacts import get_artifact_manager

            root = Path.cwd()
            manager = get_artifact_manager(cwd=root)
            ctx = manager.context(agent_id=self.name, cwd=root, root=root)
            parts: list[str] = []
            rules = manager.rules_for(ctx)
            if rules:
                body = "\n\n".join(f"[rules: {r.name}]\n{r.content}" for r in rules)
                parts.append(f"[project rules]\n{body}")
            skills = manager.skills_for(ctx)
            for skill in skills:
                text = skill.instructions
                if skill.examples:
                    text = f"{text}\n\nExamples:\n" + "\n\n".join(skill.examples)
                parts.append(f"[skill: {skill.name}]\n{text}")
            commands = manager.commands_for(ctx)
            if commands:
                listing = "\n".join(f"/{c.name} — {c.description}" for c in commands)
                parts.append(f"[available commands]\n{listing}")
            if not parts:
                return ""
            return "\n\n" + "\n\n".join(parts)
        except Exception as e:
            logger.debug("Artifact context skipped: {}", e)
            return ""

    @staticmethod
    def _default_system_prompt() -> str:
        return get_prompt("system")

    # -----------------------------------------------------------------------
    # core loop
    # -----------------------------------------------------------------------

    def abort(self) -> None:
        self._aborted = True
        if self._task is not None:
            self._task.cancel()

    @property
    def usage(self) -> dict[str, float]:
        """Session accounting: LLM tokens, call counters, optional cost_usd."""
        return dict(self._usage)

    def _record_usage(self, response: dict[str, Any]) -> None:
        usage = response.get("usage")
        if isinstance(usage, dict):
            pt = int(usage.get("prompt_tokens", 0) or 0)
            ct = int(usage.get("completion_tokens", 0) or 0)
            self._usage["prompt_tokens"] += pt
            self._usage["completion_tokens"] += ct
            if self.config.token_cost:
                in_rate, out_rate = self.config.token_cost
                self._usage["cost_usd"] = round(
                    self._usage.get("cost_usd", 0.0) + (pt * in_rate + ct * out_rate) / 1_000_000, 6
                )
        self._usage["llm_calls"] += 1
        ee = self.config.event_emitter
        if ee:
            asyncio.get_running_loop().create_task(ee.emit(AgentEvent("usage", {"usage": dict(self._usage)})))

    async def run_truthful(
        self,
        user_input: str,
        completer: LLMClientProtocol,
        model: str = "",
        context: str = "",
    ) -> TruthfulResult:
        """Run a single query through the Truthful Orchestrator (Chain-of-Verification)."""
        from raven.core.agents.truthful_orchestrator import TruthfulOrchestrator

        result = await TruthfulOrchestrator(completer, model=model).process(user_input, context)

        self.conversation.add_user_message(user_input)
        self.conversation.add_assistant_message(result.content)

        ee = self.config.event_emitter
        if ee:
            await ee.emit(
                AgentEvent(
                    "truthful",
                    {
                        "status": result.status,
                        "query": user_input,
                        "content": result.content,
                        "thinking_process": result.thinking_process,
                    },
                )
            )
            await ee.emit(AgentEvent("message", {"role": "assistant", "content": result.content}))
            await ee.emit(AgentEvent("done", {"reason": "truthful", "steps": 1}))
        return result

    async def run(self, user_input: str, images: list[str] | None = None) -> str:
        self._task = asyncio.current_task()
        from ravencode.runtime.tools import set_agent_memory

        _last_agent_var.set(self)
        content = self._build_message_content(user_input, images)
        set_agent_memory(
            {
                "name": self.name,
                "config": {k: v for k, v in self.config.__dict__.items() if not callable(v) and not k.startswith("_")},
                "messages": self.conversation.messages[-6:] if self.conversation.messages else [],
            }
        )
        async with self._lock:
            try:
                await self._maybe_auto_checkpoint()
                return await self._run_impl(user_input, content)
            except asyncio.CancelledError:
                self._aborted = True
                await self._auto_save("aborted")
                return "[aborted]"
            except Exception as exc:
                logger.exception("Agent crashed: {}", exc)
                await self._auto_save(f"crashed: {exc}")
                return f"[error: {exc}]"

    @staticmethod
    def _build_message_content(user_input: str, images: list[str] | None) -> str | list[dict[str, Any]]:
        if not images:
            return user_input
        blocks: list[dict[str, Any]] = [{"type": "text", "text": user_input}]
        for img in images:
            url = img
            if not (img.startswith("http") or img.startswith("data:")):
                url = f"data:image/png;base64,{img}"
            blocks.append({"type": "image_url", "image_url": {"url": url}})
        return blocks

    async def _maybe_auto_checkpoint(self) -> None:
        """Snapshot the workspace once per manager (session start), so
        undo_changes can always revert to the pre-session state."""
        if not self.config.auto_checkpoint:
            return
        try:
            from ravencode.runtime.checkpoints import get_checkpoint_manager
            from ravencode.runtime.workspace import get_workspace_root

            if get_workspace_root() is None:
                return  # no real workspace (tests/tools) — nothing to snapshot
            mgr = get_checkpoint_manager()
            if not mgr.list():
                await mgr.save("auto: session start")
        except Exception as exc:
            logger.debug("auto checkpoint skipped: {}", exc)

    async def _git_context(self) -> str | None:
        """One-line repo state for the model: branch + dirty files (≤10).

        Best-effort: returns None outside git repos or on any error, and is
        called at most once per agent session.
        """
        try:
            from ravencode.runtime.workspace import get_workspace_root

            ws = get_workspace_root()
            if ws is None:
                return None
            proc = await asyncio.create_subprocess_exec(
                "git",
                "status",
                "--porcelain",
                "-b",
                cwd=str(ws),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
            if proc.returncode != 0:
                return None
            lines = out.decode("utf-8", errors="replace").splitlines()
            if not lines:
                return None
            branch = lines[0].removeprefix("## ").strip() or "detached"
            changed = [ln for ln in lines[1:] if ln.strip()][:10]
            if not changed:
                return f"[repo context] branch {branch}, working tree clean"
            files = "; ".join(ln[3:].strip() for ln in changed)
            more = f" (+{len(lines) - 1 - len(changed)} more)" if len(lines) - 1 > len(changed) else ""
            return f"[repo context] branch {branch}, changed files: {files}{more}"
        except Exception as exc:
            logger.debug("git context unavailable: {}", exc)
            return None

    async def _run_impl(self, user_input: str, content: str | list[dict[str, Any]] | None = None) -> str:
        if self.config.git_context and not self._git_ctx_done:
            self._git_ctx_done = True
            text = content if content is not None else user_input
            if isinstance(text, str):
                ctx = await self._git_context()
                if ctx:
                    content = f"{ctx}\n\n{text}"
        self.conversation.add_user_message(content if content is not None else user_input)
        self._aborted = False
        self._tool_cache.clear()
        step = 0

        ee = self.config.event_emitter

        if self.config.proactive_scan:
            await self._proactive_scan(user_input)

        stats = _ToolLoopStats()
        last_reflection_sent = False

        while step < self.config.max_steps:
            step += 1
            if self._aborted:
                if ee:
                    await ee.emit(AgentEvent("done", {"reason": "aborted", "steps": step}))
                await self._auto_save("aborted")
                return "[aborted]"

            self.conversation.compact()
            if self.conversation.token_total > int(self.conversation.max_tokens * 0.85):
                self.conversation.compact_deep()

            messages = self.conversation.get_messages()
            response = await self._llm_call(messages)

            if not response.get("tool_calls"):
                final = response.get("content", "") or ""
                self.conversation.add_assistant_message(final)
                if ee:
                    await ee.emit(AgentEvent("message", {"role": "assistant", "content": final, "step": step}))
                if self.config.on_step:
                    await self.config.on_step(final, step)
                if self.config.on_message:
                    await self.config.on_message({"role": "assistant", "content": final})
                if ee:
                    await ee.emit(AgentEvent("done", {"reason": "complete", "steps": step}))
                await self._auto_save("complete")
                return final

            content = response.get("content", "") or ""
            tool_calls = response["tool_calls"]

            # The assistant turn that requested the tools must be recorded with
            # its tool_calls, otherwise the following role:"tool" messages have
            # no parent and OpenAI-compatible providers reject the request (400).
            self.conversation.add_assistant_tool_calls(tool_calls, content)

            if ee:
                await ee.emit(AgentEvent("step_start", {"step": step, "content": content, "tool_calls": tool_calls}))

            parsed = [self._parse_tool_call(tc) for tc in tool_calls]
            idx = 0
            while idx < len(parsed):
                item = parsed[idx]
                # Mutating / dangerous / malformed calls always run alone and
                # strictly in order; consecutive safe read-only calls are
                # executed concurrently for speed.
                if item["malformed"] or is_dangerous(item["name"]):
                    await self._process_tool_item(item, step, ee, stats)
                    idx += 1
                    continue
                batch = [item]
                j = idx + 1
                while (
                    j < len(parsed)
                    and len(batch) < _MAX_PARALLEL_TOOLS
                    and not parsed[j]["malformed"]
                    and not is_dangerous(parsed[j]["name"])
                ):
                    batch.append(parsed[j])
                    j += 1
                if len(batch) == 1:
                    await self._process_tool_item(item, step, ee, stats)
                else:
                    for b in batch:
                        if ee:
                            await ee.emit(AgentEvent("tool_call", {"name": b["name"], "args": b["args"], "step": step}))
                        b["emitted"] = True
                    results = await asyncio.gather(*(self._execute_with_retry(b["name"], b["args"]) for b in batch))
                    for b, res in zip(batch, results, strict=True):
                        b["result"] = res
                    for b in batch:
                        await self._process_tool_item(b, step, ee, stats)
                idx = j if len(batch) > 1 else idx + 1

            if (step % 5 == 0) and (not last_reflection_sent) and (step >= 5):
                self.conversation.add_system_message(
                    "Progress checkpoint: briefly reflect on what you have accomplished and "
                    "state the single most important next action before continuing. "
                    "Do not repeat completed work."
                )
                last_reflection_sent = True
            elif step % 5 != 0:
                last_reflection_sent = False

        if ee:
            await ee.emit(AgentEvent("done", {"reason": "max_steps", "steps": step}))
        await self._auto_save("max_steps")
        return "[reached max steps]"

    # -----------------------------------------------------------------------
    # tool call processing
    # -----------------------------------------------------------------------

    @staticmethod
    def _parse_tool_call(tc: dict[str, Any]) -> dict[str, Any]:
        name = tc["function"]["name"]
        raw = tc["function"]["arguments"]
        malformed = ""
        if isinstance(raw, str):
            try:
                args = json.loads(raw)
            except json.JSONDecodeError:
                args = {}
                malformed = (
                    f"[error] malformed JSON in tool arguments for '{name}': {raw[:500]!r}. "
                    "Respond with a corrected arguments object."
                )
        else:
            args = raw
        if not isinstance(args, dict):
            args = {"value": str(args)}
        return {"tc": tc, "name": name, "args": args, "malformed": malformed}

    async def _process_tool_item(
        self,
        item: dict[str, Any],
        step: int,
        ee: EventEmitter | None,
        stats: _ToolLoopStats,
    ) -> None:
        name = item["name"]
        args = item["args"]
        tc = item["tc"]

        if ee and not item.get("emitted"):
            await ee.emit(AgentEvent("tool_call", {"name": name, "args": args, "step": step}))
            item["emitted"] = True

        if item.get("result") is not None:
            result = item["result"]
            item["result"] = None
        elif item["malformed"]:
            result = item["malformed"]
        elif await self._confirm_action(name, args):
            result = await self._execute_with_retry(name, args)
        else:
            result = f"[user denied] {name} was not approved"

        # Any mutating tool may invalidate cached read results.
        if is_dangerous(name) or name in _CACHE_INVALIDATING:
            self._tool_cache.clear()

        # Self-correction: detect that we are stuck retrying the same
        # failing tool and nudge the model to change approach.
        failed = (
            result.startswith("[error")
            or result.startswith("[validation_error]")
            or result.startswith("[execution_error]")
            or result.startswith("[user denied]")
        )
        sig = json.dumps({name: args}, sort_keys=True)
        if failed:
            stats.fail_tally[sig] = stats.fail_tally.get(sig, 0) + 1
            if stats.fail_tally[sig] >= 3:
                self.conversation.add_system_message(
                    "You keep calling the same tool with the same arguments and it keeps failing. "
                    "Stop repeating it. Re-read the tool schema, fix the arguments, or take a "
                    "different approach to reach your goal."
                )
                stats.fail_tally[sig] = 0
        else:
            if sig == stats.last_sig:
                stats.consecutive_identical += 1
                if stats.consecutive_identical == 3:
                    self.conversation.add_system_message(
                        "You have performed the same tool call repeatedly without progressing. "
                        "Change your approach — do not keep repeating this exact call."
                    )
            else:
                stats.consecutive_identical = 0
            stats.last_sig = sig

        result_truncated = smart_truncate(result)
        self.conversation.add_tool_result(tc.get("id", ""), result_truncated)

        stats.total_calls += 1
        self._usage["tool_calls"] += 1
        if not failed:
            stats.successful_calls += 1

        if stats.total_calls >= 6 and stats.successful_calls == 0 and step >= 3:
            self.conversation.add_system_message(
                "You have made several tool calls but none have succeeded. "
                "You are not making progress. Stop and rethink your approach: "
                "read the file contents first, check your assumptions, and try a different strategy."
            )
            stats.total_calls = 0
            stats.successful_calls = 0

        if (
            name == "create_artifact"
            and not result.startswith("[error]")
            and not result.startswith("[validation_error]")
            and not result.startswith("[execution_error]")
        ):
            try:
                artifact_data = json.loads(result)
                if ee and "error" not in artifact_data:
                    await ee.emit(
                        AgentEvent(
                            "artifact_created",
                            {
                                "artifact_id": artifact_data.get("artifact_id"),
                                "title": artifact_data.get("title"),
                                "type": artifact_data.get("type"),
                                "file_path": artifact_data.get("file_path"),
                                "content": artifact_data.get("content"),
                                "step": step,
                            },
                        )
                    )
            except json.JSONDecodeError:
                pass

        if ee:
            await ee.emit(AgentEvent("tool_result", {"name": name, "result": result_truncated, "step": step}))

        if self.config.on_message:
            await self.config.on_message(
                {
                    "role": "tool",
                    "tool_call_id": tc.get("id", ""),
                    "content": result_truncated,
                }
            )

        if self.config.on_step:
            await self.config.on_step(f"[tool] {name}: {result_truncated[:200]}", step)

    # -----------------------------------------------------------------------
    # proactive scan
    # -----------------------------------------------------------------------

    async def _proactive_scan(self, user_input: str) -> None:
        """Deterministic speculative pre-read (zero LLM cost).

        File paths mentioned in the task are read immediately, before the
        first LLM call, and injected as a system block — saving 1-3 tool
        round-trips the model would otherwise spend locating them. Missing
        or unreadable paths are skipped silently.
        """
        candidates: list[str] = []
        for raw in _FILE_HINT_RE.findall(user_input):
            path = raw.strip(".,;:'\"()[]<>")
            if not path or path.startswith(("http", "mailto")) or len(path) > 200:
                continue
            if path not in candidates:
                candidates.append(path)
            if len(candidates) >= _PREREAD_MAX_FILES:
                break
        if not candidates:
            return
        # Git co-change partners of the mentioned files are likely relevant
        # too, even though the task does not name them.
        try:
            from ravencode.runtime.repo_map import focus_files
            from ravencode.runtime.workspace import get_workspace_root

            ws = get_workspace_root()
            if ws:
                for partner in focus_files(ws, candidates):
                    if partner not in candidates:
                        candidates.append(partner)
        except Exception as exc:
            logger.debug("co-change focus unavailable: {}", exc)
        previews: list[str] = []
        for path in candidates:
            try:
                result = await execute_tool("read", {"path": path})
            except Exception as exc:
                logger.debug("preread: '{}' failed: {}", path, exc)
                continue
            text = str(result)
            if not text.strip() or text.startswith(("[error", "[execution_error")):
                continue
            previews.append(f"--- {path} ---\n{text[:_PREREAD_MAX_CHARS_PER_FILE]}")
        if not previews:
            return
        self.conversation.add_system_message(
            "Files mentioned in the task, read in advance "
            "(use these contents instead of re-reading; they may be stale if you modify them):\n" + "\n".join(previews)
        )

    # -----------------------------------------------------------------------
    # confirmation
    # -----------------------------------------------------------------------

    async def _confirm_action(self, name: str, args: dict[str, Any]) -> bool:
        if not is_dangerous(name):
            return True
        if self.config.plan_mode:
            logger.info("Blocked dangerous tool '{}' in plan mode (read-only)", name)
            return False
        if not self.config.confirm_dangerous:
            return True
        if self.config.confirm_callback is not None:
            return await self.config.confirm_callback(name, args)
        logger.error(
            "Blocked dangerous tool '{}': confirm_dangerous is set but no confirm_callback is wired",
            name,
        )
        return False

    # -----------------------------------------------------------------------
    # diff preview
    # -----------------------------------------------------------------------

    async def _diff_preview(self, name: str, args: dict[str, Any]) -> str | None:
        if not self.config.diff_preview or name != "edit":
            return None
        if args.get("preview"):
            return None
        preview_args = {**args, "preview": True}
        result = await execute_tool(name, preview_args)
        return result if isinstance(result, str) and result.startswith("[diff") else None

    # -----------------------------------------------------------------------
    # execution
    # -----------------------------------------------------------------------

    async def _execute_with_retry(self, name: str, args: dict[str, Any]) -> str:
        cacheable = self.config.use_cache and not is_dangerous(name)
        cache_key = ""
        if cacheable:
            cache_key = name + "::" + json.dumps(args, sort_keys=True, ensure_ascii=False)
            cached = self._tool_cache.get(cache_key)
            if cached is not None:
                logger.debug("Tool cache hit for {}", name)
                return cached
        last_err = ""
        for attempt in range(self.config.max_tool_retries):
            try:
                if self.config.diff_preview and name in ("edit", "smart_edit", "patch"):
                    diff = await self._diff_preview(name, args)
                    if diff and not args.get("preview"):
                        preview_msg = f"[diff preview required] Read this diff and confirm:\n{diff}\n\n"
                        result = await execute_tool(name, args)
                        if isinstance(result, list):
                            result = "\n".join(str(r) for r in result[:200])
                        return preview_msg + str(result)
                    if args.get("preview"):
                        result = await execute_tool(name, args)
                        return str(result) if isinstance(result, str) else "\n".join(str(r) for r in result[:200])

                result = await execute_tool(name, args)
                if isinstance(result, list):
                    result = "\n".join(str(r) for r in result[:200])
                final = str(result)
                if cacheable and not final.startswith("[error") and not final.startswith("[validation_error]"):
                    if len(self._tool_cache) >= _TOOL_CACHE_MAX_ENTRIES:
                        self._tool_cache.pop(next(iter(self._tool_cache)))
                    self._tool_cache[cache_key] = final

                if self.config.auto_format and name in ("write", "edit", "smart_edit", "patch"):
                    path = args.get("path", "")
                    if path:
                        try:
                            from ravencode.runtime.formatters import format_file

                            fmt_result = await format_file(path)
                            if fmt_result and not fmt_result.startswith("[skipped"):
                                logger.info("Auto-formatted: {}", fmt_result)
                        except Exception as e:
                            logger.debug("Auto-format failed for {}: {}", path, e)
                return final
            except QuestionError:
                raise
            except Exception as exc:
                last_err = str(exc)
                logger.warning("Tool call attempt {}/{} failed: {}", attempt + 1, self.config.max_tool_retries, exc)
                delay = 2**attempt
                await asyncio.sleep(delay)
        return f"[error after {self.config.max_tool_retries} attempts]: {last_err}"

    # -----------------------------------------------------------------------
    # LLM call
    # -----------------------------------------------------------------------

    async def _llm_call(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        last_err = ""
        for attempt in range(1, _LLM_MAX_ATTEMPTS + 1):
            await _llm_rate_limiter.acquire()
            try:
                result = await self._llm_call_once(messages)
                await _llm_rate_limiter.reset()
                self._record_usage(result)
                return result
            except Exception as exc:  # retried below, then reported
                last_err = str(exc)
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status in _LLM_PERMANENT_STATUS:
                    logger.warning("LLM call failed permanently (HTTP {}): {}", status, exc)
                    break
                if attempt >= _LLM_MAX_ATTEMPTS:
                    break
                # Rate limits need a longer pause than transient network blips,
                # and the shared limiter keeps other sessions off the quota too.
                base = 2.0 if status == 429 else 0.5
                delay = base * 2 ** (attempt - 1)
                if status == 429:
                    await _llm_rate_limiter.penalize(delay)
                logger.warning(
                    "LLM call attempt {}/{} failed (HTTP {}): {} — retrying in {:.1f}s",
                    attempt,
                    _LLM_MAX_ATTEMPTS,
                    status,
                    exc,
                    delay,
                )
                await asyncio.sleep(delay)
        return {"content": f"[error: LLM call failed after {_LLM_MAX_ATTEMPTS} attempts: {last_err}]", "tool_calls": []}

    async def _llm_call_once(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        if self.llm_provider is not None:
            try:
                async with asyncio.timeout(self.config.llm_timeout):
                    result = await self.llm_provider(messages)
            except TimeoutError:
                return {"content": "[error: LLM call timed out]", "tool_calls": []}
            return result if isinstance(result, dict) else {"content": str(result)}

        client = AIOSClient()
        tool_defs = get_tool_definitions(plan_mode=self.config.plan_mode)

        if self.config.stream_tokens:
            return await self._llm_call_streaming(client, messages, tool_defs)

        try:
            async with asyncio.timeout(self.config.llm_timeout):
                resp = await client.ask_messages(
                    messages, tools=tool_defs, priority=_config_priority(self.config.priority)
                )
        except TimeoutError:
            return {"content": "[error: LLM call timed out]", "tool_calls": []}

        tool_calls = [
            {
                "id": tc.get("id", ""),
                "type": "function",
                "function": {
                    "name": tc.get("name", ""),
                    "arguments": json.dumps(tc.get("arguments", {})),
                },
            }
            for tc in resp.tool_calls
        ]
        output: dict[str, Any] = {"content": resp.text or ""}
        if tool_calls:
            output["tool_calls"] = tool_calls
        usage = getattr(resp, "usage", None)
        if usage:
            output["usage"] = dict(usage)
        return output

    async def _llm_call_streaming(
        self,
        client: AIOSClient,
        messages: list[dict[str, Any]],
        tool_defs: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Streaming variant: emits AgentEvent("token", ...) as deltas arrive,
        then returns the same dict shape as the non-streaming path."""
        ee = self.config.event_emitter
        content = ""
        accumulated = ""
        saw_final = False
        raw_calls: list[dict[str, Any]] = []
        try:
            async with asyncio.timeout(self.config.llm_timeout):
                async for ev in client.ask_messages_stream(
                    messages, tools=tool_defs, priority=_config_priority(self.config.priority)
                ):
                    if ev["type"] == "token":
                        accumulated += ev.get("text", "")
                        if ee:
                            await ee.emit(AgentEvent("token", {"content": ev.get("text", "")}))
                    elif ev["type"] == "final":
                        saw_final = True
                        content = ev.get("content", "")
                        raw_calls = ev.get("tool_calls", [])
        except TimeoutError:
            return {"content": "[error: LLM call timed out]", "tool_calls": []}
        except Exception as exc:
            # Mid-stream death: the token prefix is already on the user's
            # screen, so a retry would visibly duplicate it. When a usable
            # partial answer exists (text but no pending tool calls), salvage
            # it; otherwise re-raise for the retry/failover layer.
            if accumulated and not raw_calls:
                logger.warning(
                    "LLM stream interrupted after {} chars — salvaging partial answer: {}",
                    len(accumulated),
                    exc,
                )
                return {"content": accumulated + "\n\n[stream interrupted — answer may be incomplete]"}
            raise

        if not saw_final and not raw_calls:
            # A stream that ended without a final event (zero or token-only
            # events, no exception) is degenerate; raise so the retry layer
            # can recover.
            raise RuntimeError("empty LLM stream response")

        tool_calls = [
            {
                "id": tc.get("id", ""),
                "type": "function",
                "function": {
                    "name": tc.get("name", ""),
                    "arguments": json.dumps(tc.get("arguments", {})),
                },
            }
            for tc in raw_calls
        ]
        output: dict[str, Any] = {"content": content}
        if tool_calls:
            output["tool_calls"] = tool_calls
        return output

    # -----------------------------------------------------------------------
    # auto-save
    # -----------------------------------------------------------------------

    async def _auto_save(self, reason: str) -> None:
        try:
            from ravencode.runtime.session import get_session_store

            store = get_session_store()
            summary = (
                self.conversation.get_messages()[-1].get("content", "")[:200] if self.conversation.messages else reason
            )
            await store.save(self, summary=summary)
        except Exception as exc:
            logger.debug("Auto-save skipped: {}", exc)

    # -----------------------------------------------------------------------
    # serialization
    # -----------------------------------------------------------------------

    def dump_state(self) -> dict[str, Any]:
        cfg = {
            k: v
            for k, v in self.config.__dict__.items()
            if k not in _RUNTIME_CONFIG_FIELDS and not callable(v) and not k.startswith("_")
        }
        # Permission rules are persistent policy, not a runtime callback.
        # Round-trip through their existing structured representation so a
        # resumed restricted agent retains the same rules in the same order.
        if self.config.permissions is not None:
            cfg["permissions"] = self.config.permissions.to_dict()
        return {
            "name": self.name,
            "config": cfg,
            "conversation": self.conversation.messages,
            "memory": self.conversation.memory.to_dict() if hasattr(self.conversation, "memory") else {},
            "usage": dict(self._usage),
        }

    @classmethod
    def load_state(cls, state: dict[str, Any], llm_provider: Any = None) -> Self:
        # Session files are user data. Both the store and the TUI call this
        # loader, so validate the shape before constructing a new live agent.
        if not isinstance(state, dict):
            raise TypeError("Expected session object")
        cfg_data = state.get("config", {})
        if not isinstance(cfg_data, dict):
            raise TypeError("Expected session config object")
        messages = state.get("conversation", [])
        if not isinstance(messages, list) or any(not isinstance(message, dict) for message in messages):
            raise TypeError("Expected session conversation to be a list of messages")
        name = state.get("name", "raven")
        if not isinstance(name, str):
            raise TypeError("Expected session name to be text")
        cfg_data = {
            k: v
            for k, v in cfg_data.items()
            if k not in _RUNTIME_CONFIG_FIELDS and not callable(v) and not k.startswith("_")
        }
        permissions = cfg_data.get("permissions")
        if permissions is not None:
            if not isinstance(permissions, list) or any(
                not isinstance(rule, dict)
                or not isinstance(rule.get("tool"), str)
                or not isinstance(rule.get("action"), str)
                or rule["action"] not in ("allow", "deny")
                or not isinstance(rule.get("reason", ""), str)
                for rule in permissions
            ):
                # Legacy repr strings cannot reconstruct the original policy.
                # Reject them rather than silently resuming with broader access.
                raise TypeError("Expected structured session permission rules")
            cfg_data["permissions"] = PermissionManager.from_dict(permissions)
        # Session accounting is persisted alongside the conversation. Only
        # restore recognized, non-negative finite counters and cost estimates.
        raw_usage = state.get("usage", {})
        if not isinstance(raw_usage, dict):
            raise TypeError("Expected session usage object")
        restored_usage: dict[str, float] = {}
        for key in ("prompt_tokens", "completion_tokens", "llm_calls", "tool_calls", "cost_usd"):
            if key not in raw_usage:
                continue
            value = raw_usage[key]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or value < 0
                or (
                    isinstance(value, float)
                    and (not math.isfinite(value) or (key != "cost_usd" and not value.is_integer()))
                )
            ):
                raise TypeError(f"Invalid session usage key: {key}")
            restored_usage[key] = value
        cfg = AgentConfig(**cfg_data)
        conv = Conversation(messages=messages)
        agent = cls(config=cfg, conversation=conv, llm_provider=llm_provider, name=name)
        agent._usage.update(restored_usage)
        _last_agent_var.set(agent)
        return agent
