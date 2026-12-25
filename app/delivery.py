"""Durable Discord chunk checkpoints; a failed event remains retryable."""
from __future__ import annotations

import asyncio
from datetime import datetime
from weakref import WeakValueDictionary
from typing import Any, Dict, Optional

from . import config, discord
from .db import Database

_locks: WeakValueDictionary = WeakValueDictionary()


def event_lock(db: Database, key: str) -> asyncio.Lock:
    # The service runs one worker. Serialize duplicate requests in that worker.
    identity = (db.http_url or db.sqlite_path, key)
    lock = _locks.get(identity)
    if lock is None:
        lock = asyncio.Lock()
        _locks[identity] = lock
    return lock


def realtime_sent(state: Optional[str]) -> bool:
    return state in ("realtime", "both")


async def send(db: Database, key: str, webhook: str, message: str,
               thread_name: Optional[str] = None, attachment: Optional[Dict[str, Any]] = None,
               thread_id: Optional[str] = None, force: bool = False) -> Optional[str]:
    async with event_lock(db, "delivery:" + key):
        state = await db.fetch_one("SELECT * FROM delivery_progress WHERE event_key = ?", [key])
        if state and state["completed"]:
            if not force:
                return state["message_url"] or "ok"
            await db.execute("DELETE FROM delivery_progress WHERE event_key = ?", [key])
            state = None
        if not webhook:
            return None
        if state is None:
            await db.execute(
                "INSERT INTO delivery_progress (event_key, content, thread_name, thread_id, updated_at) VALUES (?, ?, ?, ?, ?)",
                [key, message, thread_name, thread_id, datetime.now(config.JST).isoformat()])
            state = await db.fetch_one("SELECT * FROM delivery_progress WHERE event_key = ?", [key])
        elif state["next_chunk"] == 0:
            # No acknowledged part exists yet. In particular, if chart rendering
            # now fails, replace the compact text with its full textual fallback.
            await db.execute(
                "UPDATE delivery_progress SET content = ?, thread_name = ?, thread_id = ? WHERE event_key = ?",
                [message, thread_name, thread_id, key])
            state.update(content=message, thread_name=thread_name, thread_id=thread_id)
        assert state is not None

        async def checkpoint(progress):
            await db.execute(
                "UPDATE delivery_progress SET next_chunk = ?, message_url = ?, thread_id = ?, updated_at = ? WHERE event_key = ?",
                [progress["next_chunk"], progress.get("message_url"), progress.get("thread_id"),
                 datetime.now(config.JST).isoformat(), key])

        # Reuse the original text when a retry resumes a partly delivered event.
        result = await discord.post(webhook, state["content"], state.get("thread_name"), attachment,
                                    checkpoint=state, on_progress=checkpoint)
        if result:
            await db.execute(
                "UPDATE delivery_progress SET completed = 1, message_url = ?, updated_at = ? WHERE event_key = ?",
                [result, datetime.now(config.JST).isoformat(), key])
        return result
