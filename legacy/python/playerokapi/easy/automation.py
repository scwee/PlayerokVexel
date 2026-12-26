"""Опциональные сценарии продавца. Не создают файлы до явной настройки."""
from __future__ import annotations

import asyncio
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Callable

from .. import models as m
from ..autodelivery import AutoDeliveryManager
from ..core.errors import PlayerokError, UnknownMutationResultError
from ..delivery_service import AutoDeliveryService, DeliveryOutcome
from ..eventstream import Event
from .commands import Commands, Money, money, upload


class Delivery:
    def __init__(self, api: Commands, path: str | Path):
        self.api = api
        self.path = str(path)
        self.manager: AutoDeliveryManager | None = None
        self.service: AutoDeliveryService | None = None
        self.paused: set[str] = set()
        self._images: dict[str, tuple[m.FileUpload, m.SendMessage]] = {}

    def _init_manager(self) -> AutoDeliveryManager:
        if self.manager is None:
            self.manager = AutoDeliveryManager(ledger_path=self.path)
            self.service = AutoDeliveryService(chats=self.api.sdk.chats, manager=self.manager)
        return self.manager

    def add_image(self, item_id: str, image: str | Path, message: str = "Спасибо за покупку! Ваш файл во вложении.") -> None:
        """Зарегистрировать многоразовый PNG для новых продаж лота. Файл читается один раз."""
        if not item_id.strip() or (self.manager and item_id in self.manager.stock_paths):
            raise ValueError("Укажите ID лота без текстового склада")
        file = upload(image)
        if file.content_type != "image/png" or not file.content.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("Для выдачи ожидается PNG")
        text = m.SendMessage(text=message)
        self._init_manager()
        self._images[item_id] = (file, text)

    def add(self, item_id: str, stock: str | Path, message: str = "Ваш товар: {item}") -> None:
        if not item_id or "{item}" not in message or not Path(stock).is_file():
            raise ValueError("Укажите ID, существующий склад и шаблон с {item}")
        if item_id in self._images:
            raise ValueError("К этому лоту уже привязан PNG")
        manager = self._init_manager()
        manager.set_stock_path(item_id, str(stock))
        manager.set_delivery_text(item_id, message)

    def remaining(self, item_id: str) -> int:
        return self.manager.get_stock_size(item_id) if self.manager else 0

    def add_stock(self, item_id: str, values: list[str]) -> int:
        if not self.manager or item_id not in self.manager.stock_paths:
            raise ValueError("Неизвестный склад")
        from ..autodelivery import serialize_stock
        return self.manager.add_stock(item_id, serialize_stock(values))

    def pause(self, item_id: str) -> None:
        self.paused.add(item_id)

    def resume(self, item_id: str) -> None:
        self.paused.discard(item_id)

    def pending(self) -> list[tuple[str, str | None]]:
        return self.service.warn_stuck() if self.service else []

    def history(self) -> dict[str, list[tuple[str, str | None]]]:
        from ..delivery_ledger import STATES
        return ({s: self.manager.ledger.deals_in_state(s) for s in STATES}
                if self.manager and self.manager.ledger else {})

    async def handle(self, deal: m.Deal) -> DeliveryOutcome | None:
        if not self.service or not self.manager or not deal.item or deal.direction != "OUT":
            return None
        item_id = deal.item.id
        if item_id not in self.manager.stock_paths and item_id not in self._images:
            return None
        if (item_id in self.paused or deal.status != m.DealStatus.PAID or deal.has_problem
                or getattr(deal, "isAutomated", False)):
            return None
        # Снимок мог устареть за время разрыва сессии.
        current = await self.api.deal(deal.id)
        if (not current or current.id != deal.id or not current.item or current.item.id != item_id
                or current.direction != "OUT" or current.status != m.DealStatus.PAID or current.has_problem
                or not current.chat or getattr(current, "isAutomated", False)):
            return DeliveryOutcome(deal.id, None, item_id, "missing_context")
        who = await self.api.my_id()
        if item_id in self.paused:
            return None
        if current.item.user and current.item.user.id != who:
            return DeliveryOutcome(deal.id, None, item_id, "missing_context")
        if item_id in self._images:
            return await self._send_image(deal.id, current.chat.id, item_id)
        payload = {"id": deal.id, "direction": "OUT", "status": "PAID", "item": {"name": item_id}}
        armed = await self.service.handle(Event(key=deal.id, account_id=who, kind="deal.paid", payload=payload))
        if not armed or armed.action != "awaiting_chat":
            return armed
        return await self.service.handle(Event(key=deal.id, account_id=who, kind="chat.message",
                                               payload={"chatId": current.chat.id, "deal": payload}))

    async def _send_image(self, deal_id: str, chat_id: str, item_id: str) -> DeliveryOutcome:
        assert self.manager and self.manager.ledger
        ledger = self.manager.ledger
        file, message = self._images[item_id]
        if not ledger.try_reserve(deal_id, item_id):
            action = "already_delivered" if ledger.get_state(deal_id) == "sent" else "uncertain"
            return DeliveryOutcome(deal_id, chat_id, item_id, action)
        try:
            reply = await self.api.sdk.chats.send(chat_id, message, attachment=file)
            if not (reply.file or getattr(reply, "images", None) or getattr(reply, "imageLinks", None)):
                return DeliveryOutcome(deal_id, chat_id, item_id, "uncertain", "attachment_not_confirmed")
        except Exception as exc:
            # При потере ответа или отмене оставляем reserved для сверки с чатом.
            return DeliveryOutcome(deal_id, chat_id, item_id, "uncertain", type(exc).__name__)
        try:
            ledger.mark_sent(deal_id)
        except Exception as exc:
            return DeliveryOutcome(deal_id, chat_id, item_id, "ledger_error", type(exc).__name__)
        return DeliveryOutcome(deal_id, chat_id, item_id, "sent")

    def close(self) -> None:
        if self.manager and self.manager.ledger:
            self.manager.ledger.close()


@dataclass
class Schedule:
    interval: float
    max_cost: Decimal
    daily_budget: Decimal
    priority_id: str | None
    paused: bool = False


class Raising:
    """Резервируем расходы до отправки. Неопределённая попытка блокирует дальнейшие поднятия."""
    def __init__(self, api: Commands, path: str | Path):
        self.api = api
        self.path = str(path)
        self.jobs: dict[str, Schedule] = {}
        self.db: sqlite3.Connection | None = None

    def add(self, item_id: str, *, interval: float, max_cost: Money, daily_budget: Money,
            priority_id: str | None = None) -> None:
        if not item_id or interval < 1:
            raise ValueError("Укажите лот и положительный интервал")
        job = Schedule(interval, money(max_cost), money(daily_budget), priority_id)
        if self.db is None:
            self.db = sqlite3.connect(self.path, check_same_thread=False)
            self.db.execute("""CREATE TABLE IF NOT EXISTS raises(
                item TEXT, ts REAL, day TEXT, cost TEXT, state TEXT)""")
        self.jobs[item_id] = job

    def pause(self, item_id: str) -> None:
        self.jobs[item_id].paused = True

    def resume(self, item_id: str) -> None:
        self.jobs[item_id].paused = False

    def remove(self, item_id: str) -> None:
        del self.jobs[item_id]

    def history(self) -> list[tuple]:
        return self.db.execute("SELECT item,ts,day,cost,state FROM raises ORDER BY ts").fetchall() if self.db else []

    def spent_today(self, item_id: str | None = None) -> Decimal:
        day = datetime.now(timezone.utc).date().isoformat()
        return sum((Decimal(cost) for item, _, date, cost, status in self.history()
                    if date == day and status != "failed" and (item_id is None or item == item_id)), Decimal(0))

    async def tick(self, item_id: str) -> None:
        db = self.db
        job = self.jobs[item_id]
        if db is None or job.paused:
            return
        def busy() -> bool:
            return bool(db.execute("SELECT 1 FROM raises WHERE item=? AND (ts>? OR state='pending')",
                                   (item_id, time.time() - job.interval)).fetchone())
        if busy():
            return
        options = [p for p in await self.api.item_priorities(item_id)
                   if p.price is not None and 0 <= p.price <= job.max_cost
                   and (p.id == job.priority_id if job.priority_id else p.type == "PREMIUM")]
        if not options or self.jobs.get(item_id) is not job or job.paused:
            return
        choice = min(options, key=lambda p: p.price)
        if choice.price is None:
            return
        with db:
            db.execute("BEGIN IMMEDIATE")
            if busy() or self.spent_today(item_id) + choice.price > job.daily_budget:
                return
            row = db.execute("INSERT INTO raises VALUES(?,?,?,?, 'pending')", (
                item_id, time.time(), datetime.now(timezone.utc).date().isoformat(), str(choice.price))).lastrowid
        try:
            await self.api.sdk.items.raise_priority(item_id, m.PublishItem(priority_status_id=choice.id))
        except UnknownMutationResultError:
            raise
        except PlayerokError:
            with db:
                db.execute("UPDATE raises SET state='failed' WHERE rowid=?", (row,))
            raise
        with db:
            db.execute("UPDATE raises SET state='sent' WHERE rowid=?", (row,))

    async def run(self, error: Callable) -> None:
        while True:
            for item_id in list(self.jobs):
                try:
                    await self.tick(item_id)
                except Exception as exc:
                    await error(exc)
                    await asyncio.sleep(30)
            await asyncio.sleep(5)

    def close(self) -> None:
        if self.db:
            self.db.close()
