"""Playerok adapters for the domain ports: typed services over the GraphQL registry."""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from decimal import Decimal
from typing import Generic, TypeVar, cast

from pydantic import JsonValue, ValidationError

from .. import models as m
from ..core.errors import (
    AuthenticationError,
    PlayerokError,
    ProtocolError,
    UnknownMutationResultError,
)
from ..core.executor import Executor
from ..graphql.registry import OPERATIONS

T = TypeVar("T", bound=m.Model)
F = TypeVar("F", bound=m.Input)
Identity = Callable[[], Awaitable[str]]


def identifier(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Identifier must be a nonempty string")
    return value


def selector(id: str | None, slug: str | None, *, name: str = "slug") -> dict[str, object]:
    if (id is None) == (slug is None):
        raise ValueError(f"Provide exactly one of id or {name}")
    return {"id": identifier(id)} if id is not None else {name: identifier(slug)}  # type: ignore[arg-type]


def failure(exc: PlayerokError) -> m.Failure:
    return m.Failure(kind=type(exc).__name__, operation=exc.operation, code=exc.code,
                     uncertain=isinstance(exc, UnknownMutationResultError))


class Service:
    def __init__(self, executor: Executor, identity: Identity):
        self._executor = executor
        self._identity = identity

    async def _value(self, operation: str, variables: dict[str, object], *, root: str | None = None,
                     uploads: dict[str, m.FileUpload] | None = None) -> object:
        data = await self._executor.execute(operation, variables, uploads=uploads)
        key = root or operation
        if key not in data:
            error = UnknownMutationResultError if OPERATIONS[operation].kind == "mutation" else ProtocolError
            raise error("Response field is missing", operation=operation)
        return data[key]

    async def _model(self, operation: str, variables: dict[str, object], model: type[T], *,
                     root: str | None = None, uploads: dict[str, m.FileUpload] | None = None) -> T | None:
        raw = await self._value(operation, variables, root=root, uploads=uploads)
        mutation = OPERATIONS[operation].kind == "mutation"
        if raw is None and not mutation:
            return None
        try:
            return model.model_validate(raw)
        except ValidationError:
            error = UnknownMutationResultError if mutation else ProtocolError
            raise error("Response does not satisfy the result contract", operation=operation) from None

    async def _mutation(self, operation: str, variables: dict[str, object], model: type[T], *,
                        uploads: dict[str, m.FileUpload] | None = None) -> T:
        value = await self._model(operation, variables, model, uploads=uploads)
        assert value is not None  # _model rejects null mutation acknowledgements
        return value


def _parse_page(raw: object, model: type[T], operation: str) -> m.Page[T]:
    """Decode a GraphQL connection, preserving the concrete Pydantic page type."""
    if not isinstance(raw, dict):
        raise ProtocolError("Expected a connection object", operation=operation)
    try:
        edges = raw["edges"]
        if not isinstance(edges, list):
            raise TypeError("Invalid edges")
        nodes = [edge["node"] for edge in edges if edge is not None and edge.get("node") is not None]
        info = raw["pageInfo"]
        items = [model.model_validate(node) for node in nodes]
        # Page[model] is specialized at runtime, even for an empty connection.
        page_type = cast(type[m.Page[T]], m.Page.__class_getitem__(model))
        return page_type(items=items, end_cursor=info.get("endCursor"),
                         has_next_page=info["hasNextPage"], total_count=raw.get("totalCount"))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ProtocolError("Invalid paginated response", operation=operation) from None


class Collection(Service, Generic[T, F]):
    def __init__(self, executor: Executor, identity: Identity, operation: str,
                 model: type[T], filter_type: type[F], *, root: str | None = None,
                 own: bool = False):
        super().__init__(executor, identity)
        self._operation, self._model_type = operation, model
        self._filter_type, self._root, self._own = filter_type, root, own

    async def _filter_values(self, filter: F | None) -> dict[str, JsonValue]:
        if filter is not None and not isinstance(filter, self._filter_type):
            raise TypeError(f"Expected {self._filter_type.__name__}")
        selected = filter.wire() if filter is not None else {}
        if self._filter_type is m.TemplateFilter and "type" not in selected:
            selected["type"] = m.TemplateFilter().type
        if self._own and "userId" not in selected:
            selected["userId"] = await self._identity()
        return selected

    async def list(self, *, filter: F | None = None, page: m.Pagination | None = None) -> m.Page[T]:
        selected = await self._filter_values(filter)
        pagination = page or m.Pagination()
        variables: dict[str, object] = {
            "pagination": pagination.model_dump(by_alias=True, exclude_none=True),
            "filter": selected,
        }
        raw = await self._value(self._operation, variables, root=self._root)
        return _parse_page(raw, self._model_type, self._operation)

    async def iter(self, *, filter: F | None = None, page_size: int = 50,
                   limit: int | None = None) -> AsyncIterator[T]:
        m.Pagination(first=page_size)
        if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit < 0):
            raise ValueError("limit must be a nonnegative integer")
        cursor = None
        cursors: set[str] = set()
        emitted = 0
        while limit is None or emitted < limit:
            result = await self.list(filter=filter, page=m.Pagination(first=page_size, after=cursor))
            for item in result.items:
                yield item
                emitted += 1
                if limit is not None and emitted >= limit:
                    return
            if not result.has_next_page:
                return
            cursor = result.end_cursor
            if not cursor or cursor in cursors:
                raise ProtocolError("Pagination cursor did not advance", operation=self._operation)
            cursors.add(cursor)


class ProfileService(Service):
    async def get(self) -> m.Profile:
        value = await self._model("viewer", {}, m.Profile)
        if value is None:
            raise AuthenticationError("Viewer is not authenticated", operation="viewer")
        return value

    async def balance(self) -> m.Balance | None:
        """None means the account has no balance object yet (verified live)."""
        viewer = await self._value("viewerBalance", {}, root="viewer")
        raw = viewer.get("balance") if isinstance(viewer, dict) else None
        if raw is None:
            return None
        try:
            return m.Balance.model_validate(raw)
        except (ValidationError, KeyError, TypeError):
            raise ProtocolError("Balance is unavailable", operation="viewerBalance") from None

    async def notifications_enabled(self) -> bool:
        viewer = await self._value("viewerHasEnabledNotifications", {}, root="viewer")
        value = viewer.get("hasEnabledNotifications") if isinstance(viewer, dict) else None
        if not isinstance(value, bool):
            raise ProtocolError("Notification preference is unavailable", operation="viewerHasEnabledNotifications")
        return value


class UsersService(Service):
    async def get(self, id: str | None = None, *, username: str | None = None) -> m.User | None:
        return await self._model("user", selector(id, username, name="username"), m.User)


class MessagesService(Collection[m.Message, m.MessageFilter]):
    def __init__(self, executor: Executor, identity: Identity):
        super().__init__(executor, identity, "chatMessages", m.Message, m.MessageFilter)

    async def update(self, id: str, text: str) -> m.Message:
        message = m.SendMessage(text=text)
        return await self._mutation("updateChatMessage", {"input": {"id": identifier(id), **message.wire()}}, m.Message)

    async def remove(self, id: str) -> m.MutationReceipt:
        return await self._mutation("removeChatMessage", {"id": identifier(id)}, m.MutationReceipt)


class ChatsService(Collection[m.Chat, m.ChatFilter]):
    def __init__(self, executor: Executor, identity: Identity):
        super().__init__(executor, identity, "userChats", m.Chat, m.ChatFilter, own=True, root="chats")
        self.messages = MessagesService(executor, identity)
        self.auto_responses = Collection(executor, identity, "chatAutoResponses", m.AutoResponse, m.UserFilter)

    async def get(self, id: str) -> m.Chat | None:
        return await self._model("chat", {"id": identifier(id)}, m.Chat)

    async def search(self, *, filter: m.ChatFilter | None = None, page: m.Pagination | None = None) -> m.Page[m.Chat]:
        return await Collection(self._executor, self._identity, "chats", m.Chat, m.ChatFilter).list(filter=filter, page=page)

    async def count(self, filter: m.ChatFilter | None = None) -> int:
        raw = await self._value("countChats", {"filter": filter.wire() if filter else {}})
        if type(raw) is not int:
            raise ProtocolError("Invalid chat count", operation="countChats")
        return raw

    async def update(self, id: str, changes: m.UpdateChat) -> m.MutationReceipt:
        return await self._mutation("updateChat", {"input": {"id": identifier(id), **changes.wire()}}, m.MutationReceipt)

    async def mark_read(self, id: str) -> m.MutationReceipt:
        return await self._mutation("markChatAsRead", {"input": {"chatId": identifier(id)}}, m.MutationReceipt)

    async def mark_read_if_needed(self, id: str) -> bool:
        chat = await self.get(id)
        if chat and chat.unread_messages_counter:
            await self.mark_read(id)
            return True
        return False

    async def send(self, chat_id: str, message: m.SendMessage, *, attachment: m.FileUpload | None = None) -> m.Message:
        if message.text is None and attachment is None:
            raise ValueError("Provide text or an attachment")
        variables = {"input": {"chatId": identifier(chat_id), **message.wire()}, "file": None}
        return await self._mutation("createChatMessage", variables, m.Message,
                                    uploads={"variables.file": attachment} if attachment else None)

    async def upload(self, chat_id: str, attachment: m.FileUpload) -> m.UploadReceipt:
        return await self._mutation("uploadChatImageIntoTemporaryStore", {
            "file": None, "input": {"chatId": identifier(chat_id), "clientAttachmentId": str(uuid.uuid4())}},
            m.UploadReceipt, uploads={"variables.file": attachment})

    async def send_bulk(self, message: m.BulkMessage) -> m.MutationReceipt:
        return await self._mutation("createChatBulkMessage", {"input": message.wire(), "file": None}, m.MutationReceipt)


class ItemsService(Collection[m.Item, m.ItemFilter]):
    def __init__(self, executor: Executor, identity: Identity):
        super().__init__(executor, identity, "items", m.Item, m.ItemFilter)

    async def mine(self, *, filter: m.ItemFilter | None = None, page: m.Pagination | None = None) -> m.Page[m.Item]:
        values = filter.model_dump(exclude_unset=True) if filter else {}
        values["user_id"] = await self._identity()
        return await self.list(filter=m.ItemFilter(**values), page=page)

    async def get(self, id: str | None = None, *, slug: str | None = None) -> m.Item | None:
        return await self._model("item", selector(id, slug), m.Item)

    async def create(self, item: m.CreateItem, *, attachments: Sequence[m.FileUpload] = ()) -> m.Item:
        return await self._mutation("createItem", {"input": item.model_dump(by_alias=True, exclude_none=True),
            "attachments": [None] * len(attachments)}, m.Item,
            uploads={f"variables.attachments.{i}": f for i, f in enumerate(attachments)})

    async def update(self, id: str, changes: m.UpdateItem, *, attachments: Sequence[m.FileUpload] = ()) -> m.Item:
        return await self._mutation("updateItem", {"input": {"id": identifier(id), **changes.wire()},
            "addedAttachments": [None] * len(attachments)}, m.Item,
            uploads={f"variables.addedAttachments.{i}": f for i, f in enumerate(attachments)})

    async def remove(self, id: str) -> m.MutationReceipt:
        return await self._mutation("removeItem", {"id": identifier(id)}, m.MutationReceipt)

    async def publish(self, id: str, options: m.PublishItem | None = None) -> m.Item:
        values = (options or m.PublishItem()).model_dump(by_alias=True, exclude_none=True)
        return await self._mutation("publishItem", {"input": {"id": identifier(id), **values}}, m.Item)

    async def raise_priority(self, id: str, options: m.PublishItem) -> m.Item:
        if not options.priority_status_id:
            raise ValueError("priority_status_id is required")
        return await self._mutation("increaseItemPriorityStatus", {"input": {
            "id": identifier(id), **options.model_dump(by_alias=True, exclude_none=True)}}, m.Item)

    async def priorities(self, id: str, price: Decimal) -> list[m.Priority]:
        if not isinstance(price, Decimal) or not price.is_finite() or price < 0:
            raise ValueError("price must be a nonnegative finite Decimal")
        raw = await self._value("itemPriorityStatuses", {"itemId": identifier(id), "price": price})
        try:
            return [m.Priority.model_validate(item) for item in raw]  # type: ignore[union-attr]
        except (ValidationError, TypeError):
            raise ProtocolError("Invalid priority response", operation="itemPriorityStatuses") from None

    async def _batch(self, ids: Sequence[str], call: Callable[[str], Awaitable[T]]) -> m.BatchResult[T]:
        if isinstance(ids, (str, bytes)):
            raise TypeError("Expected a sequence of IDs")
        targets = [identifier(id) for id in ids]
        if len(targets) != len(set(targets)):
            raise ValueError("Batch targets must be unique")
        results: list[m.Outcome[T]] = []
        for id in targets:
            try:
                results.append(m.Outcome(key=id, value=await call(id)))
            except PlayerokError as exc:
                results.append(m.Outcome(key=id, error=failure(exc)))
        return m.BatchResult(results=results)

    async def remove_many(self, ids: Sequence[str]) -> m.BatchResult[m.MutationReceipt]:
        return await self._batch(ids, self.remove)

    async def update_many(self, ids: Sequence[str], changes: m.UpdateItem) -> m.BatchResult[m.Item]:
        return await self._batch(ids, lambda id: self.update(id, changes))

    async def publish_many(self, ids: Sequence[str], options: m.PublishItem | None = None) -> m.BatchResult[m.Item]:
        return await self._batch(ids, lambda id: self.publish(id, options))


class DealsService(Collection[m.Deal, m.DealFilter]):
    def __init__(self, executor: Executor, identity: Identity):
        super().__init__(executor, identity, "deals", m.Deal, m.DealFilter, own=True)
        self.message_templates = Collection(executor, identity, "messageTemplates", m.MessageTemplate, m.TemplateFilter)

    async def get(self, id: str) -> m.Deal | None:
        return await self._model("deal", {"id": identifier(id)}, m.Deal)

    async def count(self, filter: m.DealFilter | None = None) -> int:
        raw = await self._value("countDeals", {"filter": filter.wire() if filter else {"userId": await self._identity()}})
        if type(raw) is not int:
            raise ProtocolError("Invalid deal count", operation="countDeals")
        return raw

    async def create(self, deal: m.CreateDeal) -> m.Transaction:
        return await self._mutation("createDeal", {"input": deal.wire()}, m.Transaction)

    async def update_status(self, id: str, status: m.DealStatus) -> m.Deal:
        if not isinstance(status, m.DealStatus):
            raise TypeError("Expected DealStatus")
        return await self._mutation("updateDeal", {"input": {"id": identifier(id), "status": status.value}}, m.Deal)

    async def report_problem(self, id: str, problem: m.ReportProblem) -> m.Deal:
        return await self._mutation("reportDealProblem", {"input": {"dealId": identifier(id), **problem.wire()}}, m.Deal)

    async def resolve_problem(self, id: str) -> m.Deal:
        return await self._mutation("resolveDealProblem", {"input": {"dealId": identifier(id)}}, m.Deal)


class ReviewsService(Collection[m.Review, m.UserFilter]):
    def __init__(self, executor: Executor, identity: Identity):
        super().__init__(executor, identity, "testimonials", m.Review, m.UserFilter, own=True)

    async def create(self, review: m.CreateReview) -> m.Review:
        return await self._mutation("createTestimonial", {"input": review.model_dump(by_alias=True)}, m.Review)

    async def update(self, id: str, changes: m.UpdateReview) -> m.Review:
        return await self._mutation("updateTestimonial", {"input": {"id": identifier(id), **changes.wire()}}, m.Review)

    async def remove(self, id: str) -> m.MutationReceipt:
        return await self._mutation("removeTestimonial", {"id": identifier(id)}, m.MutationReceipt)


class CatalogService(Service):
    def __init__(self, executor: Executor, identity: Identity):
        super().__init__(executor, identity)
        self.games = Collection(executor, identity, "games", m.Game, m.GameFilter)
        self.obtaining_types = Collection(executor, identity, "gameCategoryObtainingTypes", m.ObtainingType, m.CategoryFilter)
        self.data_fields = Collection(executor, identity, "gameCategoryDataFields", m.DataField, m.CategoryFilter)

    async def game(self, id: str | None = None, *, slug: str | None = None) -> m.Game | None:
        return await self._model("GamePage", selector(id, slug), m.Game, root="game")

    async def category(self, id: str | None = None, *, slug: str | None = None) -> m.Category | None:
        return await self._model("GamePageCategory", selector(id, slug), m.Category, root="gameCategory")


class FinanceService(Service):
    def __init__(self, executor: Executor, identity: Identity):
        super().__init__(executor, identity)
        self.transactions = Collection(executor, identity, "transactions", m.Transaction, m.FinanceFilter, own=True)
        self.payouts = Collection(executor, identity, "payouts", m.Payout, m.FinanceFilter, own=True)
        self.cards = Collection(executor, identity, "verifiedCards", m.Card, m.UserFilter)

    async def transaction(self, id: str) -> m.Transaction | None:
        return await self._model("transaction", {"id": identifier(id)}, m.Transaction)

    async def withdraw(self, payment: m.Payment, *, provider_fields: m.ProviderInput | None = None) -> m.Transaction:
        return await self._mutation("requestWithdrawal", {"input": self._payment(payment, provider_fields)}, m.Transaction)

    async def create_payout(self, input: m.ProviderInput) -> m.Payout:
        return await self._mutation("createPayout", {"input": input.fields}, m.Payout)

    async def payment_url(self, payment: m.Payment, *, provider_fields: m.ProviderInput | None = None) -> str:
        raw = await self._value("createPaymentURL", {"input": self._payment(payment, provider_fields)})
        if not isinstance(raw, str) or not raw.startswith("https://"):
            raise UnknownMutationResultError("Payment URL was not confirmed", operation="createPaymentURL")
        return raw

    async def choose_card(self, id: str) -> bool:
        raw = await self._value("setChosenCard", {"input": {"id": identifier(id)}})
        if not isinstance(raw, bool):
            raise UnknownMutationResultError("Card selection was not confirmed", operation="setChosenCard")
        return raw

    @staticmethod
    def _payment(payment: m.Payment, fields: m.ProviderInput | None) -> dict[str, object]:
        extra = fields.fields if fields else {}
        if {"value", "providerId"} & extra.keys():
            raise ValueError("Provider fields cannot override payment amount/provider")
        return {**payment.wire(), **extra}


class WorkflowsService:
    def __init__(self, items: ItemsService):
        self._items = items

    async def create_and_publish_item(self, item: m.CreateItem, *, options: m.PublishItem | None = None,
                                      attachments: Sequence[m.FileUpload] = ()) -> m.WorkflowResult[m.Item]:
        results: list[m.Outcome[m.Item]] = []
        step = "create"
        try:
            created = await self._items.create(item, attachments=attachments)
            results.append(m.Outcome(key=step, value=created))
            step = "publish"
            results.append(m.Outcome(key=step, value=await self._items.publish(created.id, options)))
        except PlayerokError as exc:
            results.append(m.Outcome(key=step, error=failure(exc)))
            return m.WorkflowResult(results=results, completed=False)
        return m.WorkflowResult(results=results, completed=True)

    async def publish_and_raise_item(self, id: str, raise_options: m.PublishItem, *,
                                      publish_options: m.PublishItem | None = None) -> m.WorkflowResult[m.Item]:
        identifier(id)
        if not raise_options.priority_status_id:
            raise ValueError("priority_status_id is required")
        results: list[m.Outcome[m.Item]] = []
        step = "publish"
        try:
            results.append(m.Outcome(key=step, value=await self._items.publish(id, publish_options)))
            step = "raise"
            results.append(m.Outcome(key=step, value=await self._items.raise_priority(id, raise_options)))
        except PlayerokError as exc:
            results.append(m.Outcome(key=step, error=failure(exc)))
            return m.WorkflowResult(results=results, completed=False)
        return m.WorkflowResult(results=results, completed=True)


class RawService:
    """Experimental operation registry access; no stability guarantee for wire variables."""
    def __init__(self, executor: Executor):
        self._executor = executor

    async def execute(self, operation: str, variables: dict[str, object]) -> dict[str, object]:
        return await self._executor.execute(operation, variables)
