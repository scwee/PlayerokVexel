"""Один поток, несколько типизированных подписчиков и опциональный SQLite outbox."""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import sqlite3
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .. import models as m
from ..eventstream import Event
from .commands import ChatMessage

logger = logging.getLogger("playerokapi.events")


class SQLiteCheckpointStore:
    """Снимок и очередь фиксируются одной транзакцией. События в обработке требуют сверки."""
    def __init__(self, path: str | Path):
        if str(path) != ":memory:":
            fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
            os.close(fd)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS checkpoints(account TEXT PRIMARY KEY, snapshot TEXT);
            CREATE TABLE IF NOT EXISTS outbox(account TEXT, key TEXT, payload TEXT, claimed INTEGER DEFAULT 0,
                PRIMARY KEY(account,key));
        """)

    async def load(self, account_id: str) -> dict:
        row = self.db.execute("SELECT snapshot FROM checkpoints WHERE account=?", (account_id,)).fetchone()
        return json.loads(row[0]) if row else {}

    async def commit(self, account_id: str, checkpoint: dict, events: list[Event]) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO checkpoints VALUES(?,?)", (account_id, json.dumps(checkpoint)))
            self.db.executemany("INSERT OR IGNORE INTO outbox(account,key,payload) VALUES(?,?,?)",
                                [(account_id, e.key, e.model_dump_json()) for e in events])

    def pending(self, account_id: str, *, claimed: bool = False) -> list[Event]:
        rows = self.db.execute("SELECT payload FROM outbox WHERE account=? AND claimed=? ORDER BY rowid",
                               (account_id, int(claimed)))
        return [Event.model_validate_json(row[0]) for row in rows]

    def claim(self, event: Event) -> bool:
        with self.db:
            return self.db.execute("UPDATE outbox SET claimed=1 WHERE account=? AND key=? AND claimed=0",
                                   (event.account_id, event.key)).rowcount == 1

    def ack(self, event: Event) -> None:
        with self.db:
            self.db.execute("DELETE FROM outbox WHERE account=? AND key=?", (event.account_id, event.key))

    def close(self) -> None:
        self.db.close()


class Handlers:
    def __init__(self) -> None:
        self._callbacks: dict[str, list[tuple[Callable, dict]]] = defaultdict(list)

    def _on(self, kind: str, **filters: object) -> Callable:
        def register(callback: Callable) -> Callable:
            self._callbacks[kind].append((callback, filters))
            return callback
        return register

    def on_ready(self) -> Callable:
        return self._on("stream.ready")

    def on_message(self, *, text: str | None = None, contains: str | None = None,
                   include_mine: bool = False, include_system: bool = False) -> Callable:
        return self._on("chat.message", text=text, contains=contains, mine=include_mine, system=include_system)

    def on_payment(self, *, item_id: str | None = None) -> Callable:
        return self._on("deal.paid", item_id=item_id)

    def on_chat(self) -> Callable:
        return self._on("chat.created")

    def on_chat_update(self) -> Callable:
        return self._on("chat.updated")

    def on_item(self) -> Callable:
        return self._on("item.created")

    def on_item_update(self) -> Callable:
        return self._on("item.updated")

    def on_user_update(self) -> Callable:
        return self._on("user.updated")

    def on_deal(self) -> Callable:
        return self._on("deal.created")

    def on_deal_update(self) -> Callable:
        return self._on("deal.updated")

    def on_deal_problem(self) -> Callable:
        return self._on("deal.problem")

    def on_review(self) -> Callable:
        return self._on("review.created")

    def on_session_expired(self) -> Callable:
        return self._on("session.expired")

    def on_session_restored(self) -> Callable:
        return self._on("session.restored")

    def on_cookies_updated(self) -> Callable:
        return self._on("session.updated")

    def on_error(self) -> Callable:
        return self._on("error")

    async def _error(self, exc: Exception) -> None:
        if not self._callbacks["error"]:
            logger.error("Ошибка обработки события (%s)", type(exc).__name__)
        await self._notify("error", exc)

    async def _notify(self, kind: str, *args: Any) -> bool:
        success = True
        for callback, f in tuple(self._callbacks[kind]):
            if kind == "chat.message":
                msg = args[0]
                system = not msg.user or getattr(msg, "event", None) or getattr(msg, "isAutoResponse", False)
                if (msg.is_mine and not f["mine"]) or (system and not f["system"]):
                    continue
                if f["text"] is not None and f["text"] != msg.text:
                    continue
                if f["contains"] is not None and f["contains"].casefold() not in (msg.text or "").casefold():
                    continue
            if kind == "deal.paid" and f["item_id"] and (not args[0].item or args[0].item.id != f["item_id"]):
                continue
            try:
                result = callback(*args) if inspect.iscoroutinefunction(callback) else await asyncio.to_thread(
                    callback, *args)
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:
                success = False
                if kind != "error":
                    await self._error(exc)
                else:
                    logger.error("Ошибка on_error (%s)", type(exc).__name__)
        return success

    async def _dispatch(self, event: Event) -> bool:
        kind, payload = event.kind, event.payload
        if kind == "stream.ready":
            return await self._notify(kind)
        if kind in {"stream.error", "stream.gap"}:
            await self._error(RuntimeError(kind))
        elif kind == "chat.message":
            row = m.Message.model_validate(payload)
            msg = ChatMessage.model_validate({**payload, "chat_id": payload.get("chatId"),
                                               "is_mine": bool(row.user and row.user.id == event.account_id)})
            return await self._notify(kind, msg)
        elif kind.startswith("deal."):
            deal = m.Deal.model_validate(payload)
            if kind == "deal.paid":
                if deal.direction != "OUT" or deal.status != m.DealStatus.PAID:
                    return True
                outcome = await self.delivery.handle(deal)
                if outcome and outcome.action not in {"sent", "already_delivered"}:
                    await self._error(RuntimeError(f"Автовыдача требует проверки ({outcome.action})"))
                    return False
            return await self._notify(kind, deal)
        elif kind in {"chat.created", "chat.updated"}:
            return await self._notify(kind, m.Chat.model_validate(payload))
        elif kind in {"item.created", "item.updated"}:
            return await self._notify(kind, m.Item.model_validate(payload))
        elif kind == "user.updated":
            return await self._notify(kind, m.User.model_validate(payload))
        elif kind == "review.created":
            return await self._notify(kind, m.Review.model_validate(payload))
        return True
