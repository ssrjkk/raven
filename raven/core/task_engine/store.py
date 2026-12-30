from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from loguru import logger

from raven.core._json import json
from raven.core.store import BaseStore
from raven.core.task_engine.models import Task, TaskPriority, TaskStatus, TaskStep
from raven.utils.performance import measure_latency

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT '',
    goal TEXT NOT NULL,
    plan_summary TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    priority INTEGER NOT NULL DEFAULT 1,
    current_step_index INTEGER NOT NULL DEFAULT 0,
    result TEXT,
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    scheduled_at REAL,
    metadata TEXT DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS task_steps (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    step_order INTEGER NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    tool TEXT NOT NULL DEFAULT '',
    params TEXT DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    result TEXT,
    error TEXT,
    started_at REAL,
    completed_at REAL
);

CREATE INDEX IF NOT EXISTS idx_tasks_user_id ON tasks(user_id);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_created_at ON tasks(created_at);
CREATE INDEX IF NOT EXISTS idx_task_steps_task_id ON task_steps(task_id);
CREATE INDEX IF NOT EXISTS idx_task_steps_status ON task_steps(status);
CREATE TABLE IF NOT EXISTS _migrations (version INTEGER PRIMARY KEY, applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
"""

SCHEMA_POSTGRES = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT '',
    goal TEXT NOT NULL,
    plan_summary TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    priority INTEGER NOT NULL DEFAULT 1,
    current_step_index INTEGER NOT NULL DEFAULT 0,
    result TEXT,
    error TEXT,
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    scheduled_at DOUBLE PRECISION,
    metadata TEXT DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS task_steps (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    step_order INTEGER NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    tool TEXT NOT NULL DEFAULT '',
    params TEXT DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    result TEXT,
    error TEXT,
    started_at DOUBLE PRECISION,
    completed_at DOUBLE PRECISION
);

CREATE INDEX IF NOT EXISTS idx_tasks_user_id ON tasks(user_id);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_created_at ON tasks(created_at);
CREATE INDEX IF NOT EXISTS idx_task_steps_task_id ON task_steps(task_id);
CREATE INDEX IF NOT EXISTS idx_task_steps_status ON task_steps(status);
CREATE TABLE IF NOT EXISTS _migrations (version INTEGER PRIMARY KEY, applied_at TIMESTAMP DEFAULT NOW());
"""


class TaskStore(BaseStore):
    SCHEMA = SCHEMA
    SCHEMA_POSTGRES = SCHEMA_POSTGRES

    def __init__(self, db_path: str | Path):
        super().__init__(db_path)

    _ALLOWED_CLAUSES = frozenset({"1=1", "user_id = ?", "status = ?", "user_id = ? AND status = ?"})

    @measure_latency()
    async def save_task(self, task: Task) -> None:
        db = await self._conn()
        async with db.transaction():
            await db.execute(
                """INSERT INTO tasks
                   (id, user_id, channel, goal, plan_summary, status, priority,
                    current_step_index, result, error, created_at, updated_at,
                    scheduled_at, metadata)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (id) DO UPDATE SET
                   user_id = excluded.user_id, channel = excluded.channel, goal = excluded.goal,
                   plan_summary = excluded.plan_summary,
                   status = CASE WHEN tasks.status = ? THEN tasks.status ELSE excluded.status END,
                   error = CASE WHEN tasks.status = ? THEN tasks.error ELSE excluded.error END,
                   priority = excluded.priority, current_step_index = excluded.current_step_index,
                   result = excluded.result,
                   updated_at = excluded.updated_at,
                   scheduled_at = excluded.scheduled_at, metadata = excluded.metadata""",
                (
                    task.id,
                    task.user_id,
                    task.channel,
                    task.goal,
                    task.plan_summary,
                    task.status.value,
                    task.priority.value,
                    task.current_step_index,
                    task.result,
                    task.error,
                    task.created_at,
                    task.updated_at,
                    task.scheduled_at,
                    json.dumps(task.metadata, default=str),
                    TaskStatus.CANCELLED.value,
                    TaskStatus.CANCELLED.value,
                ),
            )
            for step in task.steps:
                await db.execute(
                    """INSERT INTO task_steps
                       (id, task_id, step_order, description, tool, params,
                        status, result, error, started_at, completed_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT (id) DO UPDATE SET
                       task_id = excluded.task_id, step_order = excluded.step_order,
                       description = excluded.description, tool = excluded.tool,
                       params = excluded.params, status = excluded.status,
                       result = excluded.result, error = excluded.error,
                       started_at = excluded.started_at, completed_at = excluded.completed_at""",
                    (
                        step.id,
                        step.task_id,
                        step.order,
                        step.description,
                        step.tool,
                        json.dumps(step.params, default=str),
                        step.status.value,
                        json.dumps(step.result, default=str) if step.result is not None else None,
                        step.error,
                        step.started_at,
                        step.completed_at,
                    ),
                )
        await self._commit()

    @measure_latency()
    async def load_task(self, task_id: str) -> Task | None:
        row = await self._fetchone("SELECT * FROM tasks WHERE id = ?", (task_id,))
        if not row:
            return None
        task = self._row_to_task(row)
        step_rows = await self._fetchall(
            "SELECT * FROM task_steps WHERE task_id = ? ORDER BY step_order",
            (task_id,),
        )
        task.steps = [self._row_to_step(r) for r in step_rows]
        return task

    @measure_latency()
    async def list_tasks(
        self,
        user_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Task]:
        where: list[str] = []
        params: list[Any] = []
        if user_id:
            where.append("user_id = ?")
            params.append(user_id)
        if status:
            where.append("status = ?")
            params.append(status)
        clause = " AND ".join(where) if where else "1=1"
        if clause not in self._ALLOWED_CLAUSES:
            msg = f"Disallowed WHERE clause: {clause}"
            raise ValueError(msg)
        rows = await self._fetchall(
            f"SELECT * FROM tasks WHERE {clause} ORDER BY created_at DESC LIMIT ? OFFSET ?",  # the only interpolated text is a clause spelled in _ALLOWED_CLAUSES; every value travels as a bound parameter  # nosec B608
            (*params, limit, offset),
        )
        return [self._row_to_task(r) for r in rows]

    @measure_latency()
    async def update_status(self, task_id: str, status: TaskStatus, error: str | None = None) -> None:
        await self._execute(
            "UPDATE tasks SET status = ?, updated_at = ?, error = ? WHERE id = ?",
            (status.value, time.time(), error, task_id),
        )
        await self._commit()

    @measure_latency()
    async def reopen(self, task_id: str) -> None:
        """Clear a terminal status so the task can run again.

        `save_task` refuses to move a cancelled row, because a cancel must beat the runner that is
        still finishing a step. Re-running is the operator's deliberate opposite of that, so it
        goes through here rather than through the routine write.
        """
        await self._execute(
            "UPDATE tasks SET status = ?, updated_at = ?, error = NULL WHERE id = ?",
            (TaskStatus.PENDING.value, time.time(), task_id),
        )
        await self._commit()

    @measure_latency()
    async def get_status(self, task_id: str) -> TaskStatus | None:
        """Status column only. The runner polls this while a step is in flight, so it must not
        rebuild the task and its steps."""
        raw = await self._fetchval("SELECT status FROM tasks WHERE id = ?", (task_id,))
        if raw is None:
            return None
        try:
            return TaskStatus(raw)
        except ValueError:
            logger.warning("Task {} holds unknown status {!r}", task_id, raw)
            return None

    @measure_latency()
    async def update_step(self, step: TaskStep, *, progress: tuple[int, float] | None = None) -> None:
        statement = """UPDATE task_steps SET status = ?, result = ?, error = ?,
                       started_at = ?, completed_at = ? WHERE id = ?"""
        params = (
            step.status.value,
            json.dumps(step.result, default=str) if step.result is not None else None,
            step.error,
            step.started_at,
            step.completed_at,
            step.id,
        )
        if progress is None:
            await self._execute(statement, params)
            await self._commit()
            return

        # A successful step and its next-step cursor are one checkpoint.
        # Preserve the row's status (a remote pause/cancel may have arrived).
        db = await self._conn()
        async with db.transaction():
            await db.execute(statement, params)
            await db.execute(
                "UPDATE tasks SET current_step_index = ?, updated_at = ? WHERE id = ?",
                (*progress, step.task_id),
            )

    @measure_latency()
    async def delete_task(self, task_id: str) -> None:
        db = await self._conn()
        async with db.transaction():
            await db.execute("DELETE FROM task_steps WHERE task_id = ?", (task_id,))
            await db.execute("DELETE FROM tasks WHERE id = ?", (task_id,))

    @measure_latency()
    async def purge_finished(self, older_than_seconds: float = 30 * 24 * 3600) -> int:
        """Drop finished tasks and their steps; pending, running and paused work is kept."""
        terminal = (TaskStatus.COMPLETED.value, TaskStatus.FAILED.value, TaskStatus.CANCELLED.value)
        cutoff = time.time() - older_than_seconds
        placeholders = ", ".join("?" for _ in terminal)
        db = await self._conn()
        async with db.transaction():
            rows = await db.fetchall(
                f"SELECT id FROM tasks WHERE status IN ({placeholders}) AND created_at < ?",  # the only interpolated text is the run of '?' markers itself; the values travel bound  # nosec B608
                (*terminal, cutoff),
            )
            ids = [row["id"] for row in rows]
            if not ids:
                return 0
            id_placeholders = ", ".join("?" for _ in ids)
            await db.execute(
                f"DELETE FROM task_steps WHERE task_id IN ({id_placeholders})",  # only the run of '?' markers is interpolated; the ids travel bound  # nosec B608
                ids,
            )
            await db.execute(
                f"DELETE FROM tasks WHERE id IN ({id_placeholders})",  # only the run of '?' markers is interpolated; the ids travel bound  # nosec B608
                ids,
            )
        return len(ids)

    @measure_latency()
    async def count_tasks(self, user_id: str | None = None, status: str | None = None) -> int:
        where: list[str] = []
        params: list[Any] = []
        if user_id:
            where.append("user_id = ?")
            params.append(user_id)
        if status:
            where.append("status = ?")
            params.append(status)
        clause = " AND ".join(where) if where else "1=1"
        if clause not in self._ALLOWED_CLAUSES:
            msg = f"Disallowed WHERE clause: {clause}"
            raise ValueError(msg)
        row = await self._fetchone(
            f"SELECT COUNT(*) as cnt FROM tasks WHERE {clause}",  # the only interpolated text is a clause spelled in _ALLOWED_CLAUSES; every value travels as a bound parameter  # nosec B608
            params,
        )
        return int(row["cnt"]) if row else 0

    def _row_to_task(self, row: Any) -> Task:
        return Task(
            id=row["id"],
            user_id=row["user_id"],
            channel=row["channel"] or "",
            goal=row["goal"],
            plan_summary=row["plan_summary"],
            status=TaskStatus(row["status"]),
            priority=TaskPriority(row["priority"]),
            current_step_index=row["current_step_index"],
            result=row["result"],
            error=row["error"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            scheduled_at=row["scheduled_at"],
            metadata=json.loads(row["metadata"]) if row["metadata"] else {},
            steps=[],
        )

    def _row_to_step(self, row: Any) -> TaskStep:
        return TaskStep(
            id=row["id"],
            task_id=row["task_id"],
            order=row["step_order"],
            description=row["description"] or "",
            tool=row["tool"] or "",
            params=json.loads(row["params"]) if row["params"] else {},
            status=TaskStatus(row["status"]),
            result=json.loads(row["result"]) if row["result"] else None,
            error=row["error"],
            started_at=row["started_at"],
            completed_at=row["completed_at"],
        )
