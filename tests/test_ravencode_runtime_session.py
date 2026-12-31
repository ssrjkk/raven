from __future__ import annotations

import json
import os
from collections.abc import Generator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import ravencode.runtime.session as session_mod
from ravencode.runtime.agent_core import ReActAgent, _last_agent_var
from ravencode.runtime.session import SessionStore, get_session_store, session_load, session_save, validate_session_id


def _fake_agent() -> Any:
    return MagicMock(
        dump_state=MagicMock(return_value={"config": {"max_steps": 5}, "name": "raven", "conversation": []}),
        conversation=MagicMock(message_count=3),
    )


@pytest.fixture(autouse=True)
def reset() -> Generator[None, None, None]:
    session_mod._session_store = None
    token = _last_agent_var.set(None)
    yield
    session_mod._session_store = None
    _last_agent_var.reset(token)


class TestSessionStoreInit:
    def test_creates_dir(self, tmp_path) -> None:
        target = tmp_path / "sub" / "sessions"
        store = SessionStore(str(target))
        assert target.is_dir()


class TestSaveLoadDelete:
    async def test_save_creates_json(self, tmp_path) -> None:
        store = SessionStore(str(tmp_path))
        sid = await store.save(_fake_agent(), summary="sum")
        f = tmp_path / f"{sid}.json"
        assert f.is_file()
        data = json.loads(f.read_text(encoding="utf-8"))
        assert data["summary"] == "sum"
        assert data["steps"] == 3
        assert "created" in data and "updated" in data

    async def test_streaming_session_preserves_explicit_permissions(self, tmp_path) -> None:
        from ravencode.runtime.agent_core import AgentConfig, EventEmitter
        from ravencode.runtime.permissions import PermissionManager

        permissions = PermissionManager()
        permissions.allow("write", "previous rule")
        permissions.deny("write", "restricted")
        permissions.allow("read", "allowed")
        agent = ReActAgent(config=AgentConfig(event_emitter=EventEmitter(), permissions=permissions))
        store = SessionStore(str(tmp_path))
        sid = await store.save(agent)
        restored = await store.load(sid)
        assert restored is not None
        assert restored.config.event_emitter is None
        assert restored.config.permissions is not None
        assert restored.config.permissions.to_dict() == permissions.to_dict()
        assert restored.config.permissions.is_allowed("write") == (False, "restricted")
        assert restored.config.permissions.is_allowed("read") == (True, "")
        assert restored.config.permissions.is_allowed("other") == (True, "")

    async def test_legacy_runtime_objects_do_not_restore_broken_handlers(self, tmp_path) -> None:
        store = SessionStore(str(tmp_path))
        (tmp_path / "legacy.json").write_text(
            json.dumps({"config": {"event_emitter": "<old emitter>", "on_message": "<old callback>"}}),
            encoding="utf-8",
        )
        restored = await store.load("legacy")
        assert restored is not None
        assert restored.config.event_emitter is None
        assert restored.config.on_message is None

    @pytest.mark.parametrize(
        "invalid_rules",
        [
            "<old manager>",
            [{"tool": "write", "action": "unknown"}],
            [{"tool": "write"}],
            [None],
            [{"tool": "write", "action": "deny", "reason": []}],
        ],
    )
    async def test_invalid_saved_permissions_do_not_replace_active_session(self, tmp_path, invalid_rules) -> None:
        store = SessionStore(str(tmp_path))
        active = await store.save(_fake_agent())
        (tmp_path / "bad_permissions.json").write_text(
            json.dumps({"config": {"permissions": invalid_rules}}), encoding="utf-8"
        )
        assert await store.load("bad_permissions") is None
        assert await store.save(_fake_agent()) == active

    async def test_resumed_session_retains_usage_accounting(self, tmp_path) -> None:
        from ravencode.runtime.agent_core import AgentConfig

        agent = ReActAgent(config=AgentConfig(token_cost=(2.0, 4.0)))
        agent._record_usage({"usage": {"prompt_tokens": 1000, "completion_tokens": 500}})
        store = SessionStore(str(tmp_path))
        sid = await store.save(agent)
        restored = await store.load(sid)
        assert restored is not None
        assert restored.usage == agent.usage
        restored._record_usage({"usage": {"prompt_tokens": 2000, "completion_tokens": 1000}})
        assert restored.usage == {
            "prompt_tokens": 3000,
            "completion_tokens": 1500,
            "llm_calls": 2,
            "tool_calls": 0,
            "cost_usd": 0.012,
        }

    @pytest.mark.parametrize(
        "bad_usage",
        [
            [],
            {"prompt_tokens": True},
            {"llm_calls": -1},
            {"completion_tokens": 1.5},
            {"cost_usd": float("nan")},
        ],
    )
    async def test_invalid_usage_does_not_replace_active_session(self, tmp_path, bad_usage) -> None:
        store = SessionStore(str(tmp_path))
        active = await store.save(_fake_agent())
        (tmp_path / "bad_usage.json").write_text(json.dumps({"config": {}, "usage": bad_usage}), encoding="utf-8")
        assert await store.load("bad_usage") is None
        assert await store.save(_fake_agent()) == active

    async def test_load_missing(self, tmp_path) -> None:
        store = SessionStore(str(tmp_path))
        assert await store.load("nope") is None

    async def test_load_corrupt_json(self, tmp_path) -> None:
        store = SessionStore(str(tmp_path))
        (tmp_path / "bad.json").write_text("not json", encoding="utf-8")
        assert await store.load("bad") is None

    @pytest.mark.parametrize("bad_id", ["missing", "broken", "array", "../bad"])
    async def test_failed_resume_keeps_active_session(self, tmp_path, bad_id: str) -> None:
        store = SessionStore(str(tmp_path))
        active = await store.save(_fake_agent())
        broken = tmp_path / "broken.json"
        broken.write_text("not json", encoding="utf-8")
        array = tmp_path / "array.json"
        array.write_text("[]", encoding="utf-8")
        assert await store.load(bad_id) is None
        assert await store.save(_fake_agent()) == active
        assert broken.read_text(encoding="utf-8") == "not json"
        assert array.read_text(encoding="utf-8") == "[]"
        assert not (tmp_path / "missing.json").exists()

    async def test_load_valid(self, tmp_path) -> None:
        store = SessionStore(str(tmp_path))
        data = {
            "config": {"max_steps": 5},
            "conversation": [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
            "name": "custom",
        }
        (tmp_path / "sid1.json").write_text(json.dumps(data), encoding="utf-8")
        agent = await store.load("sid1")
        assert agent is not None
        assert agent.name == "custom"
        assert agent.config.max_steps == 5
        assert agent.conversation.messages[-1] == {"role": "user", "content": "hi"}
        # loading a session must make it the live agent, or /ask starts blank
        assert ReActAgent.last_agent() is agent

    async def test_delete_exists(self, tmp_path) -> None:
        store = SessionStore(str(tmp_path))
        (tmp_path / "sid1.json").write_text("{}", encoding="utf-8")
        assert await store.delete("sid1") is True
        assert not (tmp_path / "sid1.json").exists()

    async def test_delete_missing(self, tmp_path) -> None:
        store = SessionStore(str(tmp_path))
        assert await store.delete("nope") is False


class TestList:
    async def test_list_sorted_by_updated_desc(self, tmp_path) -> None:
        store = SessionStore(str(tmp_path))
        (tmp_path / "a.json").write_text(
            json.dumps({"created": 1, "updated": 1, "summary": "A", "steps": 2}), encoding="utf-8"
        )
        (tmp_path / "b.json").write_text(
            json.dumps({"created": 2, "updated": 3, "summary": "B", "steps": 5}), encoding="utf-8"
        )
        sessions = store.list()
        assert [s["id"] for s in sessions] == ["b", "a"]
        assert sessions[0]["summary"] == "B"
        assert sessions[0]["steps"] == 5

    async def test_list_skips_corrupt(self, tmp_path) -> None:
        store = SessionStore(str(tmp_path))
        (tmp_path / "a.json").write_text("garbage", encoding="utf-8")
        assert store.list() == []

    async def test_list_skips_non_object_and_invalid_timestamp(self, tmp_path) -> None:
        store = SessionStore(str(tmp_path))
        (tmp_path / "array.json").write_text("[]", encoding="utf-8")
        (tmp_path / "bad_time.json").write_text('{"updated": "unknown"}', encoding="utf-8")
        (tmp_path / "bad_utf8.json").write_bytes(b"\xff")
        (tmp_path / "valid.json").write_text('{"updated": 42}', encoding="utf-8")
        assert [s["id"] for s in store.list()] == ["valid"]

    async def test_list_empty(self, tmp_path) -> None:
        assert SessionStore(str(tmp_path)).list() == []


class TestGlobals:
    def test_get_session_store_singleton(self, tmp_path) -> None:
        session_mod._session_store = None
        store = get_session_store(str(tmp_path))
        assert get_session_store(str(tmp_path)) is store

    async def test_session_save_delegates(self, tmp_path, monkeypatch) -> None:
        fake_store = MagicMock()
        fake_store.save = AsyncMock(return_value="sid_abc")
        monkeypatch.setattr(session_mod, "get_session_store", lambda: fake_store)
        assert await session_save(_fake_agent(), "s") == "sid_abc"

    async def test_session_load_delegates(self, tmp_path, monkeypatch) -> None:
        fake_store = MagicMock()
        fake_store.load = AsyncMock(return_value=None)
        monkeypatch.setattr(session_mod, "get_session_store", lambda: fake_store)
        assert await session_load("x") is None


class TestValidateSessionId:
    @pytest.mark.parametrize(
        "session_id",
        ["abc123", "session_deadbeef12", "A-b_9", "x" * 128],
    )
    def test_accepts_safe_ids(self, session_id: str) -> None:
        assert validate_session_id(session_id) == session_id

    @pytest.mark.parametrize(
        "session_id",
        ["", ".", "..", "../escape", "a/b", "a\\b", "/abs/path", "x" * 129, "has space", "nul\x00", "séssion"],
    )
    def test_rejects_unsafe_ids(self, session_id: str) -> None:
        with pytest.raises(ValueError, match="Invalid session id"):
            validate_session_id(session_id)

    def test_store_path_uses_the_validator(self, tmp_path) -> None:
        store = SessionStore(str(tmp_path))
        with pytest.raises(ValueError):
            store._path("../../outside")


async def test_resume_metadata_write_failure_preserves_original_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SessionStore(tmp_path)
    agent = _fake_agent()
    sid = await store.save(agent)
    path = tmp_path / f"{sid}.json"
    original = path.read_text(encoding="utf-8")
    write_text = Path.write_text
    replace_file = os.replace

    def interrupted_direct_write(self, text, *args, **kwargs):
        if self == path:
            write_text(self, "{", encoding="utf-8")
            raise OSError("fixture write interruption")
        return write_text(self, text, *args, **kwargs)

    def interrupted_replace(source, destination, *args, **kwargs):
        if Path(destination) == path:
            raise OSError("fixture commit interruption")
        return replace_file(source, destination, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_text", interrupted_direct_write)
        patch.setattr(os, "replace", interrupted_replace)
        patch.setattr(ReActAgent, "load_state", MagicMock(return_value=agent))
        assert await store.load(sid) is agent

    assert path.read_text(encoding="utf-8") == original
    assert list(tmp_path.glob("*.tmp")) == []


async def test_session_creation_time_survives_saves_and_resumes(tmp_path, monkeypatch) -> None:
    clock = MagicMock()
    monkeypatch.setattr(session_mod, "time", clock)
    agent = _fake_agent()
    store = SessionStore(tmp_path)
    clock.time.return_value = 100.0
    sid = await store.save(agent)
    clock.time.return_value = 200.0
    assert await store.save(agent) == sid
    assert (store.list()[0]["created"], store.list()[0]["updated"]) == (100.0, 200.0)

    resumed = SessionStore(tmp_path)
    monkeypatch.setattr(ReActAgent, "load_state", MagicMock(return_value=agent))
    clock.time.return_value = 300.0
    loaded = await resumed.load(sid)
    assert loaded is not None
    assert loaded is agent
    clock.time.return_value = 400.0
    assert await resumed.save(loaded) == sid
    assert (resumed.list()[0]["created"], resumed.list()[0]["updated"]) == (100.0, 400.0)


async def test_autosave_after_deleting_active_session_starts_new_record(tmp_path) -> None:
    store = SessionStore(tmp_path)
    agent = _fake_agent()
    old = await store.save(agent)
    assert await store.delete(old)
    new = await store.save(agent)
    assert new != old
    assert [row["id"] for row in store.list()] == [new]
