from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException, Request
from loguru import logger

from raven.core.auth.guards import require_permission
from raven.core.auth.models import Permission
from raven.core.auth.rbac import rbac
from raven.core.config import settings
from raven.core.monitor.engine import MonitorEngine
from raven.core.routine.engine import RoutineEngine

if TYPE_CHECKING:
    from raven.core.features import FeatureFlags
    from raven.core.gateway.gateway import Gateway


def create_ops_router(gateway: Gateway, features: FeatureFlags) -> APIRouter:
    router = APIRouter()

    @router.get("/api/monitor/list")
    async def api_monitor_list(request: Request, limit: int = 50, offset: int = 0):
        eng: MonitorEngine = request.app.state.monitor_engine
        limit = min(limit, 1000)
        items = [
            {
                "id": m.id,
                "name": m.name,
                "type": m.type.value,
                "target": m.target,
                "interval_seconds": m.interval_seconds,
                "effective_interval": eng.effective_interval(m.id, m.interval_seconds),
                "status": m.status.value,
                "group": m.group,
                "last_check": {"status": m.last_check.status, "checked_at": m.last_check.checked_at}
                if m.last_check
                else None,
            }
            for m in await eng.list_monitors(limit=limit, offset=offset)
        ]
        return {"items": items, "total": await eng.count_monitors(), "limit": limit, "offset": offset, "version": 1}

    @router.get("/api/monitor/slo")
    async def api_monitor_slo(request: Request, limit: int = 100, offset: int = 0):
        eng: MonitorEngine = request.app.state.monitor_engine
        limit = min(limit, 1000)
        items = await eng.slo_report(limit=limit, offset=offset)
        return {"items": items, "total": len(items), "limit": limit, "offset": offset, "version": 1}

    @router.post("/api/monitor/{action}/{monitor_id}")
    async def api_monitor_toggle(request: Request, action: str, monitor_id: str):
        eng: MonitorEngine = request.app.state.monitor_engine
        if action not in ("pause", "resume"):
            raise HTTPException(400, f"Unknown monitor action '{action}'")
        changed = await eng.pause_monitor(monitor_id) if action == "pause" else await eng.resume_monitor(monitor_id)
        if not changed:
            raise HTTPException(404, f"Monitor '{monitor_id}' not found")
        return {"ok": True, "action": action}

    @router.get("/api/tools/policy")
    async def api_tools_policy():
        from raven.core.tools_rbac import ToolPolicyStore
        from raven.tools.register_all import create_tool_registry

        policy = ToolPolicyStore()
        reg = create_tool_registry()
        tools = [
            {
                "name": t.name,
                "category": t.category,
                "dangerous": t.dangerous,
                "allowed_roles": reg.effective_allowed_roles(t.name),
            }
            for t in reg.list()
        ]
        return {"policy": policy.all(), "tools": tools, "version": 1}

    @router.post("/api/tools/policy")
    async def api_tools_policy_set(body: dict[str, Any]):
        from raven.core.tools_rbac import ToolPolicyStore

        tool = str(body.get("tool", ""))
        if not tool:
            raise HTTPException(400, "tool required")
        policy = ToolPolicyStore()
        roles = body.get("roles")
        if roles is None:
            policy.remove(tool)
        else:
            policy.set(tool, [str(r) for r in roles])
        policy.save()
        return {"ok": True, "tool": tool, "roles": policy.get(tool), "version": 1}

    @router.get("/api/routine/list")
    async def api_routine_list(request: Request, limit: int = 50, offset: int = 0):
        eng: RoutineEngine = request.app.state.routine_engine
        limit = min(limit, 1000)
        items = [
            {
                "id": r.id,
                "name": r.name,
                "action": r.action.value,
                "schedule": r.schedule,
                "trigger": r.trigger.value,
                "status": r.status.value,
                "last_run_status": r.last_run_status,
            }
            for r in await eng.list_routines(limit=limit, offset=offset)
        ]
        return {
            "items": items,
            "total": await eng._store.count_routines(),
            "limit": limit,
            "offset": offset,
            "version": 1,
        }

    @router.post("/api/routine/create")
    async def api_routine_create(request: Request, body: dict[str, Any]):
        from raven.core.routine.models import Routine, RoutineAction, RoutineStatus, RoutineTrigger

        eng: RoutineEngine = request.app.state.routine_engine
        routine = Routine(
            name=body.get("name", "New Routine"),
            action=RoutineAction(body.get("action", "send_message")),
            trigger=RoutineTrigger(body.get("trigger", "manual")),
            schedule=body.get("schedule", "08:00"),
            status=RoutineStatus.ACTIVE,
            user_id=body.get("user_id", "system"),
            channel=body.get("channel", "internal"),
            config=body.get("config", {}),
        )
        await eng._store.save_routine(routine)
        return {"ok": True, "id": routine.id}

    @router.delete("/api/routine/{routine_id}")
    async def api_routine_delete(request: Request, routine_id: str):
        eng: RoutineEngine = request.app.state.routine_engine
        await eng._store.delete_routine(routine_id)
        return {"ok": True}

    @router.post("/api/routine/{action}/{routine_id}")
    async def api_routine_toggle(request: Request, action: str, routine_id: str):
        eng: RoutineEngine = request.app.state.routine_engine
        if action not in ("pause", "resume"):
            raise HTTPException(400, f"Unknown routine action '{action}'")
        changed = await eng.pause_routine(routine_id) if action == "pause" else await eng.resume_routine(routine_id)
        if not changed:
            raise HTTPException(404, f"Routine '{routine_id}' not found")
        return {"ok": True, "action": action}

    if features.is_enabled("planner"):

        @router.get("/api/task/list")
        async def api_task_list(limit: int = 50, offset: int = 0):
            from raven.core.task_engine.store import TaskStore

            store = TaskStore(settings.resolved_db_path)
            limit = min(limit, 1000)
            try:
                items = [
                    {
                        "id": t.id,
                        "goal": t.goal,
                        "status": t.status.value,
                        "steps": [
                            {"order": s.order, "description": s.description, "tool": s.tool, "status": s.status.value}
                            for s in t.steps
                        ],
                        "created_at": t.created_at,
                    }
                    for t in await store.list_tasks(limit=limit, offset=offset)
                ]
                return {
                    "items": items,
                    "total": await store.count_tasks(),
                    "limit": limit,
                    "offset": offset,
                    "version": 1,
                }
            finally:
                await store.close()

        @router.post("/api/task/run")
        async def api_task_run(body: dict[str, Any]):
            goal = body.get("goal", "")
            if not goal:
                raise HTTPException(400, "goal required")
            try:
                task = await gateway.tasks.create_and_run(
                    goal,
                    user_id=str(body.get("user_id", "ops")),
                    channel=str(body.get("channel", "ops")),
                    session_id=str(body.get("session_id", "")),
                )
            except RuntimeError as e:
                raise HTTPException(503, str(e)) from e
            return {"id": task.id}

        @router.post("/api/task/{task_id}/cancel")
        async def api_task_cancel(task_id: str):
            try:
                ok = await gateway.tasks.cancel_task(task_id)
            except RuntimeError as e:
                raise HTTPException(503, str(e)) from e
            return {"ok": ok}

    else:
        logger.debug("Task endpoints skipped (planner disabled)")

    @router.get("/api/code/list")
    async def api_code_sessions(request: Request, limit: int = 20, offset: int = 0):
        from raven.core.coder.session import CodingSessionManager

        role = require_permission(request, Permission.CODE_READ, "Coding sessions")
        is_admin = rbac.has_permission(role, Permission.ADMIN_READ)
        # HTTP accounts and WebChat use the same auth user ID. Other channels have
        # independent ID namespaces, and host CLI sessions have no channel.
        user_id = None if is_admin else str(getattr(request.state, "user_id", "") or "")
        if not is_admin and not user_id:
            raise HTTPException(403, "Coding sessions require an authenticated owner")
        channel = None if is_admin else "webchat"
        mgr = CodingSessionManager(settings.resolved_db_path)
        limit = min(limit, 1000)
        try:
            items = [
                {
                    "id": s.id,
                    "goal": s.goal,
                    "status": s.status.value,
                    "project_path": s.project_path,
                    "files": len(s.files),
                }
                for s in await mgr.list_sessions(user_id=user_id, channel=channel, limit=limit, offset=offset)
            ]
            return {
                "items": items,
                "total": await mgr.count_sessions(user_id=user_id, channel=channel),
                "limit": limit,
                "offset": offset,
                "version": 1,
            }
        finally:
            await mgr.close()

    return router
