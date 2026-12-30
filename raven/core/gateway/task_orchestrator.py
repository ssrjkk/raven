from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from typing import Any

from loguru import logger

from raven.core.events import EventBus
from raven.core.llm import LLMRouter
from raven.core.mcp.mcp_client import MCPClientPool
from raven.core.task_engine.models import Task, TaskStatus
from raven.core.task_engine.planner import TaskPlanner
from raven.core.task_engine.runner import TaskCapacityError, TaskRunner
from raven.core.task_engine.store import TaskStore
from raven.tools.register_all import create_task_tool_registry


class TaskOrchestrator:
    STALE_TASK_TIMEOUT = 600.0
    RETENTION_SECONDS = 30 * 24 * 3600
    RETENTION_INTERVAL_SECONDS = 24 * 3600

    def __init__(
        self,
        db: Any,
        llm: LLMRouter,
        mcp_pool: MCPClientPool,
        send_notification: Callable[[str, str, str], Awaitable[None]] | None = None,
        event_bus: EventBus | None = None,
    ):
        self._db = db
        self._llm = llm
        self._mcp_pool = mcp_pool
        self._send_notification = send_notification
        self._event_bus = event_bus
        self._tasks: dict[str, Task] = {}
        self._lock = asyncio.Lock()
        self._store: TaskStore | None = None
        self._planner: TaskPlanner | None = None
        self._runner: TaskRunner | None = None
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._retention_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self._store = TaskStore(self._db.db_path)
        tools = create_task_tool_registry(self._mcp_pool)
        self._planner = TaskPlanner(tools)
        self._runner = TaskRunner(self._store, tools)
        pending = await self._store.list_tasks(status="pending", limit=1000)
        running = await self._store.list_tasks(status="running", limit=1000)
        now = time.time()
        async with self._lock:
            for t in [*pending, *running]:
                if t.updated_at and now - t.updated_at > self.STALE_TASK_TIMEOUT:
                    logger.warning(
                        "Task {} stale ({}) — marking failed after restart",
                        t.id,
                        t.status.value,
                    )
                    await self._store.update_status(
                        t.id, TaskStatus.FAILED, error="Task interrupted by gateway restart"
                    )
                else:
                    self._tasks[t.id] = t
                    try:
                        if t.status == TaskStatus.RUNNING:
                            full = await self._store.load_task(t.id)
                            if full is not None:
                                await self._runner.reset_inflight_steps(full)
                        await self._runner.submit(t, wait_for_capacity=False)
                        logger.info("Task {} resumed after restart (step {})", t.id, t.current_step_index)
                    except TaskCapacityError:
                        # Temporary capacity is not a task failure. Keep its
                        # durable checkpoint pending for explicit recovery.
                        full = await self._store.load_task(t.id)
                        if full is not None and full.status != TaskStatus.CANCELLED:
                            full.status = TaskStatus.PENDING
                            full.updated_at = time.time()
                            await self._store.save_task(full)
                            self._tasks[t.id] = full
                        logger.warning("Task {} remains pending: recovery capacity exhausted", t.id)
                    except Exception as e:
                        logger.error("Task {} failed to resume after restart: {}", t.id, e)
                        await self._store.update_status(
                            t.id, TaskStatus.FAILED, error=f"Task failed to resume after restart: {e}"
                        )
        logger.info("TaskOrchestrator started, {} active tasks", len(self._tasks))
        self._retention_task = asyncio.create_task(self._retention_loop())

    async def _retention_loop(self) -> None:
        while True:
            try:
                if self._store is not None:
                    removed = await self._store.purge_finished(self.RETENTION_SECONDS)
                    if removed:
                        logger.info(
                            "Pruned {} finished task(s) older than {} days",
                            removed,
                            self.RETENTION_SECONDS // 86400,
                        )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("Task retention sweep failed: {}", e)
            await asyncio.sleep(self.RETENTION_INTERVAL_SECONDS)

    async def stop(self) -> None:
        if self._retention_task is not None:
            self._retention_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._retention_task
            self._retention_task = None
        async with self._lock:
            self._tasks.clear()
        for t in list(self._bg_tasks):
            t.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
            self._bg_tasks.clear()
        if self._runner is not None:
            await self._runner.shutdown()
        if self._store is not None:
            await self._store.close()
            self._store = None
        self._planner = None
        self._runner = None
        logger.info("TaskOrchestrator stopped")

    async def create_and_run(
        self,
        goal: str,
        user_id: str,
        channel: str,
        session_id: str = "",
        role: str | None = None,
    ) -> Task:
        if self._planner is None or self._runner is None or self._store is None:
            raise RuntimeError("TaskOrchestrator not started")

        try:
            task = await self._planner.plan(
                goal,
                self._llm,
                user_id=user_id,
                channel=channel,
            )
        except Exception as e:
            logger.error("Task planning failed for goal {}: {}", goal[:80], e)
            await self._notify(channel, session_id, f"❌ Task planning failed: {e}")
            raise
        if not task.steps:
            task.status = TaskStatus.FAILED
            task.error = "Task planning failed: no steps generated"
            await self._store.save_task(task)
            async with self._lock:
                self._tasks[task.id] = task
            await self._notify(channel, session_id, f"❌ Task failed: {task.error}")
            logger.error("Planner produced no steps for goal: {}", goal[:80])
            return task

        async with self._lock:
            self._tasks[task.id] = task

        # The subject is attested here, by whatever authenticated the request, and never by the
        # planner: the LLM chooses which tools a task steps through, so it must not choose who the
        # task runs as. Tasks created without a role reach only the unrestricted tools.
        if role:
            task.metadata["role"] = role

        plan_text = task.plan_summary or goal
        steps_text = "\n".join(f"  {i + 1}. {s.description}" for i, s in enumerate(task.steps[:10]))
        await self._notify(channel, session_id, f"📋 Plan: {plan_text}\n{steps_text}")

        await self._runner.submit(task)
        bg_task = asyncio.create_task(self._wait_and_notify(task, channel, session_id))
        self._bg_tasks.add(bg_task)
        bg_task.add_done_callback(self._bg_tasks.discard)
        return task

    async def _wait_and_notify(self, task: Task, channel: str, session_id: str) -> None:
        if self._runner is None:
            raise RuntimeError("TaskOrchestrator not started")
        try:
            settled = await self._runner.wait(task.id, timeout=None)
            if settled is None:
                logger.error("Task {} vanished from the store while it was being awaited", task.id)
                msg = f"❌ Task {task.id[:8]} is no longer in the task store."
            else:
                task = settled
                async with self._lock:
                    self._tasks[task.id] = task
                msg = self._format_result(task)
        except Exception as e:
            logger.error("Task {} execution error: {}", task.id, e)
            msg = f"❌ Task error: {e}"
        if self._event_bus is not None:
            await self._event_bus.publish(
                "task.completed",
                task_id=task.id,
                status=task.status.value,
                channel=channel,
                session_id=session_id,
            )
        await self._notify(channel, session_id, msg)

    def _format_result(self, task: Task) -> str:
        if task.status.value == "completed":
            results = []
            for s in task.steps:
                if s.result:
                    r = str(s.result)[:200]
                    results.append(f"  ✅ {s.description}: {r}")
            return "✅ Task completed!\n" + "\n".join(results[:10])
        if task.status.value == "failed":
            return f"❌ Task failed: {task.error or 'Unknown error'}"
        if task.status.value == "cancelled":
            return "🚫 Task cancelled"
        return f"Task status: {task.status.value}"

    async def _notify(self, channel: str, session_id: str, text: str) -> None:
        if not session_id:
            return  # a task submitted over HTTP has no chat session to report progress to
        if self._send_notification:
            await self._send_notification(channel, session_id, text)

    async def cancel_task(self, task_id: str) -> bool:
        """Cancel through the runner that owns the task, so the step in flight is interrupted."""
        if self._runner is None:
            raise RuntimeError("TaskOrchestrator not started")
        return await self._runner.cancel(task_id)

    def get_task(self, task_id: str) -> Task | None:
        return self._tasks.get(task_id)

    async def stored_tasks(self, user_id: str | None = None, limit: int = 20) -> list[Task]:
        """Tasks read back from the store, unlike `list_tasks`, which reports only the ones
        this process is running right now."""
        if self._store is None:
            return []
        return await self._store.list_tasks(user_id=user_id, limit=limit)

    async def list_tasks(self) -> list[Task]:
        async with self._lock:
            return list(self._tasks.values())
