"""Session persistence — auto-save/restore agent sessions between runs."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from loguru import logger

from raven.core.config import data_path
from ravencode.runtime.agent_core import ReActAgent

_SAFE_SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def validate_session_id(session_id: str) -> str:
    if not _SAFE_SESSION_ID.match(session_id):
        raise ValueError(f"Invalid session id: {session_id!r}")
    return session_id


def _write_session_atomically(path: Path, text: str) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f"{path.stem}-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        Path(tmp_name).replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            Path(tmp_name).unlink()
        raise


class SessionStore:
    def __init__(self, storage_dir: str | Path | None = None) -> None:
        root = Path(storage_dir) if storage_dir else data_path("sessions")
        self._storage = root.expanduser().resolve()
        self._storage.mkdir(parents=True, exist_ok=True)
        self._current_session_id: str | None = None
        self._current_created: int | float | None = None

    def _path(self, session_id: str) -> Path:
        return self._storage / f"{validate_session_id(session_id)}.json"

    def list(self) -> list[dict[str, Any]]:
        sessions = []
        for f in self._storage.glob("*.json"):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    continue
                updated = data.get("updated", 0)
                if not isinstance(updated, (int, float)) or isinstance(updated, bool):
                    continue
                if isinstance(updated, float) and not math.isfinite(updated):
                    continue
                sessions.append(
                    {
                        "id": f.stem,
                        "created": data.get("created", 0),
                        "updated": updated,
                        "summary": data.get("summary", ""),
                        "steps": data.get("steps", 0),
                    }
                )
            except (json.JSONDecodeError, UnicodeError, OSError):
                continue
        return sorted(sessions, key=lambda s: s["updated"], reverse=True)

    async def save(self, agent: ReActAgent, summary: str = "") -> str:
        if self._current_session_id is None:
            self._current_session_id = f"session_{uuid.uuid4().hex[:12]}"
        session_id = self._current_session_id
        state = agent.dump_state()
        state["summary"] = summary
        now = time.time()
        created = self._current_created if self._current_created is not None else now
        state["created"] = created
        state["updated"] = now
        state["steps"] = agent.conversation.message_count
        p = self._path(session_id)
        data = json.dumps(state, ensure_ascii=False, indent=2)
        await asyncio.to_thread(_write_session_atomically, p, data)
        self._current_created = created
        logger.info("Session saved: {}", session_id)
        return session_id

    async def load(self, session_id: str) -> ReActAgent | None:
        try:
            p = self._path(session_id)
        except ValueError as exc:
            logger.error("Invalid session id: {}", session_id)
            logger.debug("{}", exc)
            return None
        if not await asyncio.to_thread(p.is_file):
            return None
        try:
            data = json.loads(await asyncio.to_thread(p.read_text, encoding="utf-8"))
            if not isinstance(data, dict):
                raise TypeError("Expected session object")
            agent = ReActAgent.load_state(data)
        except (ValueError, TypeError, AttributeError, OSError) as exc:
            logger.error("Failed to load session {}: {}", session_id, exc)
            return None
        data["updated"] = time.time()
        try:
            await asyncio.to_thread(_write_session_atomically, p, json.dumps(data, ensure_ascii=False, indent=2))
        except OSError as exc:
            # A metadata touch is not required to read a valid saved session.
            # Preserve its previous revision if the filesystem cannot commit.
            logger.warning("Could not refresh session metadata {}: {}", session_id, exc)
        # A failed resume must not redirect the next autosave to a missing or
        # damaged session file, or leave an invalid ID installed in the store.
        self._current_session_id = session_id
        created = data.get("created")
        self._current_created = (
            created if type(created) is int or (type(created) is float and math.isfinite(created)) else None
        )
        return agent

    async def delete(self, session_id: str) -> bool:
        try:
            p = self._path(session_id)
        except ValueError as exc:
            logger.error("Invalid session id: {}", session_id)
            logger.debug("{}", exc)
            return False
        if await asyncio.to_thread(p.is_file):
            await asyncio.to_thread(p.unlink)
            if self._current_session_id == session_id:
                self._current_session_id = None
                self._current_created = None
            return True
        return False


_session_store: SessionStore | None = None


def get_session_store(storage_dir: str | Path | None = None) -> SessionStore:
    global _session_store
    if _session_store is None:
        _session_store = SessionStore(storage_dir=storage_dir)
    return _session_store


async def session_save(agent: ReActAgent, summary: str = "") -> str:
    return await get_session_store().save(agent, summary)


async def session_load(session_id: str) -> ReActAgent | None:
    return await get_session_store().load(session_id)
