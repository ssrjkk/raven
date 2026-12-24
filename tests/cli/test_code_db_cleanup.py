from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from click.testing import CliRunner

from raven.cli.code_cmd import code_group
from raven.core.coder.models import CodingSession
from raven.core.coder.session import CodingSessionManager
from raven.core.config import settings


@pytest.fixture
def session_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    path = tmp_path / "code.db"
    monkeypatch.setattr(settings, "db_path", str(path))

    async def seed() -> str:
        store = CodingSessionManager(path)
        try:
            session = CodingSession(goal="existing")
            await store.create_session(session)
            return session.id
        finally:
            await store.close()

    return asyncio.run(seed())


@pytest.mark.parametrize(
    "args",
    [["start", "new"], ["status", "{id}"], ["end", "{id}"], ["status", "missing"], ["end", "missing"]],
)
def test_code_commands_close_their_store(args: list[str], session_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # Keep the owner alive until after Click's loop has exited: the connection must be
    # explicitly closed by the command, not accidentally reclaimed by its destructor.
    opened: list[CodingSessionManager] = []
    original = CodingSessionManager.__init__

    def track(self: CodingSessionManager, path: str | Path) -> None:
        original(self, path)
        opened.append(self)

    monkeypatch.setattr(CodingSessionManager, "__init__", track)
    try:
        result = CliRunner().invoke(code_group, [a.replace("{id}", session_id) for a in args])
        assert result.exit_code == 0, result.output
        assert opened
        assert all(not store._connected for store in opened)
    finally:
        for store in opened:
            asyncio.run(store.close())
