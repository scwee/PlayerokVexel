"""
Мост между `EventStream` и складом авто-выдачи: дедупликация оплат, резерв товара,
отправка покупателю и восстановление при сбое.

Схема корреляции (подтверждена выборками GraphQL):
- событие `deal.paid` несёт сделку с `id`, `direction` и `item.name`, но **без чата** —
  операция `deals` не выбирает `chat`;
- событие `chat.message` несёт `chatId` и сообщение, у которого `deal {id, direction, status,
  item {name}}` (операция `chatMessages` выбирает `deal` через `RegularChatMessage`).

Поэтому оплата сначала фиксируется в журнале выдач (`seen_paid`) и кладётся в ожидание,
а отправка выполняется, когда приходит сообщение из чата этой сделки — ровно так же чат
узнавался в схема корреляции события оплаты и сообщения. Транзакция выдачи сохранена: `reserve()` → `mark_reserved` →
`chats.send()` → `mark_sent`; при неопределённом исходе резерв сохраняется, при отказе товар возвращается на склад (`restore()` +
`mark_restored`). Повторная выдача после перезапуска блокируется журналом.

После опроса `EventStream` по умолчанию ждёт 25 секунд. Сигнал WebSocket может
запустить следующий опрос раньше. Сделки в состоянии `reserved` из прошлого запуска
не выдаются повторно — только логируются (`warn_stuck`), разбор вручную.
"""
from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Protocol

from . import models as m
from .autodelivery import AutoDeliveryManager
from .core.errors import UnknownMutationResultError
from .eventstream import Event

logger = logging.getLogger("playerokapi.autodelivery")


class DeliveryChatsPort(Protocol):
    async def send(self, chat_id: str, message: m.SendMessage, *,
                   attachment: m.FileUpload | None = None) -> m.Message: ...


class SeedDealsPort(Protocol):
    def iter(self, *, filter: object = None, page_size: int = 50,
             limit: int | None = None) -> AsyncIterator[m.Deal]: ...


@dataclass
class DeliveryOutcome:
    """Результат обработки одного события потока сервисом выдачи."""

    deal_id: str | None
    chat_id: str | None
    item_name: str | None
    action: str
    """`awaiting_chat` | `sent` | `restored` | `no_stock` | `reserve_error` | `uncertain` |
    `already_delivered` | `skipped_not_sale` | `missing_context`."""
    detail: str | None = None


class AutoDeliveryService:
    """
    Обрабатывает события `EventStream` и выполняет выдачу через `AutoDeliveryManager`.

    :param chats: порт отправки сообщений (например, `client.chats`).
    :param manager: менеджер склада и журнала выдач.
    """

    def __init__(self, *, chats: DeliveryChatsPort, manager: AutoDeliveryManager):
        self._chats = chats
        self._manager = manager
        self._pending: dict[str, str | None] = {}  # deal_id -> item_name

    @property
    def ledger(self):
        return self._manager.ledger

    async def seed(self, deals: SeedDealsPort) -> list[str]:
        """
        Помечает текущие оплаченные (`PAID`) сделки как `seen_paid` — без выдачи задним числом.

        Вызывайте один раз при событии `stream.ready` (базовый снимок зафиксирован; всё после
        него — реальные изменения). Возвращает ID помеченных сделок.
        """
        seeded: list[str] = []
        ledger = self._manager.ledger
        async for deal in deals.iter():
            if deal.status != m.DealStatus.PAID:
                continue
            if ledger is not None:
                ledger.try_mark_seen_paid(deal.id, deal.item.name if deal.item else None)
            seeded.append(deal.id)
        return seeded

    def warn_stuck(self) -> list[tuple[str, str | None]]:
        """Логирует выдачи, прерванные в прошлом запуске (`reserved`); возвращает их список."""
        ledger = self._manager.ledger
        if ledger is None:
            return []
        try:
            stuck = ledger.deals_in_state("reserved")
        except Exception:
            logger.warning("Не удалось прочитать журнал выдач при старте", exc_info=True)
            return []
        for deal_id, item_name in stuck:
            logger.error(
                "Выдача по сделке %s (лот %r) прервалась в прошлом запуске: товар забран со склада, "
                "но отправка не подтверждена. Авто-повтор не выполняется — проверьте сделку и склад.",
                deal_id, item_name,
            )
        return stuck

    async def handle(self, event: Event) -> DeliveryOutcome | None:
        """Обрабатывает одно событие потока; `None` — событие не для выдачи."""
        if event.kind == "deal.paid":
            return self._handle_paid(event)
        if event.kind == "chat.message":
            return await self._handle_message(event)
        return None

    async def attach(self, events, *, deals: SeedDealsPort | None = None,
                     ) -> AsyncIterator[tuple[Event, DeliveryOutcome | None]]:
        """
        Потребляет `events.listen()` и выполняет выдачу; события проходят насквозь.

        На первом `stream.ready` логирует зависшие выдачи и (если передан `deals`) сидирует
        текущие оплаты. Каждая пара `(событие, исход | None)` отдаётся потребителю.
        """
        ready = False
        async for event in events.listen():
            if not ready and event.kind == "stream.ready":
                ready = True
                self.warn_stuck()
                if deals is not None:
                    try:
                        await self.seed(deals)
                    except Exception:
                        logger.exception("Сидирование оплаченных сделок не удалось")
                yield event, None
                continue
            try:
                outcome = await self.handle(event)
            except Exception:
                logger.exception("Ошибка обработки события %s", event.kind)
                outcome = None
            yield event, outcome

    # ------------------------------------------------------------------

    def _handle_paid(self, event: Event) -> DeliveryOutcome | None:
        payload = event.payload
        deal_id = payload.get("id") or event.entity_id
        direction = payload.get("direction")
        item_name = (payload.get("item") or {}).get("name")
        if direction is not None and direction != "OUT":
            # direction=IN — это наша собственная покупка, выдача неуместна.
            return DeliveryOutcome(deal_id, None, item_name, "skipped_not_sale", f"direction={direction}")
        ledger = self._manager.ledger
        if ledger is not None and deal_id:
            if not ledger.try_mark_seen_paid(deal_id, item_name):
                return DeliveryOutcome(deal_id, None, item_name, "already_delivered")
        self._pending[deal_id] = item_name
        return DeliveryOutcome(deal_id, None, item_name, "awaiting_chat")

    async def _handle_message(self, event: Event) -> DeliveryOutcome | None:
        payload = event.payload
        deal_payload = payload.get("deal")
        if not isinstance(deal_payload, dict):
            return None
        deal_id = deal_payload.get("id")
        if not deal_id:
            return None
        ledger = self._manager.ledger
        armed = deal_id in self._pending or (ledger is not None and ledger.get_state(deal_id) == "seen_paid")
        if not armed:
            return None
        direction = deal_payload.get("direction")
        item_name = self._pending.pop(deal_id, None) or (deal_payload.get("item") or {}).get("name")
        chat_id = payload.get("chatId")
        if direction is not None and direction != "OUT":
            return DeliveryOutcome(deal_id, chat_id, item_name, "skipped_not_sale", f"direction={direction}")
        if not item_name or not chat_id:
            return DeliveryOutcome(deal_id, chat_id, item_name, "missing_context")
        return await self._deliver(deal_id, chat_id, item_name)

    async def _deliver(self, deal_id: str | None, chat_id: str, item_name: str) -> DeliveryOutcome:
        item_value = None
        try:
            item_value = self._manager.reserve(item_name)
        except Exception as exc:
            logger.warning("Не удалось забрать товар со склада лота %r", item_name, exc_info=True)
            return DeliveryOutcome(deal_id, chat_id, item_name, "reserve_error", type(exc).__name__)
        if item_value is None:
            return DeliveryOutcome(deal_id, chat_id, item_name, "no_stock")

        ledger = self._manager.ledger
        if ledger is not None and deal_id:
            ledger.mark_reserved(deal_id, item_name)
        try:
            message = m.SendMessage(text=self._manager.format_delivery_text(item_value))
            await self._chats.send(chat_id, message)
        except (UnknownMutationResultError, TimeoutError, ConnectionError) as exc:
            # Отмена также проходит наружу без возврата резерва.
            logger.warning("Сделка %s требует сверки отправки", deal_id)
            return DeliveryOutcome(deal_id, chat_id, item_name, "uncertain", type(exc).__name__)
        except Exception as exc:
            try:
                self._manager.restore(item_name, item_value)
                if ledger is not None and deal_id:
                    ledger.mark_restored(deal_id)
            except Exception as restore_error:
                return DeliveryOutcome(deal_id, chat_id, item_name, "restore_error", type(restore_error).__name__)
            return DeliveryOutcome(deal_id, chat_id, item_name, "restored", type(exc).__name__)
        if ledger is not None and deal_id:
            try:
                ledger.mark_sent(deal_id)
            except Exception as exc:
                logger.error("Отправка подтверждена, проверьте журнал сделки %s", deal_id)
                return DeliveryOutcome(deal_id, chat_id, item_name, "ledger_error", type(exc).__name__)
        return DeliveryOutcome(deal_id, chat_id, item_name, "sent")
