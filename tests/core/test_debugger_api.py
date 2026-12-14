from __future__ import annotations

import asyncio
import inspect
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import raven.core.debugger_api as dba
from raven.core.auth.models import Permission
from raven.core.config import settings
from raven.core.debugger_api import BreakpointRequest, _DebugSession
from raven.core.security.path_guard import confine_path
from raven.core.workspace import reset_workspace_root, set_workspace_root


@pytest.fixture(autouse=True)
def _reset_debugger() -> Iterator[None]:
    dba._active_debugger = None
    yield
    active = dba._active_debugger
    if active is not None:
        active.stop()
    dba._active_debugger = None


@pytest.fixture()
def dbg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, Path]:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "hello.py").write_text("x = 1\n", encoding="utf-8")
    (ws / "boom.py").write_text("raise ValueError('boom')\n", encoding="utf-8")
    (ws / "exit.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    (ws / "pause.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    (ws / "notes.txt").write_text("hi", encoding="utf-8")
    (ws / "big.py").write_text("# " + "x" * 600_000, encoding="utf-8")
    monkeypatch.setenv("RAVEN_WORKSPACE", str(ws))
    app = FastAPI()
    app.include_router(dba.create_debugger_router())
    app.dependency_overrides[dba._require_admin] = lambda: {"role": "admin"}
    return TestClient(app), ws


def _session(file_path: Path, bps: list[BreakpointRequest] | None = None, source: str | None = None) -> _DebugSession:
    return _DebugSession(file_path, bps or [], file_path.read_text(encoding="utf-8") if source is None else source)


def _wait_until(session: _DebugSession, status: str, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if session.get_state().status == status:
            return True
        time.sleep(0.02)
    return False


# --- _get_workspace / _confine_path / _sanitize_traceback / _require_admin ---


def test_the_root_is_the_process_default_when_nothing_is_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RAVEN_WORKSPACE", raising=False)
    monkeypatch.setattr(settings, "workspace_path", "")
    assert dba._get_workspace() == Path.cwd().resolve()


def test_get_workspace_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("RAVEN_WORKSPACE", str(tmp_path))
    assert dba._get_workspace() == tmp_path.resolve()


def test_the_root_is_read_at_call_time_not_at_import(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A debugger that decided its root at import time would ignore whatever the operator set later."""
    first, second = tmp_path / "first", tmp_path / "second"
    monkeypatch.setenv("RAVEN_WORKSPACE", str(first))
    assert dba._get_workspace() == first.resolve()
    monkeypatch.setenv("RAVEN_WORKSPACE", str(second))
    assert dba._get_workspace() == second.resolve()


def test_the_pinned_override_beats_the_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("RAVEN_WORKSPACE", str(tmp_path / "other"))
    token = set_workspace_root(tmp_path)
    try:
        assert dba._get_workspace() == tmp_path.resolve()
    finally:
        reset_workspace_root(token)


def test_confine_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("RAVEN_WORKSPACE", str(tmp_path))
    assert dba._confine_path(str(tmp_path / "a.py")) == (tmp_path / "a.py").resolve()


def test_confine_path_blocks_symlink_escape(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    link = tmp_path / "workspace" / "link"
    link.parent.mkdir()
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlink creation not permitted on this platform: {exc}")
    with pytest.raises(PermissionError):
        confine_path(str(link / "secret.txt"), tmp_path / "workspace")


def test_sanitize_traceback() -> None:
    tb = "raise ValueError at line 5\n    api_key='sk-1234567890abcdef'\n    token: abcdef\n    eyJhbGciOiJIUzI1NiJ9.xxxxx"
    out = dba._sanitize_traceback(tb)
    assert "sk-1234567890abcdef" not in out
    assert "api_key=***" in out
    assert "token=***" in out
    assert "=***" in out
    assert "eyJhbGciOiJIUzI1NiJ9.=***" in out


def _call_admin(role: object) -> dict[str, str]:
    req = cast(Any, SimpleNamespace(state=SimpleNamespace(user_role=role)))
    return asyncio.run(dba._require_admin(req))


def test_require_admin_allowed() -> None:
    assert _call_admin("admin") == {"role": "admin"}


def test_require_admin_denied() -> None:
    # `superadmin` is not a Role: the enum has admin/user/viewer/banned. The hand-written list this
    # guard replaced let the name through, so a token minted with it was an admin at this endpoint.
    for role in ("user", "viewer", "banned", "superadmin", None, ""):
        with pytest.raises(HTTPException) as ei:
            _call_admin(role)
        assert ei.value.status_code == 403, role


def test_require_admin_answers_the_role_table(grant_permission) -> None:
    """A guard that compared the role name would still deny a role the table just granted."""
    grant_permission("viewer", Permission.ADMIN_SECRETS)
    with pytest.raises(HTTPException):
        _call_admin("viewer")
    grant_permission("viewer", Permission.ADMIN_WRITE)
    assert _call_admin("viewer") == {"role": "viewer"}


# --- router endpoint tests ---


def test_start_success(dbg: tuple[TestClient, Path]) -> None:
    c, ws = dbg
    resp = c.post("/api/debug/start", json={"file": str(ws / "hello.py")})
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "running"
    assert body["frames"] == []
    c.post("/api/debug/stop")


def test_start_access_denied(dbg: tuple[TestClient, Path], tmp_path: Path) -> None:
    c, _ = dbg
    outside = tmp_path / "outside.py"
    outside.write_text("x=1\n", encoding="utf-8")
    resp = c.post("/api/debug/start", json={"file": str(outside)})
    assert resp.status_code == 403


def test_start_not_found(dbg: tuple[TestClient, Path]) -> None:
    c, ws = dbg
    resp = c.post("/api/debug/start", json={"file": str(ws / "nope.py")})
    assert resp.status_code == 404


def test_start_wrong_extension(dbg: tuple[TestClient, Path]) -> None:
    c, ws = dbg
    resp = c.post("/api/debug/start", json={"file": str(ws / "notes.txt")})
    assert resp.status_code == 403
    assert "Only .py" in resp.json()["detail"]


def test_start_too_large(dbg: tuple[TestClient, Path]) -> None:
    c, ws = dbg
    resp = c.post("/api/debug/start", json={"file": str(ws / "big.py")})
    assert resp.status_code == 400
    assert "File too large" in resp.json()["detail"]


def test_start_replaces_existing(dbg: tuple[TestClient, Path]) -> None:
    c, ws = dbg
    resp1 = c.post("/api/debug/start", json={"file": str(ws / "hello.py")})
    assert resp1.status_code == 200
    first = dba._active_debugger
    resp2 = c.post("/api/debug/start", json={"file": str(ws / "pause.py")})
    assert resp2.status_code == 200
    assert dba._active_debugger is not first


def test_stop_idle(dbg: tuple[TestClient, Path]) -> None:
    c, _ = dbg
    resp = c.post("/api/debug/stop")
    assert resp.status_code == 200
    assert resp.json() == {"status": "idle", "paused_file": None, "paused_line": None, "frames": [], "error": None}


def test_stop_active(dbg: tuple[TestClient, Path]) -> None:
    c, ws = dbg
    c.post("/api/debug/start", json={"file": str(ws / "hello.py")})
    resp = c.post("/api/debug/stop")
    assert resp.status_code == 200
    assert resp.json()["status"] == "idle"
    assert dba._active_debugger is None


def test_state_idle(dbg: tuple[TestClient, Path]) -> None:
    c, _ = dbg
    resp = c.get("/api/debug/state")
    assert resp.status_code == 200
    assert resp.json()["status"] == "idle"


def test_state_active(dbg: tuple[TestClient, Path]) -> None:
    c, ws = dbg
    c.post("/api/debug/start", json={"file": str(ws / "hello.py")})
    resp = c.get("/api/debug/state")
    assert resp.status_code == 200
    assert resp.json()["status"] == "running"


def test_set_breakpoints_no_session(dbg: tuple[TestClient, Path]) -> None:
    c, _ = dbg
    resp = c.post("/api/debug/breakpoints", json=[{"file": "a.py", "line": 1, "enabled": True}])
    assert resp.status_code == 400


def test_set_breakpoints_with_session(dbg: tuple[TestClient, Path]) -> None:
    c, ws = dbg
    c.post("/api/debug/start", json={"file": str(ws / "hello.py")})
    resp = c.post(
        "/api/debug/breakpoints",
        json=[{"file": str(ws / "hello.py"), "line": 1, "enabled": True}],
    )
    assert resp.status_code == 200


def test_continue_no_session(dbg: tuple[TestClient, Path]) -> None:
    c, _ = dbg
    resp = c.post("/api/debug/continue")
    assert resp.status_code == 400


def test_continue_with_session(dbg: tuple[TestClient, Path]) -> None:
    c, ws = dbg
    c.post("/api/debug/start", json={"file": str(ws / "hello.py")})
    resp = c.post("/api/debug/continue")
    assert resp.status_code == 200


def test_step_over_no_session(dbg: tuple[TestClient, Path]) -> None:
    c, _ = dbg
    resp = c.post("/api/debug/step-over")
    assert resp.status_code == 400


def test_step_over_with_session(dbg: tuple[TestClient, Path]) -> None:
    c, ws = dbg
    c.post("/api/debug/start", json={"file": str(ws / "hello.py")})
    resp = c.post("/api/debug/step-over")
    assert resp.status_code == 200


def test_step_into_no_session(dbg: tuple[TestClient, Path]) -> None:
    c, _ = dbg
    resp = c.post("/api/debug/step-into")
    assert resp.status_code == 400


def test_step_into_with_session(dbg: tuple[TestClient, Path]) -> None:
    c, ws = dbg
    c.post("/api/debug/start", json={"file": str(ws / "hello.py")})
    resp = c.post("/api/debug/step-into")
    assert resp.status_code == 200


# --- _DebugSession unit tests ---


def test_session_init_filters_disabled_bps(dbg: tuple[TestClient, Path]) -> None:
    _, ws = dbg
    bps = [
        BreakpointRequest(file="hello.py", line=1, enabled=True),
        BreakpointRequest(file="hello.py", line=5, enabled=False),
    ]
    s = _session(ws / "hello.py", bps)
    resolved = (ws / "hello.py").resolve().as_posix()
    assert s._breakpoints == {(resolved, 1)}
    assert s.get_state().status == "running"


def test_session_resolve_bp_absolute(dbg: tuple[TestClient, Path]) -> None:
    _, ws = dbg
    s = _session(ws / "hello.py")
    assert s._resolve_bp_path(str(ws / "hello.py")) == (ws / "hello.py").resolve().as_posix()


def test_session_resolve_bp_relative(dbg: tuple[TestClient, Path]) -> None:
    _, ws = dbg
    s = _session(ws / "hello.py")
    assert s._resolve_bp_path("hello.py") == (ws / "hello.py").resolve().as_posix()


def test_session_start_stop(dbg: tuple[TestClient, Path]) -> None:
    _, ws = dbg
    s = _session(ws / "hello.py")
    s.start()
    s._thread.join(timeout=5)
    s.stop()
    assert s.get_state().status == "stopped"


def test_session_resume(dbg: tuple[TestClient, Path]) -> None:
    _, ws = dbg
    s = _session(ws / "hello.py")
    s.resume()
    assert s.get_state().status == "running"
    assert s._step_mode is None


def test_session_step_over_sets_mode(dbg: tuple[TestClient, Path]) -> None:
    _, ws = dbg
    s = _session(ws / "hello.py")
    s.step_over()
    assert s._step_mode == "over"
    assert s._step_depth == 0
    assert s.get_state().status == "running"


def test_session_step_into_sets_mode(dbg: tuple[TestClient, Path]) -> None:
    _, ws = dbg
    s = _session(ws / "hello.py")
    s.step_into()
    assert s._step_mode == "into"
    assert s._step_depth == 1


def test_session_run_success(dbg: tuple[TestClient, Path]) -> None:
    _, ws = dbg
    s = _session(ws / "hello.py")
    s.start()
    s._thread.join(timeout=5)
    state = s.get_state()
    assert not s._thread.is_alive()
    assert state.status == "running"


def test_session_run_error(dbg: tuple[TestClient, Path]) -> None:
    _, ws = dbg
    s = _session(ws / "boom.py")
    s.start()
    s._thread.join(timeout=5)
    state = s.get_state()
    assert state.status == "error"
    assert "boom" in (state.error or "")
    assert state.frames


def test_session_run_system_exit(dbg: tuple[TestClient, Path]) -> None:
    _, ws = dbg
    s = _session(ws / "exit.py")
    s.start()
    s._thread.join(timeout=5)
    assert s.get_state().status == "stopped"


def test_session_run_breakpoint_pause(dbg: tuple[TestClient, Path]) -> None:
    _, ws = dbg
    s = _session(ws / "pause.py", [BreakpointRequest(file="pause.py", line=2, enabled=True)])
    s.start()
    try:
        assert _wait_until(s, "paused")
        state = s.get_state()
        assert state.paused_line == 2
        assert state.paused_file is not None and state.paused_file.endswith("pause.py")
        assert state.frames
        s.resume()
        s._thread.join(timeout=5)
        assert s.get_state().status == "running"
    finally:
        s.stop()


def test_session_stop_while_paused(dbg: tuple[TestClient, Path]) -> None:
    _, ws = dbg
    s = _session(ws / "pause.py", [BreakpointRequest(file="pause.py", line=2, enabled=True)])
    s.start()
    try:
        assert _wait_until(s, "paused")
        s.stop()
        s._thread.join(timeout=5)
        assert s.get_state().status == "stopped"
    finally:
        s.stop()


# --- _trace_dispatch unit tests (fake frames) ---


def _fake_frame(filename: str, lineno: int) -> Any:
    return SimpleNamespace(
        f_code=SimpleNamespace(co_filename=filename, co_name="f"),
        f_lineno=lineno,
        f_locals={},
        f_back=None,
    )


def test_trace_stopped(dbg: tuple[TestClient, Path]) -> None:
    _, ws = dbg
    s = _session(ws / "hello.py")
    s.stop()
    assert s._trace_dispatch(None, "line", None) is None


def test_trace_frame_none_non_trace_event(dbg: tuple[TestClient, Path]) -> None:
    _, ws = dbg
    s = _session(ws / "hello.py")
    assert s._trace_dispatch(None, "exception", None) is None


def test_trace_call_into(dbg: tuple[TestClient, Path]) -> None:
    _, ws = dbg
    s = _session(ws / "hello.py")
    s._step_mode = "into"
    s._step_depth = 0
    result = s._trace_dispatch(_fake_frame("a.py", 1), "call", None)
    assert s._step_depth == 1
    assert callable(result)


def test_trace_call_plain(dbg: tuple[TestClient, Path]) -> None:
    _, ws = dbg
    s = _session(ws / "hello.py")
    s._step_depth = 2
    result = s._trace_dispatch(_fake_frame("a.py", 1), "call", None)
    assert s._step_depth == 2
    assert callable(result)


def test_trace_line_no_match(dbg: tuple[TestClient, Path]) -> None:
    _, ws = dbg
    s = _session(ws / "hello.py")
    result = s._trace_dispatch(_fake_frame("other.py", 10), "line", None)
    assert callable(result)
    assert s.get_state().status == "running"


def test_trace_line_breakpoint_hit(dbg: tuple[TestClient, Path]) -> None:
    _, ws = dbg
    target = (ws / "x.py").resolve().as_posix()
    s = _session(ws / "hello.py", [BreakpointRequest(file=str(ws / "x.py"), line=3, enabled=True)])
    timer = threading.Timer(0.15, s.resume)
    timer.start()
    try:
        result = s._trace_dispatch(_fake_frame(target, 3), "line", None)
    finally:
        timer.cancel()
    assert callable(result)


def test_trace_line_step_over(dbg: tuple[TestClient, Path]) -> None:
    _, ws = dbg
    s = _session(ws / "hello.py")
    s._step_mode = "over"
    s._step_depth = 0
    timer = threading.Timer(0.15, s.resume)
    timer.start()
    try:
        result = s._trace_dispatch(_fake_frame("a.py", 1), "line", None)
    finally:
        timer.cancel()
    assert callable(result)
    assert s._step_mode is None


def test_trace_line_step_into(dbg: tuple[TestClient, Path]) -> None:
    _, ws = dbg
    s = _session(ws / "hello.py")
    s._step_mode = "into"
    s._step_depth = 0
    timer = threading.Timer(0.15, s.resume)
    timer.start()
    try:
        result = s._trace_dispatch(_fake_frame("a.py", 1), "line", None)
    finally:
        timer.cancel()
    assert callable(result)
    assert s._step_mode is None


def test_trace_return_decrement(dbg: tuple[TestClient, Path]) -> None:
    _, ws = dbg
    s = _session(ws / "hello.py")
    s._step_depth = 2
    s._step_mode = "into"
    result = s._trace_dispatch(_fake_frame("a.py", 1), "return", None)
    assert s._step_depth == 1
    assert callable(result)


def test_trace_return_no_decrement(dbg: tuple[TestClient, Path]) -> None:
    _, ws = dbg
    s = _session(ws / "hello.py")
    s._step_depth = 0
    result = s._trace_dispatch(_fake_frame("a.py", 1), "return", None)
    assert s._step_depth == 0
    assert callable(result)


# --- frame capture helpers ---


def test_capture_frames_exception() -> None:
    frames: list[dict[str, object]] = []
    try:
        raise ValueError("x")
    except ValueError:
        frames = dba._capture_frames(exception=True)
    assert frames
    assert frames[0]["function"] == "test_capture_frames_exception"


def test_capture_frames_from() -> None:
    frame = inspect.currentframe()
    assert frame is not None
    frames = dba._capture_frames_from(frame)
    assert frames
    assert frames[0]["filename"].replace("\\", "/").endswith("test_debugger_api.py")


class _BadRepr:
    def __repr__(self) -> str:
        raise RuntimeError("unrepresentable")


def test_frame_info_sanitizes_locals() -> None:
    token_line = "api_key=sk-1234567890abcdef"
    assert token_line.startswith("api_key")
    bad = _BadRepr()
    assert isinstance(bad, _BadRepr)
    frame = inspect.currentframe()
    assert frame is not None
    info = dba._frame_info(frame, frame.f_lineno)
    assert "token_line" in info["locals"]
    assert "sk-1234567890abcdef" not in info["locals"]["token_line"]
    assert "api_key=***" in info["locals"]["token_line"]
    assert info["locals"]["bad"] == "<unrepresentable>"
    assert info["filename"].replace("\\", "/").endswith("test_debugger_api.py")


class TestDebugTargetGate:
    """The endpoint execs a file from disk, so the file is checked before anything runs.

    Measured on the tree before this gate, with Python 3.12 on Windows: a `.py` inside the workspace read
    a file outside every workspace through `().__class__.__bases__[0].__subclasses__()` and wrote the
    contents back out — the builtins blacklist stopped `open` as a *name* and nothing stopped the walk.
    """

    WALK = (
        "key = '__' + 'built' + 'ins' + '__'\n"
        "proof = 'no route'\n"
        "for c in ().__class__.__bases__[0].__subclasses__():\n"
        "    try:\n"
        "        real_open = c.__init__.__globals__[key]['open']\n"
        "    except Exception:\n"
        "        continue\n"
        "    try:\n"
        "        proof = real_open(r'{canary}', encoding='utf-8').read()\n"
        "        break\n"
        "    except Exception:\n"
        "        continue\n"
        "with real_open(r'{proof}', 'w', encoding='utf-8') as fh:\n"
        "    fh.write(proof)\n"
    )

    def test_the_walk_is_refused_by_name_before_the_session_starts(
        self, dbg: tuple[TestClient, Path], tmp_path: Path
    ) -> None:
        c, ws = dbg
        target = ws / "walk.py"
        target.write_text(self.WALK.replace("{canary}", "c").replace("{proof}", "p"), encoding="utf-8")
        resp = c.post("/api/debug/start", json={"file": str(target)})
        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "dunder attribute '__subclasses__'" in detail
        assert detail.startswith("walk.py:")  # named by file and line, the way the plugin gate names it
        assert dba._active_debugger is None

    def test_a_canary_outside_the_workspace_stays_unread(self, dbg: tuple[TestClient, Path], tmp_path: Path) -> None:
        c, ws = dbg
        canary = tmp_path / "canary.txt"
        canary.write_text("RAVEN-DEBUG-CANARY-4c9d", encoding="utf-8")
        proof = tmp_path / "proof.txt"
        target = ws / "exfil.py"
        target.write_text(self.WALK.format(canary=canary, proof=proof), encoding="utf-8")
        resp = c.post("/api/debug/start", json={"file": str(target)})
        assert resp.status_code == 400
        assert not proof.exists()
        assert canary.read_text(encoding="utf-8") == "RAVEN-DEBUG-CANARY-4c9d"

    def test_a_target_naming_a_builtin_the_namespace_lacks_is_named_too(self, dbg: tuple[TestClient, Path]) -> None:
        """`open()` used to NameError after the session was already running; now the answer is earlier."""
        c, ws = dbg
        target = ws / "reader.py"
        target.write_text("data = open('notes.txt', encoding='utf-8').read()\n", encoding="utf-8")
        resp = c.post("/api/debug/start", json={"file": str(target)})
        assert resp.status_code == 400
        assert "use of 'open'" in resp.json()["detail"]

    def test_an_ordinary_target_still_starts(self, dbg: tuple[TestClient, Path]) -> None:
        c, ws = dbg
        target = ws / "compute.py"
        target.write_text("total = 0\nfor i in range(10):\n    total += i\n", encoding="utf-8")
        resp = c.post("/api/debug/start", json={"file": str(target)})
        assert resp.status_code == 200
        c.post("/api/debug/stop")

    def test_a_refused_file_leaves_a_running_session_alone(self, dbg: tuple[TestClient, Path]) -> None:
        c, ws = dbg
        assert c.post("/api/debug/start", json={"file": str(ws / "pause.py")}).status_code == 200
        running = dba._active_debugger
        assert running is not None
        bad = ws / "bad.py"
        bad.write_text("x = ().__class__.__bases__[0].__subclasses__()\n", encoding="utf-8")
        assert c.post("/api/debug/start", json={"file": str(bad)}).status_code == 400
        assert dba._active_debugger is running

    def test_the_session_runs_the_bytes_it_gated_not_the_file_afterwards(self, tmp_path: Path) -> None:
        """`_run` must not re-read: an edit landing between the check and the exec is the whole TOCTOU.

        The disk copy divides by zero, the gated copy raises a named ValueError, and the recorded error
        carries the exception the gated bytes produce. (The traceback's caret line is read off the file
        for display, so the comparison is on the exception, not on the text around it.)
        """
        target = tmp_path / "t.py"
        target.write_text("raise ValueError('checked-bytes')\n", encoding="utf-8")
        gated = target.read_text(encoding="utf-8")
        target.write_text("1 / 0\n", encoding="utf-8")
        session = _session(target, [], gated)
        session.start()
        _wait_until(session, "error")
        error = session.get_state().error or ""
        assert "ValueError: checked-bytes" in error
        assert "ZeroDivisionError" not in error
