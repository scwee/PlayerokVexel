"""Короткие команды поверх типизированных сервисов Playerok."""
from __future__ import annotations

import asyncio
import csv
import json
import mimetypes
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TypeVar

from .. import models as m
from ..adapters.services import failure, identifier
from ..client import AsyncPlayerokClient
from ..core.errors import AuthenticationError, NotFoundError, PlayerokError, ProtocolError

Money = Decimal | str | int
Image = str | Path | m.FileUpload
ItemRef = str | m.Item
DealRef = str | m.Deal
ChatRef = str | m.Chat
T = TypeVar("T")


def key(value: str | T, expected: type[T]) -> str:
    if isinstance(value, expected):
        return identifier(value.id)
    if not isinstance(value, str):
        raise TypeError(f"Ожидается {expected.__name__} или строковый ID")
    return identifier(value)


def found(value: T | None, required: bool = True) -> T | None:
    if required and value is None:
        raise NotFoundError("Объект не найден")
    return value


def money(value: Money) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, str, int)):
        raise TypeError("Цена должна быть Decimal, int или строкой")
    try:
        price = Decimal(value)
    except InvalidOperation:
        raise ValueError("Некорректная цена") from None
    if not price.is_finite() or price < 0:
        raise ValueError("Ожидается конечная неотрицательная цена")
    return price


def upload(value: Image) -> m.FileUpload:
    if isinstance(value, m.FileUpload):
        return value
    path = Path(value)
    mime = mimetypes.guess_type(path.name)[0]
    if not mime or not mime.startswith("image/"):
        raise ValueError("Ожидается файл изображения")
    return m.FileUpload(filename=path.name, content=path.read_bytes(), content_type=mime)


def size(limit: int) -> int:
    if type(limit) is not int or limit < 0:
        raise ValueError("limit должен быть неотрицательным целым числом")
    return min(limit or 1, 100)


async def collect(source: AsyncIterator[T]) -> list[T]:
    return [row async for row in source]


class PriceChange(m.Model):
    id: str
    old_price: Decimal
    new_price: Decimal


class PricePreview(m.Model):
    changes: list[PriceChange]


class ChatMessage(m.Message):
    chat_id: str
    is_mine: bool = False

    @property
    def author(self) -> m.User | None:
        return self.user

    @property
    def attachment(self) -> m.Attachment | None:
        return self.file


class DealContext(m.Model):
    deal: m.Deal
    chat: m.Chat | None
    item: m.Item | None
    buyer: m.User | None
    seller: m.User | None


class Commands:
    sdk: AsyncPlayerokClient

    async def me(self) -> m.Profile:
        """Получить актуальный профиль."""
        await self.sdk._load_credentials()
        return await self.sdk.profile.get()

    async def my_id(self) -> str:
        """Получить ID текущего аккаунта."""
        return await self.sdk.account_id()

    async def balance(self) -> Decimal | None:
        """Получить общий баланс в рублях."""
        account = await self.sdk.profile.balance()
        return account.value if account else None

    async def available_balance(self) -> Decimal | None:
        """Получить доступную сумму."""
        account = await self.sdk.profile.balance()
        return account.available if account else None

    async def frozen_balance(self) -> Decimal | None:
        """Получить замороженную сумму."""
        account = await self.sdk.profile.balance()
        return account.frozen if account else None

    async def user(self, username: str, *, required: bool = True) -> m.User | None:
        """Найти профиль по имени."""
        return found(await self.sdk.users.get(username=username), required)

    async def user_by_id(self, user_id: str, *, required: bool = True) -> m.User | None:
        """Найти профиль по ID."""
        return found(await self.sdk.users.get(user_id), required)

    async def check_session(self) -> m.Profile:
        """Проверить сессию запросом профиля."""
        return await self.sdk.session.check() if self.sdk.session else await self.me()

    async def is_authorized(self) -> bool:
        """Проверить авторизацию с сохранением сетевых ошибок."""
        try:
            await self.check_session()
            return True
        except AuthenticationError:
            return False

    async def reload_cookies(self) -> m.Profile:
        """Перечитать файл и проверить аккаунт."""
        if not self.sdk.session:
            raise ValueError("Укажите cookies_file")
        return await self.sdk.session.check()

    async def save_cookies(self) -> bool:
        """Сохранить текущее состояние, если файл не изменился извне."""
        if not self.sdk.session:
            raise ValueError("Укажите cookies_file")
        return await self.sdk.session.save()

    async def item(self, item_id: ItemRef, *, required: bool = True) -> m.Item | None:
        """Получить лот по ID."""
        return found(await self.sdk.items.get(key(item_id, m.Item)), required)

    async def item_by_slug(self, slug: str, *, required: bool = True) -> m.Item | None:
        """Найти лот по части ссылки."""
        return found(await self.sdk.items.get(slug=slug), required)

    async def iter_my_items(self, *, status: str | None = None, limit: int | None = None) -> AsyncIterator[m.Item]:
        """Перебирать собственные лоты постранично."""
        page_size = 50 if limit is None else size(limit)
        if limit == 0:
            return
        filters = m.ItemFilter(user_id=await self.my_id())
        if status:
            filters = m.ItemFilter(user_id=filters.user_id, status=[status])
        async for row in self.sdk.items.iter(filter=filters, page_size=page_size, limit=limit):
            yield row

    async def my_items(self, *, limit: int = 20, status: str | None = None) -> list[m.Item]:
        """Собственные лоты, до limit элементов со всех нужных страниц."""
        size(limit)
        return await collect(self.iter_my_items(status=status, limit=limit))

    async def active_items(self, *, limit: int = 20) -> list[m.Item]:
        """Выбрать одобренные лоты."""
        return await self.my_items(limit=limit, status="APPROVED")

    async def sold_items(self, *, limit: int = 20) -> list[m.Item]:
        """Выбрать проданные лоты."""
        return await self.my_items(limit=limit, status="SOLD")

    async def draft_items(self, *, limit: int = 20) -> list[m.Item]:
        """Посмотреть черновики."""
        return await self.my_items(limit=limit, status="DRAFT")

    async def search_items(self, *, game_id: str | None = None, category_id: str | None = None,
                           limit: int = 20) -> list[m.Item]:
        """Найти лоты в игре или категории."""
        filters = m.ItemFilter(**{k: v for k, v in {"game_id": game_id, "category_id": category_id}.items()
                                  if v is not None})
        return await collect(self.sdk.items.iter(filter=filters, limit=limit, page_size=size(limit)))

    async def create_item(self, *, name: str, price: Money, category_id: str, images: Sequence[Image],
                          description: str = "", obtaining_type_id: str | None = None,
                          data_fields: Sequence[m.FieldValue] = (), attributes: Sequence[m.FieldValue] = ()) -> m.Item:
        """Создать черновик с изображениями. Публикация выполняется отдельно."""
        if not images or isinstance(images, str):
            raise ValueError("Передайте список изображений")
        draft = m.CreateItem(name=name, price=money(price), game_category_id=category_id,
                             description=description, obtaining_type_id=obtaining_type_id,
                             data_fields=list(data_fields), attributes=list(attributes))
        missing = await self.validate_item(draft)
        if missing:
            raise ValueError("Заполните обязательные поля категории: " + ", ".join(missing))
        files = [await asyncio.to_thread(upload, image) for image in images]
        return await self.sdk.items.create(draft, attachments=files)

    async def copy_item(self, item: ItemRef) -> m.CreateItem:
        """Подготовить локальный черновик без копирования секретов, файлов или публикации."""
        current = await self.item(item)
        assert current
        extra = current.model_extra or {}
        category = extra.get("category") or {}
        method = extra.get("obtainingType") or {}
        if not current.name or current.price is None or not category.get("id"):
            raise ProtocolError("Недостаточно данных для копирования лота")
        return m.CreateItem(name=current.name, description=current.description or "", price=current.price,
                            game_category_id=category["id"], obtaining_type_id=method.get("id"))

    async def validate_item(self, item: m.CreateItem | ItemRef) -> list[str]:
        """Названия недостающих обязательных полей. Изображения проверяет create_item."""
        draft = item if isinstance(item, m.CreateItem) else await self.copy_item(item)
        fields = await self.category_fields(draft.game_category_id, obtaining_type_id=draft.obtaining_type_id)
        filled = {f.id for f in draft.data_fields if f.value.strip()}
        return [f.label or f.name or f.id for f in fields if f.required and f.id not in filled]

    async def edit_item(self, item: ItemRef, *, name: str | None = None, price: Money | None = None,
                        description: str | None = None) -> m.Item:
        """Обновить только указанные поля."""
        fields = {"name": name, "price": money(price) if price is not None else None, "description": description}
        changes = {k: v for k, v in fields.items() if v is not None}
        if not changes:
            raise ValueError("Не указаны изменения")
        return await self.sdk.items.update(key(item, m.Item), m.UpdateItem(**changes))

    async def set_price(self, item: ItemRef, price: Money) -> m.Item:
        """Изменить цену лота в рублях."""
        return await self.edit_item(item, price=price)

    async def set_name(self, item: ItemRef, name: str) -> m.Item:
        """Изменить название."""
        return await self.edit_item(item, name=name)

    async def set_description(self, item: ItemRef, description: str) -> m.Item:
        """Изменить описание."""
        return await self.edit_item(item, description=description)

    async def publish_item(self, item: ItemRef) -> m.Item:
        """Опубликовать лот."""
        return await self.sdk.items.publish(key(item, m.Item))

    async def delete_item(self, item: ItemRef) -> m.MutationReceipt:
        """Удалить лот."""
        return await self.sdk.items.remove(key(item, m.Item))

    async def item_priorities(self, item: ItemRef) -> list[m.Priority]:
        """Получить доступные варианты продвижения."""
        current = await self.item(item)
        if not current or current.price is None:
            raise ProtocolError("Цена лота неизвестна")
        return await self.sdk.items.priorities(current.id, current.price)

    async def raise_cost(self, item: ItemRef, *, priority_id: str | None = None) -> Decimal:
        """Узнать стоимость статуса или минимальную известную цену."""
        options = await self.item_priorities(item)
        costs = [p.price for p in options if (priority_id is None or p.id == priority_id)
                 and p.price is not None and p.price.is_finite() and p.price >= 0]
        if not costs:
            raise NotFoundError("Стоимость продвижения недоступна")
        return min(costs)

    async def raise_item(self, item: ItemRef, *, priority_id: str, max_cost: Money) -> m.Item:
        """Проверить цену непосредственно перед запросом. Сервер не принимает лимит списания."""
        limit = money(max_cost)
        if await self.raise_cost(item, priority_id=identifier(priority_id)) > limit:
            raise ValueError("Превышен лимит расходов")
        return await self.sdk.items.raise_priority(key(item, m.Item), m.PublishItem(priority_status_id=priority_id))

    async def set_prices(self, prices: Mapping[str, Money]) -> m.BatchResult[m.Item]:
        """Назначить отдельную цену каждому лоту."""
        validated = [(identifier(k), money(v)) for k, v in prices.items()]
        results = []
        for item_id, price in validated:
            try:
                results.append(m.Outcome(key=item_id, value=await self.set_price(item_id, price)))
            except PlayerokError as exc:
                results.append(m.Outcome(key=item_id, error=failure(exc)))
        return m.BatchResult[m.Item](results=results)

    async def publish_items(self, ids: Sequence[str]) -> m.BatchResult[m.Item]:
        """Опубликовать несколько лотов."""
        return await self.sdk.items.publish_many(ids)

    async def delete_items(self, ids: Sequence[str]) -> m.BatchResult[m.MutationReceipt]:
        """Удалить несколько лотов."""
        return await self.sdk.items.remove_many(ids)

    async def edit_items(self, ids: Sequence[str], *, description: str) -> m.BatchResult[m.Item]:
        """Изменить описание нескольких лотов."""
        return await self.sdk.items.update_many(ids, m.UpdateItem(description=description))

    async def change_prices(self, ids: Sequence[str], *, percent: Money,
                            dry_run: bool = True) -> PricePreview | m.BatchResult[m.Item]:
        """Рассчитать изменение в процентах, при dry_run=False применить."""
        if isinstance(ids, (str, bytes)) or len(set(ids)) != len(ids):
            raise ValueError("Нужен список уникальных ID")
        if isinstance(percent, bool) or not isinstance(percent, (int, str, Decimal)):
            raise TypeError("Используйте Decimal, int или строку")
        try:
            factor = money(1 + Decimal(percent) / 100)
        except InvalidOperation:
            raise ValueError("Некорректный процент") from None
        changes = []
        for target in ids:
            row = await self.item(target)
            if not row or row.price is None:
                raise ProtocolError("Цена лота неизвестна")
            changes.append(PriceChange(id=row.id, old_price=row.price, new_price=(row.price * factor).quantize(
                Decimal("0.01"))))
        if dry_run:
            return PricePreview(changes=changes)
        return await self.set_prices({c.id: c.new_price for c in changes})

    async def chat(self, chat: ChatRef, *, required: bool = True) -> m.Chat | None:
        """Получить чат."""
        return found(await self.sdk.chats.get(key(chat, m.Chat)), required)

    async def chats_list(self, *, limit: int = 20) -> list[m.Chat]:
        """Посмотреть свои чаты."""
        return await collect(self.sdk.chats.iter(limit=limit, page_size=size(limit)))

    async def unread_chats(self, *, limit: int = 20) -> list[m.Chat]:
        """Выбрать чаты с непрочитанными сообщениями."""
        size(limit)
        chats = []
        if limit:
            async for row in self.sdk.chats.iter():
                if row.unread_messages_counter:
                    chats.append(row)
                    if len(chats) == limit:
                        break
        return chats

    async def unread_count(self) -> int:
        """Сложить счётчики непрочитанных сообщений."""
        return sum([c.unread_messages_counter or 0 async for c in self.sdk.chats.iter()])

    async def messages(self, chat: ChatRef, *, limit: int = 20) -> list[ChatMessage]:
        """Загрузить последние сообщения диалога."""
        chat_id = key(chat, m.Chat)
        size(limit)
        if not limit:
            return []
        me = await self.my_id()
        rows = self.sdk.chats.messages.iter(filter=m.MessageFilter(chat_id=chat_id), limit=limit, page_size=size(limit))
        return [ChatMessage.model_validate({**row.model_dump(), "chat_id": chat_id,
                                            "is_mine": bool(row.user and row.user.id == me)}) async for row in rows]

    async def last_message(self, chat: ChatRef) -> ChatMessage | None:
        """Получить последнее сообщение или None."""
        messages = await self.messages(chat, limit=1)
        return messages[0] if messages else None

    async def search_messages(self, chat: ChatRef, *, text: str, limit: int = 100) -> list[ChatMessage]:
        """Поиск по последним limit сообщениям."""
        return [msg for msg in await self.messages(chat, limit=limit) if text.casefold() in (msg.text or "").casefold()]

    async def send(self, chat: ChatRef, text: str | None = None, *, image: Image | None = None) -> m.Message:
        """Отправить текст или изображение."""
        chat_id = key(chat, m.Chat)
        attachment = await asyncio.to_thread(upload, image) if image is not None else None
        return await self.sdk.chats.send(chat_id, m.SendMessage(text=text) if text else m.SendMessage(),
                                         attachment=attachment)

    async def send_image(self, chat: ChatRef, image: Image) -> m.Message:
        """Отправить изображение."""
        return await self.send(chat, image=image)

    async def reply(self, message: ChatMessage, text: str) -> m.Message:
        """Отправить сообщение в тот же чат."""
        return await self.send(message.chat_id, text)

    async def edit_message(self, message: str | m.Message, text: str) -> m.Message:
        """Обновить текст сообщения."""
        return await self.sdk.chats.messages.update(key(message, m.Message), text)

    async def delete_message(self, message: str | m.Message) -> m.MutationReceipt:
        """Удалить сообщение."""
        return await self.sdk.chats.messages.remove(key(message, m.Message))

    async def mark_read(self, chat: ChatRef) -> m.MutationReceipt:
        """Пометить чат прочитанным."""
        return await self.sdk.chats.mark_read(key(chat, m.Chat))

    async def deal(self, deal: DealRef, *, required: bool = True) -> m.Deal | None:
        """Получить сделку."""
        return found(await self.sdk.deals.get(key(deal, m.Deal)), required)

    async def iter_sales(self, *, limit: int | None = None) -> AsyncIterator[m.Deal]:
        """Перебирать продажи по страницам."""
        filters = m.DealFilter(direction="OUT")
        async for row in self.sdk.deals.iter(filter=filters, limit=limit, page_size=50 if limit is None else size(limit)):
            yield row

    async def sales(self, *, limit: int = 20) -> list[m.Deal]:
        """Выбрать продажи."""
        size(limit)
        return await collect(self.iter_sales(limit=limit))

    async def purchases(self, *, limit: int = 20) -> list[m.Deal]:
        """Выбрать покупки."""
        return await collect(self.sdk.deals.iter(filter=m.DealFilter(direction="IN"), limit=limit,
                                                 page_size=size(limit)))

    async def paid_deals(self, *, limit: int = 20) -> list[m.Deal]:
        """Выбрать сделки со статусом PAID."""
        return await collect(self.sdk.deals.iter(filter=m.DealFilter(status="PAID"), limit=limit,
                                                 page_size=size(limit)))

    async def problem_deals(self, *, limit: int = 20) -> list[m.Deal]:
        """Найти сделки с открытой проблемой."""
        size(limit)
        rows = []
        if limit:
            async for row in self.sdk.deals.iter():
                if row.has_problem:
                    rows.append(row)
                    if len(rows) == limit:
                        break
        return rows

    async def deal_chat(self, deal: DealRef) -> m.Chat:
        """Получить чат сделки."""
        row = deal if isinstance(deal, m.Deal) and deal.chat else await self.deal(deal)
        if not row or not row.chat:
            raise NotFoundError("У сделки нет доступного чата")
        return row.chat

    async def deal_item(self, deal: DealRef) -> m.Item:
        """Получить лот сделки."""
        row = deal if isinstance(deal, m.Deal) and deal.item else await self.deal(deal)
        if not row or not row.item:
            raise NotFoundError("У сделки нет доступного лота")
        return row.item

    async def deal_context(self, deal: DealRef) -> DealContext:
        """Собрать доступные данные сделки и участников."""
        row = await self.deal(deal)
        assert row
        return DealContext(deal=row, chat=row.chat, item=row.item, buyer=row.buyer,
                           seller=row.seller)

    async def send_to_deal(self, deal: DealRef, text: str) -> m.Message:
        """Написать в чат сделки."""
        return await self.send(await self.deal_chat(deal), text)

    async def mark_sent(self, deal: DealRef) -> m.Deal:
        """Подтвердить передачу товара."""
        return await self.sdk.deals.update_status(key(deal, m.Deal), m.DealStatus.SENT)

    async def report_problem(self, deal: DealRef, description: str, *, problem_type_id: str) -> m.Deal:
        """Сообщить о проблеме указанного типа."""
        problem = m.ReportProblem(description=description, problem_type_id=problem_type_id)
        return await self.sdk.deals.report_problem(key(deal, m.Deal), problem)

    async def resolve_problem(self, deal: DealRef) -> m.Deal:
        """Закрыть проблему."""
        return await self.sdk.deals.resolve_problem(key(deal, m.Deal))

    async def wait_deal(self, deal: DealRef, *, status: str, timeout: float = 300) -> m.Deal:
        """Дождаться статуса или получить TimeoutError."""
        async def watch() -> m.Deal:
            while True:
                row = await self.deal(deal)
                if row and row.status == status:
                    return row
                await asyncio.sleep(5)
        return await asyncio.wait_for(watch(), timeout)

    async def wait_message(self, chat: ChatRef, *, timeout: float = 60) -> ChatMessage:
        """Ждать следующее входящее сообщение, независимо от обработчиков бота."""
        async def watch() -> ChatMessage:
            last = await self.last_message(chat)
            while True:
                await asyncio.sleep(3)
                page = await self.messages(chat)
                new = []
                for msg in page:
                    if last and msg.id == last.id:
                        break
                    if msg.author and not msg.is_mine and not getattr(msg, "event", None):
                        new.append(msg)
                if new:
                    return new[-1]
                if page:
                    last = page[0]
        return await asyncio.wait_for(watch(), timeout)

    async def reviews(self, *, rating: int | None = None, limit: int = 20) -> list[m.Review]:
        """Выбрать отзывы по оценке из последней выборки."""
        rows = await self.my_reviews(limit=limit)
        return [r for r in rows if rating is None or r.rating == rating]

    async def my_reviews(self, *, limit: int = 20) -> list[m.Review]:
        """Посмотреть отзывы о текущем пользователе."""
        return await collect(self.sdk.reviews.iter(limit=limit, page_size=size(limit)))

    async def user_reviews(self, user_id: str, *, limit: int = 20) -> list[m.Review]:
        """Посмотреть отзывы о пользователе."""
        return await collect(self.sdk.reviews.iter(filter=m.UserFilter(user_id=identifier(user_id)),
                                                   limit=limit, page_size=size(limit)))

    async def create_review(self, deal: DealRef, rating: int, text: str = "") -> m.Review:
        """Оставить отзыв о сделке."""
        review = m.CreateReview(deal_id=key(deal, m.Deal), rating=rating, text=text)
        return await self.sdk.reviews.create(review)

    async def edit_review(self, review: str | m.Review, rating: int, text: str) -> m.Review:
        """Обновить текст и оценку."""
        return await self.sdk.reviews.update(key(review, m.Review), m.UpdateReview(rating=rating, text=text))

    async def delete_review(self, review: str | m.Review) -> m.MutationReceipt:
        """Удалить отзыв."""
        return await self.sdk.reviews.remove(key(review, m.Review))

    async def review_stats(self) -> dict[int, int]:
        """Подсчитать число отзывов по каждой оценке."""
        counts = dict.fromkeys(range(1, 6), 0)
        async for row in self.sdk.reviews.iter():
            if row.rating in counts:
                counts[row.rating] += 1
        return counts

    async def average_rating(self) -> Decimal | None:
        """Рассчитать среднюю оценку."""
        counts = await self.review_stats()
        total = sum(counts.values())
        return Decimal(sum(k * n for k, n in counts.items())) / total if total else None

    async def games(self, *, limit: int = 20) -> list[m.Game]:
        """Вывести игры."""
        return await collect(self.sdk.catalog.games.iter(limit=limit, page_size=size(limit)))

    async def game(self, game_id: str, *, required: bool = True) -> m.Game | None:
        """Посмотреть игру."""
        return found(await self.sdk.catalog.game(game_id), required)

    async def find_games(self, name: str, *, limit: int = 20) -> list[m.Game]:
        """Искать игры по названию."""
        return await collect(self.sdk.catalog.games.iter(filter=m.GameFilter(name=name), limit=limit,
                                                         page_size=size(limit)))

    async def category(self, category_id: str, *, required: bool = True) -> m.Category | None:
        """Посмотреть категорию."""
        return found(await self.sdk.catalog.category(category_id), required)

    async def categories(self, game_id: str) -> list[m.Category]:
        """Получить категории игры."""
        game = await self.game(game_id)
        assert game
        return game.categories

    async def obtaining_types(self, category_id: str) -> list[m.ObtainingType]:
        """Посмотреть способы передачи товара."""
        return await collect(self.sdk.catalog.obtaining_types.iter(filter=m.CategoryFilter(game_category_id=category_id)))

    async def category_fields(self, category_id: str, *, obtaining_type_id: str | None = None) -> list[m.DataField]:
        """Получить поля категории и способа передачи."""
        selected = m.CategoryFilter(game_category_id=category_id)
        if obtaining_type_id:
            selected = m.CategoryFilter(game_category_id=category_id, obtaining_type_id=obtaining_type_id)
        return await collect(self.sdk.catalog.data_fields.iter(filter=selected))

    async def item_requirements(self, category_id: str) -> dict[str, list[m.DataField]]:
        """Сгруппировать поля по способу получения."""
        methods = await self.obtaining_types(category_id)
        if not methods:
            return {"default": await self.category_fields(category_id)}
        return {t.id: await self.category_fields(category_id, obtaining_type_id=t.id) for t in methods}

    async def transactions(self, *, limit: int = 20) -> list[m.Transaction]:
        """Посмотреть транзакции аккаунта."""
        return await collect(self.sdk.finance.transactions.iter(limit=limit, page_size=size(limit)))

    async def transaction(self, transaction_id: str, *, required: bool = True) -> m.Transaction | None:
        """Найти транзакцию."""
        return found(await self.sdk.finance.transaction(transaction_id), required)

    async def payouts(self, *, limit: int = 20) -> list[m.Payout]:
        """Получить выплаты при наличии доступа."""
        return await collect(self.sdk.finance.payouts.iter(limit=limit, page_size=size(limit)))

    async def cards(self, *, limit: int = 20) -> list[m.Card]:
        """Получить привязанные карты."""
        return await collect(self.sdk.finance.cards.iter(limit=limit, page_size=size(limit)))

    async def finance_stats(self, *, days: int = 30) -> dict[str, Decimal]:
        """Суммы по направлениям завершённых операций за период в UTC."""
        cutoff = since(days)
        totals = {"IN": Decimal(0), "OUT": Decimal(0)}
        async for row in self.sdk.finance.transactions.iter():
            if (row.created_at and cutoff <= row.created_at <= datetime.now(timezone.utc) and row.value is not None
                    and row.direction in totals and row.status in {"SUCCESS", "COMPLETED", "SUCCEEDED", "CONFIRMED"}):
                totals[row.direction] += abs(row.value)
        return totals

    async def income(self, *, days: int = 30) -> Decimal:
        """Суммировать входящие операции."""
        return (await self.finance_stats(days=days))["IN"]

    async def expenses(self, *, days: int = 30) -> Decimal:
        """Суммировать исходящие операции."""
        return (await self.finance_stats(days=days))["OUT"]

    async def sales_stats(self, *, days: int = 30) -> dict[str, int]:
        """Подсчитать продажи по статусу."""
        cutoff = since(days)
        counts: dict[str, int] = {}
        async for deal in self.iter_sales():
            if deal.created_at and cutoff <= deal.created_at <= datetime.now(timezone.utc):
                status = deal.status.value if isinstance(deal.status, m.DealStatus) else "UNKNOWN"
                counts[status] = counts.get(status, 0) + 1
        return counts

    async def my_stats(self, *, days: int = 30) -> dict[str, object]:
        """Объединить продажи за период, все отзывы и баланс."""
        return {"sales": await self.sales_stats(days=days), "reviews": await self.review_stats(),
                "balance": await self.balance()}

    async def export_sales(self, path: str | Path) -> int:
        """Сохранить продажи и вернуть число строк."""
        rows = [row.model_dump(mode="json", include={"id", "status", "direction", "created_at"})
                async for row in self.iter_sales()]
        return await asyncio.to_thread(export_rows, path, rows)

    async def export_transactions(self, path: str | Path) -> int:
        """Сохранить транзакции и вернуть число строк."""
        rows = [row.model_dump(mode="json", include={"id", "status", "direction", "value", "operation", "created_at"})
                async for row in self.sdk.finance.transactions.iter()]
        return await asyncio.to_thread(export_rows, path, rows)


def since(days: int) -> datetime:
    if type(days) is not int or days < 1:
        raise ValueError("days должен быть положительным целым числом")
    return datetime.now(timezone.utc) - timedelta(days=days)


def export_rows(path: str | Path, rows: list[dict]) -> int:
    target = Path(path)
    if target.suffix not in {".json", ".csv"}:
        raise ValueError("Ожидается .csv или .json")
    with target.open("x", encoding="utf-8", newline="") as out:
        if target.suffix == ".json":
            json.dump(rows, out, ensure_ascii=False)
        elif rows:
            writer = csv.DictWriter(out, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    return len(rows)
