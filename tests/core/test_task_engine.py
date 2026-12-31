from __future__ import annotations

import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from raven.core.task_engine.models import Task, TaskStatus, TaskStep
from raven.core.task_engine.store import TaskStore
from raven.core.task_engine.tool_registry import ToolRegistry, ToolSpec


async def _async_gen(items):
    for item in items:
        yield item


@pytest.fixture
def db_path(tmp_path: Path) -> str:
    return str(tmp_path / "tasks.db")


@pytest.fixture
async def store(db_path: str):
    s = TaskStore(db_path)
    yield s
    await s.close()


@pytest.fixture
def registry() -> ToolRegistry:
    r = ToolRegistry()
    r.register(
        ToolSpec(
            name="web_search",
            description="Search the web",
            parameters={"query": {"type": "string"}},
            handler=AsyncMock(return_value="search results"),
        )
    )
    r.register(
        ToolSpec(
            name="get_weather",
            description="Get weather for location",
            parameters={"location": {"type": "string"}},
            handler=AsyncMock(return_value="sunny 25C"),
        )
    )
    r.register(
        ToolSpec(
            name="slow_tool",
            description="Slow tool for timeout testing",
            parameters={},
            handler=AsyncMock(side_effect=lambda: asyncio.sleep(3600)),
            timeout=1,
        )
    )
    return r


@pytest.fixture
def task() -> Task:
    t = Task(
        goal="test task",
        plan_summary="a simple test",
        status=TaskStatus.PENDING,
        steps=[
            TaskStep(task_id="", order=0, description="search web", tool="web_search", params={"query": "test"}),
            TaskStep(task_id="", order=1, description="get weather", tool="get_weather", params={"location": "London"}),
        ],
    )
    for s in t.steps:
        s.task_id = t.id
    return t


class TestToolRegistry:
    def test_register_and_get(self, registry: ToolRegistry):
        spec = registry.get("web_search")
        assert spec is not None
        assert spec.name == "web_search"
        assert spec.description == "Search the web"

    def test_unregister(self, registry: ToolRegistry):
        registry.unregister("web_search")
        assert registry.get("web_search") is None

    def test_list(self, registry: ToolRegistry):
        tools = registry.list()
        names = [t.name for t in tools]
        assert "web_search" in names
        assert "get_weather" in names

    def test_list_by_category(self, registry: ToolRegistry):
        tools = registry.list(category="general")
        assert len(tools) == 3

    async def test_call_success(self, registry: ToolRegistry):
        result = await registry.call("web_search", query="hello")
        assert result == "search results"

    async def test_call_unknown(self, registry: ToolRegistry):
        result = await registry.call("nonexistent")
        assert "Unknown tool" in result

    def test_to_llm_tools(self, registry: ToolRegistry):
        tools = registry.to_llm_tools()
        assert len(tools) == 3
        assert tools[0]["type"] == "function"
        assert "function" in tools[0]

    def test_count(self, registry: ToolRegistry):
        assert registry.count == 3


class TestTaskStore:
    @pytest.mark.asyncio
    async def test_save_and_load(self, store: TaskStore, task: Task):
        await store.save_task(task)
        loaded = await store.load_task(task.id)
        assert loaded is not None
        assert loaded.goal == "test task"
        assert len(loaded.steps) == 2
        assert loaded.steps[0].tool == "web_search"

    @pytest.mark.asyncio
    async def test_list_tasks(self, store: TaskStore, task: Task):
        await store.save_task(task)
        tasks = await store.list_tasks()
        assert len(tasks) == 1

    @pytest.mark.asyncio
    async def test_list_tasks_by_user(self, store: TaskStore):
        a = Task(goal="task1", user_id="u1")
        b = Task(goal="task2", user_id="u2")
        await store.save_task(a)
        await store.save_task(b)
        u1_tasks = await store.list_tasks(user_id="u1")
        assert len(u1_tasks) == 1

    @pytest.mark.asyncio
    async def test_update_status(self, store: TaskStore, task: Task):
        await store.save_task(task)
        await store.update_status(task.id, TaskStatus.RUNNING)
        loaded = await store.load_task(task.id)
        assert loaded is not None
        assert loaded.status == TaskStatus.RUNNING

    @pytest.mark.asyncio
    async def test_update_status_with_error(self, store: TaskStore, task: Task):
        await store.save_task(task)
        await store.update_status(task.id, TaskStatus.FAILED, error="something broke")
        loaded = await store.load_task(task.id)
        assert loaded is not None
        assert loaded.status == TaskStatus.FAILED
        assert loaded.error == "something broke"

    @pytest.mark.asyncio
    async def test_delete(self, store: TaskStore, task: Task):
        await store.save_task(task)
        await store.delete_task(task.id)
        loaded = await store.load_task(task.id)
        assert loaded is None

    @pytest.mark.asyncio
    async def test_count_tasks(self, store: TaskStore):
        await store.save_task(Task(goal="a"))
        await store.save_task(Task(goal="b"))
        assert await store.count_tasks() == 2

    @pytest.mark.asyncio
    async def test_purge_finished_keeps_unfinished_work(self, store: TaskStore):
        old = time.time() - 40 * 24 * 3600
        done = Task(goal="done", status=TaskStatus.COMPLETED, created_at=old)
        done.steps = [TaskStep(task_id=done.id, description="s", tool="t")]
        failed = Task(goal="failed", status=TaskStatus.FAILED, created_at=old)
        cancelled = Task(goal="cancelled", status=TaskStatus.CANCELLED, created_at=old)
        fresh = Task(goal="fresh", status=TaskStatus.COMPLETED)
        running = Task(goal="running", status=TaskStatus.RUNNING, created_at=old)
        paused = Task(goal="paused", status=TaskStatus.PAUSED, created_at=old)
        for t in (done, failed, cancelled, fresh, running, paused):
            await store.save_task(t)

        removed = await store.purge_finished(30 * 24 * 3600)

        assert removed == 3
        remaining = {t.goal for t in await store.list_tasks()}
        assert remaining == {"fresh", "running", "paused"}
        assert await store.load_task(done.id) is None
        assert await store._fetchval("SELECT COUNT(*) FROM task_steps WHERE task_id = ?", (done.id,)) == 0

    @pytest.mark.asyncio
    async def test_purge_finished_noop_on_empty_store(self, store: TaskStore):
        assert await store.purge_finished() == 0


class TestTaskPlanner:
    @patch("raven.core.task_engine.planner.LLMRouter")
    async def test_plan_parses_response(self, mock_llm_cls, registry: ToolRegistry):
        mock_llm = MagicMock()
        mock_llm.complete_stream = lambda messages, model=None, tools=None: _async_gen(
            [
                '{"summary": "test plan", "steps": [{"description": "search", "tool": "web_search", "params": {"query": "x"}}]}'
            ]
        )
        from raven.core.task_engine.planner import TaskPlanner

        planner = TaskPlanner(registry)
        task = await planner.plan("test goal", mock_llm)
        assert task.goal == "test goal"
        assert task.plan_summary == "test plan"
        assert len(task.steps) == 1
        assert task.steps[0].tool == "web_search"

    @patch("raven.core.task_engine.planner.LLMRouter")
    async def test_plan_fallback_on_bad_json(self, mock_llm_cls):
        mock_llm = MagicMock()
        mock_llm.complete_stream = lambda messages, model=None, tools=None: _async_gen(["garbage response"])
        from raven.core.task_engine.planner import TaskPlanner

        planner = TaskPlanner(ToolRegistry())
        task = await planner.plan("test", mock_llm)
        assert task.steps == []

    @patch("raven.core.task_engine.planner.LLMRouter")
    async def test_plan_survives_null_steps(self, mock_llm_cls):
        mock_llm = MagicMock()
        mock_llm.complete_stream = lambda messages, model=None, tools=None: _async_gen(
            ['{"summary": "s", "steps": null}']
        )
        from raven.core.task_engine.planner import TaskPlanner

        planner = TaskPlanner(ToolRegistry())
        task = await planner.plan("test", mock_llm)
        assert task.steps == []
        assert task.plan_summary == "s"

    @patch("raven.core.task_engine.planner.LLMRouter")
    async def test_plan_skips_non_object_steps(self, mock_llm_cls, registry: ToolRegistry):
        mock_llm = MagicMock()
        mock_llm.complete_stream = lambda messages, model=None, tools=None: _async_gen(
            ['{"summary": "s", "steps": ["do thing", {"description": "ok", "tool": "web_search", "params": {}}]}']
        )
        from raven.core.task_engine.planner import TaskPlanner

        planner = TaskPlanner(registry)
        task = await planner.plan("test", mock_llm)
        assert len(task.steps) == 1
        assert task.steps[0].tool == "web_search"

    @patch("raven.core.task_engine.planner.LLMRouter")
    async def test_plan_coerces_non_object_params(self, mock_llm_cls, registry: ToolRegistry):
        mock_llm = MagicMock()
        mock_llm.complete_stream = lambda messages, model=None, tools=None: _async_gen(
            ['{"summary": "s", "steps": [{"description": "d", "tool": "web_search", "params": "a=1"}]}']
        )
        from raven.core.task_engine.planner import TaskPlanner

        planner = TaskPlanner(registry)
        task = await planner.plan("test", mock_llm)
        assert len(task.steps) == 1
        assert task.steps[0].params == {}

    @patch("raven.core.task_engine.planner.LLMRouter")
    async def test_plan_survives_non_object_response(self, mock_llm_cls):
        mock_llm = MagicMock()
        mock_llm.complete_stream = lambda messages, model=None, tools=None: _async_gen(["[1, 2, 3]"])
        from raven.core.task_engine.planner import TaskPlanner

        planner = TaskPlanner(ToolRegistry())
        task = await planner.plan("test", mock_llm)
        assert task.steps == []


class TestTaskRunner:
    async def test_submit_and_complete(self, store: TaskStore, registry: ToolRegistry, task: Task):
        from raven.core.task_engine.runner import TaskRunner

        runner = TaskRunner(store, registry)
        result = await runner.submit(task)
        assert result.status == TaskStatus.PENDING

        completed = await runner.wait(task.id, timeout=10)
        assert completed is not None
        assert completed.status == TaskStatus.COMPLETED
        assert len(completed.steps) == 2
        assert completed.steps[0].status == TaskStatus.COMPLETED
        assert completed.steps[1].status == TaskStatus.COMPLETED

    async def test_cancel(self, store: TaskStore, registry: ToolRegistry, task: Task):
        from raven.core.task_engine.runner import TaskRunner

        runner = TaskRunner(store, registry)
        await runner.submit(task)

        cancelled = await runner.cancel(task.id)
        assert cancelled is True

        completed = await runner.wait(task.id, timeout=10)
        assert completed is not None
        assert completed.status == TaskStatus.CANCELLED

    async def test_cancel_nonexistent(self, store: TaskStore, registry: ToolRegistry):
        from raven.core.task_engine.runner import TaskRunner

        runner = TaskRunner(store, registry)
        cancelled = await runner.cancel("nonexistent")
        assert cancelled is False

    async def test_pause_resume(self, store: TaskStore, registry: ToolRegistry):
        from raven.core.task_engine.runner import TaskRunner

        t = Task(
            goal="pause test",
            steps=[TaskStep(task_id="", order=0, description="slow", tool="slow_tool", params={})],
        )
        for s in t.steps:
            s.task_id = t.id
        await store.save_task(t)
        await store.update_status(t.id, TaskStatus.RUNNING)

        runner = TaskRunner(store, registry)
        paused = await runner.pause(t.id)
        assert paused is True

    async def test_list_tasks(self, store: TaskStore, registry: ToolRegistry, task: Task):
        from raven.core.task_engine.runner import TaskRunner

        runner = TaskRunner(store, registry)
        await store.save_task(task)
        tasks = await runner.list_tasks()
        assert len(tasks) >= 1

    async def test_get_task(self, store: TaskStore, registry: ToolRegistry, task: Task):
        from raven.core.task_engine.runner import TaskRunner

        runner = TaskRunner(store, registry)
        await store.save_task(task)
        loaded = await runner.get_task(task.id)
        assert loaded is not None
        assert loaded.goal == "test task"

    async def test_metrics_completed(self, store: TaskStore, registry: ToolRegistry, task: Task):
        from raven.core.metrics import metrics
        from raven.core.task_engine.runner import TaskRunner

        metrics.clear()
        runner = TaskRunner(store, registry)
        await runner.submit(task)
        completed = await runner.wait(task.id, timeout=10)
        assert completed is not None
        assert completed.status == TaskStatus.COMPLETED
        snap = metrics.snapshot()
        assert snap.get("raven_task_completed_total") == 1
        assert snap.get("raven_task_duration_count", 0) >= 1

    async def test_metrics_failed(self, store: TaskStore):
        from raven.core.metrics import metrics
        from raven.core.task_engine.runner import TaskRunner
        from raven.core.task_engine.tool_registry import ToolRegistry, ToolSpec

        async def slow_handler():
            await asyncio.sleep(3600)

        registry = ToolRegistry()
        registry.register(ToolSpec(name="slow", description="slow", parameters={}, handler=slow_handler, timeout=1))
        metrics.clear()
        t = Task(
            goal="timeout task",
            steps=[TaskStep(task_id="", order=0, description="slow", tool="slow", params={})],
        )
        for s in t.steps:
            s.task_id = t.id
        runner = TaskRunner(store, registry)
        await runner.submit(t)
        result = await runner.wait(t.id, timeout=10)
        assert result is not None
        assert result.status == TaskStatus.FAILED
        snap = metrics.snapshot()
        assert snap.get("raven_task_failed_total") == 1

    async def test_metrics_cancelled(self, store: TaskStore, registry: ToolRegistry, task: Task):
        from raven.core.metrics import metrics
        from raven.core.task_engine.runner import TaskRunner

        metrics.clear()
        runner = TaskRunner(store, registry)
        await runner.submit(task)
        cancelled = await runner.cancel(task.id)
        assert cancelled is True
        result = await runner.wait(task.id, timeout=10)
        assert result is not None
        assert result.status == TaskStatus.CANCELLED
        snap = metrics.snapshot()
        assert snap.get("raven_task_cancelled_total") == 1

    async def test_wait_timeout_does_not_cancel_task(self, store: TaskStore, registry: ToolRegistry):
        from raven.core.task_engine.runner import TaskRunner

        async def slow_handler():
            await asyncio.sleep(1.0)

        registry.register(ToolSpec(name="slow", description="slow", parameters={}, handler=slow_handler, timeout=30))
        t = Task(
            goal="shield test",
            steps=[TaskStep(task_id="", order=0, description="slow", tool="slow", params={})],
        )
        for s in t.steps:
            s.task_id = t.id
        runner = TaskRunner(store, registry)
        await runner.submit(t)

        early = await runner.wait(t.id, timeout=0.05)
        assert early is not None
        assert early.status != TaskStatus.CANCELLED

        final = await runner.wait(t.id, timeout=10)
        assert final is not None
        assert final.status == TaskStatus.COMPLETED

    async def test_store_failure_marks_task_failed(self, store: TaskStore, registry: ToolRegistry):
        from raven.core.metrics import metrics
        from raven.core.task_engine.runner import TaskRunner

        t = Task(
            goal="store crash",
            steps=[TaskStep(task_id="", order=0, description="ok", tool="echo", params={})],
        )
        for s in t.steps:
            s.task_id = t.id
        for s in t.steps:
            s.result = "done"
            s.status = TaskStatus.COMPLETED
        t.current_step_index = len(t.steps)

        failing_store = MagicMock(spec=store)
        failing_store.load_task = AsyncMock(return_value=t)
        failing_store.save_task = AsyncMock(side_effect=RuntimeError("db locked"))
        failing_store.update_step = AsyncMock(side_effect=RuntimeError("db locked"))
        failing_store.update_status = AsyncMock(side_effect=RuntimeError("db locked"))
        failing_store.list_tasks = AsyncMock(return_value=[t])

        metrics.clear()
        runner = TaskRunner(failing_store, registry)
        await runner._execute(t.id, asyncio.Event())
        snap = metrics.snapshot()
        assert snap.get("raven_task_failed_total") == 1

    async def test_transient_step_error_retries_then_succeeds(self, store: TaskStore):
        from raven.core.task_engine.runner import TaskRunner
        from raven.core.task_engine.tool_registry import ToolRegistry, ToolSpec

        attempts = {"n": 0}

        async def flaky():
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise RuntimeError("connection refused")
            return "recovered"

        registry = ToolRegistry()
        registry.register(ToolSpec(name="flaky", description="flaky", parameters={}, handler=flaky))
        t = Task(
            goal="retry",
            steps=[TaskStep(task_id="", order=0, description="flaky step", tool="flaky", params={})],
        )
        for s in t.steps:
            s.task_id = t.id
        runner = TaskRunner(store, registry)
        await runner.submit(t)
        done = await runner.wait(t.id, timeout=10)
        assert done is not None
        assert done.status == TaskStatus.COMPLETED
        assert attempts["n"] == 3

    async def test_step_exhausts_retries_marks_task_failed(self, store: TaskStore):
        from raven.core.task_engine.runner import TaskRunner
        from raven.core.task_engine.tool_registry import ToolRegistry, ToolSpec

        attempts = {"n": 0}

        async def always_fail():
            attempts["n"] += 1
            return "[error] service temporarily unavailable"

        registry = ToolRegistry()
        registry.register(ToolSpec(name="flaky", description="flaky", parameters={}, handler=always_fail))
        t = Task(
            goal="retry fail",
            steps=[TaskStep(task_id="", order=0, description="x", tool="flaky", params={})],
        )
        for s in t.steps:
            s.task_id = t.id
        runner = TaskRunner(store, registry)
        await runner.submit(t)
        done = await runner.wait(t.id, timeout=10)
        assert done is not None
        assert done.status == TaskStatus.FAILED
        assert attempts["n"] == 3
        assert "temporarily unavailable" in (done.error or "")

    async def test_permanent_step_error_fails_fast(self, store: TaskStore):
        from raven.core.task_engine.runner import TaskRunner
        from raven.core.task_engine.tool_registry import ToolRegistry, ToolSpec

        attempts = {"n": 0}

        async def bad_args():
            attempts["n"] += 1
            return "[error] invalid parameter: xyz"

        registry = ToolRegistry()
        registry.register(ToolSpec(name="bad", description="bad", parameters={}, handler=bad_args))
        t = Task(
            goal="perm",
            steps=[TaskStep(task_id="", order=0, description="x", tool="bad", params={})],
        )
        for s in t.steps:
            s.task_id = t.id
        runner = TaskRunner(store, registry)
        await runner.submit(t)
        done = await runner.wait(t.id, timeout=10)
        assert done is not None
        assert done.status == TaskStatus.FAILED
        assert attempts["n"] == 1

    async def test_reconcile_marks_stale_running_failed(self, store: TaskStore, registry: ToolRegistry):
        from raven.core.task_engine.runner import TaskRunner

        t = Task(goal="stale")
        step = TaskStep(task_id=t.id, order=0, description="s", tool="web_search", params={})
        step.status = TaskStatus.RUNNING
        t.steps = [step]
        t.status = TaskStatus.RUNNING
        await store.save_task(t)

        runner = TaskRunner(store, registry)
        processed = await runner.reconcile()
        assert processed == [t.id]
        loaded = await store.load_task(t.id)
        assert loaded is not None
        assert loaded.status == TaskStatus.FAILED
        assert "interrupted by process restart" in (loaded.error or "")

    async def test_reconcile_resume_requeues_to_pending(self, store: TaskStore, registry: ToolRegistry):
        from raven.core.task_engine.runner import TaskRunner

        t = Task(goal="resumable")
        step = TaskStep(task_id=t.id, order=0, description="s", tool="web_search", params={})
        step.status = TaskStatus.RUNNING
        step.error = "killed mid-flight"
        step.started_at = 1.0
        step.completed_at = 2.0
        t.steps = [step]
        t.status = TaskStatus.RUNNING
        await store.save_task(t)

        runner = TaskRunner(store, registry)
        processed = await runner.reconcile(resume=True)
        assert processed == [t.id]
        loaded = await store.load_task(t.id)
        assert loaded is not None
        assert loaded.status == TaskStatus.PENDING
        assert loaded.steps[0].status == TaskStatus.PENDING
        assert loaded.steps[0].error is None
        assert loaded.steps[0].started_at is None

    async def test_reconcile_skips_live_tasks(self, store: TaskStore, registry: ToolRegistry, task: Task):
        from raven.core.task_engine.runner import TaskRunner

        runner = TaskRunner(store, registry)
        await runner.submit(task)
        task.status = TaskStatus.RUNNING
        await store.save_task(task)
        runner._running[task.id] = asyncio.create_task(asyncio.sleep(0))
        await asyncio.sleep(0)
        processed = await runner.reconcile()
        assert processed == []


class TestSubjectRole:
    """A task step runs as the role its creator attested, and an unattested task gets least
    privilege: the registry denies restricted tools instead of running them anonymously."""

    async def test_unattested_task_denies_a_restricted_tool(
        self, store: TaskStore, registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
    ):
        registry.register(
            ToolSpec(
                name="db_query",
                description="Query the database",
                parameters={},
                handler=lambda **kw: "ran:db_query",
                dangerous=True,
            )
        )
        t = Task(
            goal="restricted",
            steps=[TaskStep(task_id="", order=0, description="query", tool="db_query", params={})],
        )
        for s in t.steps:
            s.task_id = t.id

        from raven.core.config import settings
        from raven.core.task_engine.runner import TaskRunner

        # EXEC_SECURITY=deny refuses db_query before the registry ever sees a role, so the
        # operator's exec level is opened here to keep this pair about the subject-role gate.
        monkeypatch.setattr(settings, "exec_security", "full")
        runner = TaskRunner(store, registry)
        await runner.submit(t)
        done = await runner.wait(t.id, timeout=10)
        assert done is not None
        assert done.status is TaskStatus.FAILED
        assert "no subject role" in (done.error or "")

    async def test_attested_admin_task_runs_a_restricted_tool(
        self, store: TaskStore, registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
    ):
        registry.register(
            ToolSpec(
                name="db_query",
                description="Query the database",
                parameters={},
                handler=lambda **kw: "ran:db_query",
                dangerous=True,
            )
        )
        t = Task(
            goal="restricted",
            metadata={"role": "admin"},
            steps=[TaskStep(task_id="", order=0, description="query", tool="db_query", params={})],
        )
        for s in t.steps:
            s.task_id = t.id

        from raven.core.config import settings
        from raven.core.task_engine.runner import TaskRunner

        # EXEC_SECURITY=deny refuses db_query before the registry ever sees a role, so the
        # operator's exec level is opened here to keep this pair about the subject-role gate.
        monkeypatch.setattr(settings, "exec_security", "full")
        runner = TaskRunner(store, registry)
        await runner.submit(t)
        done = await runner.wait(t.id, timeout=10)
        assert done is not None
        assert done.status is TaskStatus.COMPLETED
        assert done.steps[0].result == "ran:db_query"

    async def test_subject_role_reads_only_a_string_attestation(self):
        from raven.core.task_engine.runner import subject_role

        assert subject_role(Task(goal="g", metadata={"role": "admin"})) == "admin"
        assert subject_role(Task(goal="g")) is None
        assert subject_role(Task(goal="g", metadata={"role": 7})) is None
        assert subject_role(Task(goal="g", metadata={"role": "  "})) is None


@pytest.mark.asyncio
async def test_cancelled_submit_releases_capacity(store: TaskStore, registry: ToolRegistry):
    from raven.core.task_engine.runner import TaskRunner

    runner = TaskRunner(store, registry, max_concurrent=1)
    runner.SUBMIT_TIMEOUT = 0.1
    entered = asyncio.Event()

    async def blocked_save(_task):
        entered.set()
        await asyncio.Event().wait()

    with patch.object(store, "save_task", side_effect=blocked_save):
        submitting = asyncio.create_task(runner.submit(Task(goal="cancel submission")))
        await asyncio.wait_for(entered.wait(), timeout=1)
        submitting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await submitting

    followup = Task(goal="next")
    await runner.submit(followup)
    completed = await runner.wait(followup.id, timeout=1)
    assert completed is not None
    assert completed.status == TaskStatus.COMPLETED


@pytest.mark.asyncio
async def test_completed_step_progress_is_durable_while_next_step_runs(store: TaskStore):
    from raven.core.task_engine.runner import TaskRunner

    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def record():
        calls.append("first")
        return "saved"

    async def wait():
        entered.set()
        await release.wait()
        return "finished"

    registry = ToolRegistry()
    registry.register(ToolSpec(name="record", description="local record", parameters={}, handler=record))
    registry.register(ToolSpec(name="wait", description="local wait", parameters={}, handler=wait))
    task = Task(goal="checkpoint")
    task.steps = [
        TaskStep(task_id=task.id, order=0, description="first", tool="record"),
        TaskStep(task_id=task.id, order=1, description="second", tool="wait"),
    ]
    runner = TaskRunner(store, registry)
    await runner.submit(task)
    try:
        await asyncio.wait_for(entered.wait(), 2)
        persisted = await store.load_task(task.id)
        assert persisted is not None
        assert persisted.current_step_index == 1
        assert persisted.steps[0].status == TaskStatus.COMPLETED
        assert persisted.steps[0].result == "saved"
    finally:
        release.set()
        await runner.wait(task.id, timeout=2)
    assert calls == ["first"]


@pytest.mark.asyncio
async def test_resume_legacy_checkpoint_does_not_repeat_completed_step(store: TaskStore):
    from raven.core.task_engine.runner import TaskRunner

    first = AsyncMock(return_value="repeated")
    second = AsyncMock(return_value="finished")
    registry = ToolRegistry()
    registry.register(ToolSpec(name="record", description="local record", parameters={}, handler=first))
    registry.register(ToolSpec(name="finish", description="local finish", parameters={}, handler=second))
    task = Task(goal="legacy checkpoint", status=TaskStatus.RUNNING, current_step_index=0)
    task.steps = [
        TaskStep(
            task_id=task.id, order=0, description="first", tool="record", status=TaskStatus.COMPLETED, result="saved"
        ),
        TaskStep(task_id=task.id, order=1, description="second", tool="finish", status=TaskStatus.RUNNING),
    ]
    await store.save_task(task)
    runner = TaskRunner(store, registry)
    assert await runner.reconcile(resume=True) == [task.id]
    recovered = await store.load_task(task.id)
    assert recovered is not None
    await runner.submit(recovered)
    outcome = await runner.wait(task.id, timeout=2)
    assert outcome is not None
    assert outcome.status == TaskStatus.COMPLETED
    first.assert_not_awaited()
    second.assert_awaited_once()
    assert outcome.steps[0].result == "saved"
