from __future__ import annotations

import asyncio
import re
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


def test_code_start_prints_an_id_that_status_can_use(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "code.db"))
    runner = CliRunner()
    started = runner.invoke(code_group, ["start", "my project", "--project", str(tmp_path)])
    assert started.exit_code == 0, started.output
    match = re.search(r"raven code status ([0-9a-f]{12})", started.output)
    assert match is not None, started.output
    status = runner.invoke(code_group, ["status", match.group(1)])
    assert status.exit_code == 0, status.output
    assert "Goal: my project" in status.output
