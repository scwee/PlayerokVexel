"""One ordered Telegram delivery worker per recipient. Only navigation survives restart."""

import asyncio
import json
import logging
import time
from dataclasses import dataclass

from aiogram.exceptions import (
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)

from .diagnostics import log

TOPICS = {
    "messages": "Новое сообщение",
    "deals": "Изменение сделки",
    "lots": "Изменение лота",
    "stock": "Обновление склада",
    "reviews": "Обновление отзыва",
    "error": "Проверьте состояние бота",
    "other": "Уведомление магазина",
}
RETRY = (1, 3, 10, 30, 60)
TRANSIENT = (TelegramNetworkError, TelegramServerError, asyncio.TimeoutError, OSError)


def reference(action):
    if not action or action[0] not in {
        "chat",
        "lot",
        "deal",
        "items",
        "reviews",
        "audit",
        "health",
        "cookies",
        "plugins",
    }:
        return None
    if len(action) > 3 or any(not isinstance(v, str) or len(v) > 128 for v in action):
        return None
    return json.dumps(action)


@dataclass
class Notice:
    topic: str
    title: str
    text: object
    action: tuple | None
    attachments: tuple


class Outbox:
    def __init__(self, db, send):
        self.db = db
        self.send = send
        self.live = {}
        self.workers = {}
        self.closing = False

    @property
    def pending(self):
        return self.db.db.execute("SELECT COUNT(*) FROM notifications").fetchone()[0]

    def start(self):
        for row in self.db.db.execute("SELECT DISTINCT recipient FROM notifications"):
            self.wake(row[0])

    def wake(self, recipient):
        worker = self.workers.get(recipient)
        if not self.closing and (worker is None or worker.done()):
            self.workers[recipient] = asyncio.create_task(self.run(recipient))

    def put(self, recipient, notice):
        topic = notice.topic if notice.topic in TOPICS else "other"
        with self.db.db:
            row = self.db.db.execute(
                "INSERT INTO notifications(recipient,topic,action) VALUES(?,?,?)",
                (recipient, topic, reference(notice.action)),
            )
        if len(self.live) >= 512:
            self.live.pop(next(iter(self.live)))
        self.live[row.lastrowid] = notice
        self.wake(recipient)

    async def run(self, recipient):
        while not self.closing:
            row = self.db.db.execute(
                "SELECT * FROM notifications WHERE recipient=? ORDER BY id LIMIT 1",
                (recipient,),
            ).fetchone()
            if not row:
                return
            delay = row["due"] - time.time()
            if delay > 0:
                await asyncio.sleep(delay)
                continue
            key = row["id"]
            notice = self.live.get(key)
            if notice is None:
                action = tuple(json.loads(row["action"])) if row["action"] else None
                notice = Notice(
                    row["topic"],
                    TOPICS[row["topic"]],
                    "Сохранено до перезапуска. Откройте актуальные данные.",
                    action,
                    (),
                )
            wait = None
            try:
                await self.send(recipient, notice)
            except TelegramRetryAfter as exc:
                wait = max(0, exc.retry_after)
            except TRANSIENT:
                wait = RETRY[min(row["attempt"], len(RETRY) - 1)]
            except Exception:  # noqa: BLE001 - malformed or forbidden delivery cannot stop the next alert
                self.failed()
            if wait is not None:
                if row["attempt"] < len(RETRY):
                    log("notification_retry", level=logging.WARNING, reason="telegram")
                    with self.db.db:
                        self.db.db.execute(
                            "UPDATE notifications SET attempt=attempt+1,due=? WHERE id=?",
                            (time.time() + wait, key),
                        )
                    continue
                self.failed()
            self.live.pop(key, None)
            with self.db.db:
                self.db.db.execute("DELETE FROM notifications WHERE id=?", (key,))

    def failed(self):
        self.db.set("notify_fail", int(time.time()))
        log("notification_failed", level=logging.ERROR, reason="telegram")

    async def drain(self):
        while running := [t for t in self.workers.values() if not t.done()]:
            await asyncio.gather(*running, return_exceptions=True)

    async def close(self):
        self.closing = True
        for worker in self.workers.values():
            worker.cancel()
        await asyncio.gather(*self.workers.values(), return_exceptions=True)
        self.live.clear()
