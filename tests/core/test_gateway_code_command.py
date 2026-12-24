from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from raven.core.auth.models import Role
from raven.core.auth.rbac import RBAC
from raven.core.coder.models import (
    CodeFile,
    CodeSymbol,
    CodingSession,
    ReviewComment,
    ReviewSeverity,
    SessionStatus,
)
from raven.core.coder.session import CodingSessionManager
from raven.core.gateway.commands.code import CodeCommand


class _FakeGateway:
    def __init__(self) -> None:
        self._send = AsyncMock()
        self._check_permission = MagicMock(return_value=True)
        self.db = SimpleNamespace(db_path=":memory:")


def _ctx(args: list[str] | None = None) -> Any:
    return SimpleNamespace(
        args=args or [],
        user={"id": "u1"},
        event=SimpleNamespace(channel="web", session_id="sid-1", user_id="u1"),
    )


def _sent(gw: _FakeGateway) -> tuple[str, str, str]:
    call = gw._send.await_args_list[-1]
    return call.args[0], call.args[1], call.args[2]


class _FakeIndexer:
    def __init__(self, root: str) -> None:
        self.root = root
        self.index_calls: list[int] = []
        self.search_results: list[CodeFile] = []
        self.summary_data: dict[str, Any] = {"files": 3, "languages": {"python": 3}}

    def index(self, max_files: int = 5000) -> dict[str, CodeFile]:
        self.index_calls.append(max_files)
        return {}

    def search(self, query: str, max_results: int = 20) -> list[CodeFile]:
        return self.search_results

    def summary(self) -> dict[str, Any]:
        return self.summary_data


class _FakeReviewer:
    def __init__(self) -> None:
        self.comments: list[ReviewComment] = []

    async def review_file(self, file_path: str, content: str, language: str = "") -> list[ReviewComment]:
        return self.comments


class _FakeMgr:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = db_path
        self.created: list[CodingSession] = []
        self.updated: list[CodingSession] = []
        self.fetched: CodingSession | None = None
        self.closed = False

    async def close(self) -> None:
        self.closed = True

    async def create_session(self, session: CodingSession) -> CodingSession:
        self.created.append(session)
        return session

    async def get_session(self, session_id: str) -> CodingSession | None:
        return self.fetched

    async def update_session(self, session: CodingSession) -> None:
        self.updated.append(session)


@pytest.fixture(autouse=True)
def _no_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("raven.core.gateway.commands.code.get_policy_for_channel", lambda ch: None)


@pytest.fixture(autouse=True)
def _workspace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`/code` indexes and reviews the workspace root, so every test is given its own: left to the
    real root the command walks and reviews the operator's repository."""
    monkeypatch.setenv("RAVEN_WORKSPACE", str(tmp_path))


def test_code_name_and_description() -> None:
    cmd = CodeCommand(_FakeGateway())
    assert cmd.name == "code"
    assert cmd.description == "Code management"


async def test_code_policy_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "raven.core.gateway.commands.code.check_tool_allowed",
        lambda policy, action, ch: (False, "read-only channel"),
    )
    monkeypatch.setattr("raven.core.gateway.commands.code.get_policy_for_channel", lambda ch: object())
    gw = _FakeGateway()
    assert await CodeCommand(gw).execute(_ctx()) is True
    assert _sent(gw)[2] == "Access denied: read-only channel"


async def test_code_permission_denied() -> None:
    gw = _FakeGateway()
    gw._check_permission = MagicMock(return_value=False)
    assert await CodeCommand(gw).execute(_ctx()) is True
    assert _sent(gw)[2] == "Access denied: insufficient permissions"


async def test_code_help_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("raven.core.coder.session.CodingSessionManager", _FakeMgr)
    gw = _FakeGateway()
    assert await CodeCommand(gw).execute(_ctx()) is True
    assert "Code commands:" in _sent(gw)[2]


async def test_code_index_without_a_path_indexes_the_workspace_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    holder: dict[str, _FakeIndexer] = {}

    def _factory(root: str) -> _FakeIndexer:
        inst = _FakeIndexer(root)
        holder["last"] = inst
        return inst

    monkeypatch.setattr("raven.core.coder.indexer.CodeIndexer", _factory)
    monkeypatch.setattr("raven.core.coder.session.CodingSessionManager", _FakeMgr)
    gw = _FakeGateway()
    assert await CodeCommand(gw).execute(_ctx(args=["index"])) is True
    msgs = [c.args[2] for c in gw._send.await_args_list]
    assert msgs[0] == f"Indexing {tmp_path}..."
    assert holder["last"].root == str(tmp_path)
    assert "Indexed 3 files" in msgs[1]
    assert "python:3" in msgs[1]
    assert holder["last"].index_calls == [2000]


async def test_code_index_confines_a_relative_directory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    holder: dict[str, _FakeIndexer] = {}

    def _factory(root: str) -> _FakeIndexer:
        inst = _FakeIndexer(root)
        holder["last"] = inst
        return inst

    monkeypatch.setattr("raven.core.coder.indexer.CodeIndexer", _factory)
    monkeypatch.setattr("raven.core.coder.session.CodingSessionManager", _FakeMgr)
    gw = _FakeGateway()
    assert await CodeCommand(gw).execute(_ctx(args=["index", "src"])) is True
    assert holder["last"].root == str(tmp_path / "src")


async def test_code_index_workspace_escape_denied(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("raven.core.coder.session.CodingSessionManager", _FakeMgr)
    gw = _FakeGateway()
    assert await CodeCommand(gw).execute(_ctx(args=["index", str(tmp_path.parent.parent)])) is True
    msgs = [c.args[2] for c in gw._send.await_args_list]
    assert msgs[0].startswith("Access denied: path outside")
    assert len(msgs) == 1


async def test_code_search_no_args_falls_through(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("raven.core.coder.session.CodingSessionManager", _FakeMgr)
    gw = _FakeGateway()
    assert await CodeCommand(gw).execute(_ctx(args=["search"])) is True
    # "search" with no sub_args is not matched -> falls to help branch
    assert "Code commands:" in _sent(gw)[2]


async def test_code_search_no_results(monkeypatch: pytest.MonkeyPatch) -> None:
    holder: dict[str, _FakeIndexer] = {}

    def _factory(root: str) -> _FakeIndexer:
        inst = _FakeIndexer(root)
        holder["last"] = inst
        return inst

    monkeypatch.setattr("raven.core.coder.indexer.CodeIndexer", _factory)
    monkeypatch.setattr("raven.core.coder.session.CodingSessionManager", _FakeMgr)
    gw = _FakeGateway()
    assert await CodeCommand(gw).execute(_ctx(args=["search", "foo"])) is True
    assert _sent(gw)[2] == "No results for 'foo'"


async def test_code_search_with_results(monkeypatch: pytest.MonkeyPatch) -> None:
    holder: dict[str, _FakeIndexer] = {}

    def _factory(root: str) -> _FakeIndexer:
        inst = _FakeIndexer(root)
        inst.search_results = [
            CodeFile(path="a.py", language="python", symbols=[CodeSymbol(name="Alpha"), CodeSymbol(name="Beta")])
        ]
        holder["last"] = inst
        return inst

    monkeypatch.setattr("raven.core.coder.indexer.CodeIndexer", _factory)
    monkeypatch.setattr("raven.core.coder.session.CodingSessionManager", _FakeMgr)
    gw = _FakeGateway()
    assert await CodeCommand(gw).execute(_ctx(args=["search", "alpha beta"])) is True
    out = _sent(gw)[2]
    assert "Results for 'alpha beta'" in out
    assert "a.py [python] Alpha, Beta" in out


async def test_code_review_file_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("raven.core.coder.session.CodingSessionManager", _FakeMgr)
    gw = _FakeGateway()
    assert await CodeCommand(gw).execute(_ctx(args=["review", "no_such_file.py"])) is True
    assert _sent(gw)[2].startswith("File not found:")


async def test_code_review_confine_denied(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("raven.core.coder.session.CodingSessionManager", _FakeMgr)
    gw = _FakeGateway()
    assert await CodeCommand(gw).execute(_ctx(args=["review", str(tmp_path.parent.parent / "passwd")])) is True
    assert _sent(gw)[2].startswith("Access denied: path outside")


async def test_code_review_no_issues(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    f = tmp_path / "clean.py"
    f.write_text("x = 1\n", encoding="utf-8")
    rv = _FakeReviewer()
    rv.comments = []
    monkeypatch.setattr("raven.core.coder.review.CodeReviewer", lambda: rv)
    monkeypatch.setattr("raven.core.coder.session.CodingSessionManager", _FakeMgr)
    gw = _FakeGateway()
    assert await CodeCommand(gw).execute(_ctx(args=["review", str(f)])) is True
    assert _sent(gw)[2] == "✅ No issues found!"


async def test_code_review_with_issues(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    f = tmp_path / "dirty.py"
    f.write_text("x = 1\n", encoding="utf-8")
    rv = _FakeReviewer()
    rv.comments = [
        ReviewComment(line=3, severity=ReviewSeverity.CRITICAL, message="bad"),
        ReviewComment(line=7, severity=ReviewSeverity.WARNING, message="meh"),
    ]
    monkeypatch.setattr("raven.core.coder.review.CodeReviewer", lambda: rv)
    monkeypatch.setattr("raven.core.coder.session.CodingSessionManager", _FakeMgr)
    gw = _FakeGateway()
    assert await CodeCommand(gw).execute(_ctx(args=["review", str(f)])) is True
    out = _sent(gw)[2]
    assert f"Review: {f.name}" in out
    assert "🔴 L3: bad" in out
    assert "🟡 L7: meh" in out


async def test_code_review_many_comments_truncates(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    f = tmp_path / "many.py"
    f.write_text("x = 1\n", encoding="utf-8")
    rv = _FakeReviewer()
    rv.comments = [ReviewComment(line=i, severity=ReviewSeverity.SUGGESTION, message=f"s{i}") for i in range(20)]
    monkeypatch.setattr("raven.core.coder.review.CodeReviewer", lambda: rv)
    monkeypatch.setattr("raven.core.coder.session.CodingSessionManager", _FakeMgr)
    gw = _FakeGateway()
    assert await CodeCommand(gw).execute(_ctx(args=["review", str(f)])) is True
    assert "... and 5 more" in _sent(gw)[2]


async def test_code_start(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[_FakeMgr] = []

    def _factory(db_path: str | Path) -> _FakeMgr:
        m = _FakeMgr(db_path)
        captured.append(m)
        return m

    monkeypatch.setattr("raven.core.coder.session.CodingSessionManager", _factory)
    gw = _FakeGateway()
    assert await CodeCommand(gw).execute(_ctx(args=["start", "build a thing"])) is True
    assert captured[0].closed
    assert len(captured[0].created) == 1
    sess = captured[0].created[0]
    assert sess.goal == "build a thing"
    out = _sent(gw)[2]
    assert "Coding session started:" in out
    assert "Goal: build a thing" in out


async def test_code_status_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    def _factory(db_path: str | Path) -> _FakeMgr:
        m = _FakeMgr(db_path)
        m.fetched = None
        return m

    monkeypatch.setattr("raven.core.coder.session.CodingSessionManager", _factory)
    gw = _FakeGateway()
    assert await CodeCommand(gw).execute(_ctx(args=["status", "abc12345"])) is True
    assert _sent(gw)[2] == "Session not found: abc12345"


async def test_code_status_found(monkeypatch: pytest.MonkeyPatch) -> None:
    sess = CodingSession(
        user_id="u1",
        channel="web",
        goal="ship it",
        status=SessionStatus.ACTIVE,
        files=["a.py", "b.py"],
        history=[{"role": "user"}],
    )

    def _factory(db_path: str | Path) -> _FakeMgr:
        m = _FakeMgr(db_path)
        m.fetched = sess
        return m

    monkeypatch.setattr("raven.core.coder.session.CodingSessionManager", _factory)
    gw = _FakeGateway()
    assert await CodeCommand(gw).execute(_ctx(args=["status", sess.id])) is True
    out = _sent(gw)[2]
    assert f"Session: {sess.id}" in out
    assert "Goal: ship it" in out
    assert "Files: 2" in out
    assert "Messages: 1" in out


async def test_code_end_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    def _factory(db_path: str | Path) -> _FakeMgr:
        m = _FakeMgr(db_path)
        m.fetched = None
        return m

    monkeypatch.setattr("raven.core.coder.session.CodingSessionManager", _factory)
    gw = _FakeGateway()
    assert await CodeCommand(gw).execute(_ctx(args=["end", "deadbeef"])) is True
    assert _sent(gw)[2] == "Session not found: deadbeef"


async def test_code_end_marks_completed(monkeypatch: pytest.MonkeyPatch) -> None:
    sess = CodingSession(user_id="u1", channel="web", goal="x", status=SessionStatus.ACTIVE)
    captured: list[_FakeMgr] = []

    def _factory(db_path: str | Path) -> _FakeMgr:
        m = _FakeMgr(db_path)
        m.fetched = sess
        captured.append(m)
        return m

    monkeypatch.setattr("raven.core.coder.session.CodingSessionManager", _factory)
    gw = _FakeGateway()
    assert await CodeCommand(gw).execute(_ctx(args=["end", sess.id])) is True
    assert captured[0].closed
    assert captured[0].updated == [sess]
    assert sess.status is SessionStatus.COMPLETED
    assert _sent(gw)[2] == f"Session {sess.id[:8]} ended."


@pytest.mark.parametrize(
    "args",
    [["start", "new"], ["status", "{id}"], ["end", "{id}"], ["status", "missing"], ["end", "missing"]],
)
async def test_code_session_commands_release_real_store(
    args: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gw = _FakeGateway()
    gw.db.db_path = tmp_path / "commands.db"
    seeded = CodingSessionManager(gw.db.db_path)
    try:
        session = CodingSession(user_id="u1", channel="web", goal="existing")
        await seeded.create_session(session)
    finally:
        await seeded.close()

    opened: list[CodingSessionManager] = []
    original = CodingSessionManager.__init__

    def track(self: CodingSessionManager, path: str | Path) -> None:
        original(self, path)
        opened.append(self)

    monkeypatch.setattr(CodingSessionManager, "__init__", track)
    try:
        assert await CodeCommand(gw).execute(_ctx(args=[arg.replace("{id}", session.id) for arg in args]))
        assert opened
        assert all(not manager._connected for manager in opened)
    finally:
        for manager in opened:
            await manager.close()


def _role_gateway(db_path: Path) -> _FakeGateway:
    gw = _FakeGateway()
    gw.db.db_path = db_path
    access = RBAC()
    gw._check_permission = MagicMock(
        side_effect=lambda user, permission: access.has_permission(user["role"], permission)
    )
    return gw


@pytest.mark.parametrize(
    "role, allowed", [(Role.VIEWER, False), (Role.BANNED, False), (Role.USER, True), (Role.ADMIN, True)]
)
async def test_code_start_requires_write_permission(tmp_path: Path, role: Role, allowed: bool) -> None:
    gw = _role_gateway(tmp_path / "commands.db")
    ctx = _ctx(["start", "my project"])
    ctx.user["role"] = role
    await CodeCommand(gw).execute(ctx)
    store = CodingSessionManager(gw.db.db_path)
    try:
        sessions = await store.list_sessions()
        if allowed:
            assert len(sessions) == 1
            assert sessions[0].user_id == ctx.event.user_id
            assert sessions[0].channel == ctx.event.channel
            assert f"/code status {sessions[0].id}" in _sent(gw)[2]
        else:
            assert sessions == []
            assert _sent(gw)[2] == "Access denied: insufficient permissions"
    finally:
        await store.close()


@pytest.mark.parametrize(
    "role, owner, channel, operation, allowed",
    [
        (Role.VIEWER, "u1", "web", "status", True),
        (Role.VIEWER, "other", "web", "status", False),
        (Role.VIEWER, "u1", "web", "end", False),
        (Role.VIEWER, "other", "web", "end", False),
        (Role.USER, "u1", "web", "status", True),
        (Role.USER, "u1", "web", "end", True),
        (Role.USER, "other", "web", "status", False),
        (Role.USER, "other", "web", "end", False),
        (Role.USER, "u1", "telegram", "status", False),
        (Role.USER, "u1", "telegram", "end", False),
        (Role.USER, "", "", "status", False),
        (Role.ADMIN, "other", "telegram", "status", True),
        (Role.ADMIN, "other", "telegram", "end", True),
        (Role.BANNED, "u1", "web", "status", False),
    ],
)
async def test_code_session_access_is_owner_or_admin(
    tmp_path: Path, role: Role, owner: str, channel: str, operation: str, allowed: bool
) -> None:
    gw = _role_gateway(tmp_path / "commands.db")
    store = CodingSessionManager(gw.db.db_path)
    session = CodingSession(user_id=owner, channel=channel, goal="confidential goal")
    try:
        await store.create_session(session)
        ctx = _ctx([operation, session.id])
        ctx.user["role"] = role
        await CodeCommand(gw).execute(ctx)
        result = _sent(gw)[2]
        saved = await store.get_session(session.id)
        assert saved is not None
        assert saved.status is (SessionStatus.COMPLETED if allowed and operation == "end" else SessionStatus.ACTIVE)
        if allowed:
            assert ("confidential goal" if operation == "status" else "ended.") in result
        elif role is Role.BANNED or (role is Role.VIEWER and operation == "end"):
            assert result == "Access denied: insufficient permissions"
        else:
            assert result == f"Session not found: {session.id}"
    finally:
        await store.close()


async def test_code_start_requires_a_bound_identity(tmp_path: Path) -> None:
    gw = _role_gateway(tmp_path / "commands.db")
    ctx = _ctx(["start", "ownerless"])
    ctx.user["role"] = Role.USER
    ctx.event.user_id = ""
    await CodeCommand(gw).execute(ctx)
    assert _sent(gw)[2] == "Access denied: missing session identity"
    assert not gw.db.db_path.exists()
