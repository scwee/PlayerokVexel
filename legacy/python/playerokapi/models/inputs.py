"""Strict input models: filters and mutation payloads (extra="forbid")."""
from __future__ import annotations

from decimal import Decimal
from typing import Annotated

from pydantic import Field, JsonValue

from .base import Identifier, Input


class Pagination(Input):
    first: int = Field(default=20, ge=1, le=100)
    after: str | None = None


class ItemFilter(Input):
    user_id: str | None = None
    game_id: str | None = None
    category_id: str | None = None
    status: list[str] | None = None
    with_official: bool | None = None


class DealFilter(Input):
    user_id: str | None = None
    status: str | None = None
    direction: str | None = None


class ChatFilter(Input):
    user_id: str | None = None
    status: str | None = None
    bookmarked: bool | None = None


class FinanceFilter(Input):
    user_id: str | None = None
    status: str | None = None
    direction: str | None = None
    operation: str | None = None


class GameFilter(Input):
    name: str | None = None


class CategoryFilter(Input):
    """Фильтр каталога. Для `gameCategoryDataFields` сервер требует `obtaining_type_id`,
    когда у категории несколько способов получения (подтверждено живой схемой)."""

    game_category_id: Identifier
    obtaining_type_id: str | None = None


class MessageFilter(Input):
    chat_id: Identifier


class TemplateFilter(Input):
    type: str = "ACTIVE_DEAL_PROBLEM"


class FieldValue(Input):
    id: Identifier
    value: str


class CreateItem(Input):
    """Создание черновика лота. Сервер требует хотя бы одно изображение-вложение
    (иначе возвращает 400 `Please provide at least one attachment`); передавайте его
    через `items.create(..., attachments=[...])`."""

    game_category_id: Identifier
    name: Annotated[str, Field(min_length=1)]
    price: Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
    description: str = ""
    obtaining_type_id: str | None = None
    data_fields: list[FieldValue] = Field(default_factory=list)
    attributes: list[FieldValue] = Field(default_factory=list)
    comment: str | None = None


class UpdateItem(Input):
    name: Annotated[str, Field(min_length=1)] | None = None
    price: Annotated[Decimal, Field(ge=0, allow_inf_nan=False)] | None = None
    description: str | None = None
    data_fields: list[FieldValue] | None = None
    attributes: list[FieldValue] | None = None
    comment: str | None = None


class PublishItem(Input):
    priority_status_id: str | None = None
    provider_id: Identifier = "LOCAL"


class SendMessage(Input):
    text: Annotated[str, Field(min_length=1)] | None = Field(default=None, repr=False)


class UpdateChat(Input):
    bookmarked: bool | None = None
    status: str | None = None


class CreateDeal(Input):
    item_id: Identifier
    obtaining_fields: list[FieldValue] | None = None


class ReportProblem(Input):
    description: Annotated[str, Field(min_length=1)]
    problem_type_id: Identifier


class CreateReview(Input):
    deal_id: Identifier
    rating: int = Field(ge=1, le=5)
    text: str = ""


class UpdateReview(Input):
    rating: int | None = Field(default=None, ge=1, le=5)
    text: str | None = None


class Button(Input):
    text: str
    url: str | None = None
    type: str | None = None


class BulkMessage(Input):
    text: Annotated[str, Field(min_length=1)]
    selector: ChatFilter | None = None
    buttons: list[Button] | None = None


class Payment(Input):
    value: Annotated[Decimal, Field(gt=0, allow_inf_nan=False)]
    provider_id: Identifier


class ProviderInput(Input):
    """Provider-defined fields with explicit names; not arbitrary method kwargs."""

    fields: dict[str, JsonValue]
