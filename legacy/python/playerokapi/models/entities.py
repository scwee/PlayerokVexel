"""Wire-independent entity models, aligned with the live operation selections.

All response models tolerate unknown fields (extra="allow") and unknown status
strings (UnknownStatus). Optional fields marked None may be genuinely absent —
verified against live responses (e.g. viewer.balance can be null).
"""
from __future__ import annotations

from decimal import Decimal

from pydantic import Field, field_validator

from .base import (DealState, Entity, ItemState, Model, Timestamp)


class User(Entity):
    username: str | None = None
    avatar_url: str | None = Field(default=None, alias="avatarURL")
    is_online: bool | None = None
    is_blocked: bool | None = None
    is_vip: bool | None = None


class Profile(User):
    role: str | None = None
    balance: Balance | None = None
    has_enabled_notifications: bool | None = None


class Balance(Model):
    """Playerok amounts in RUB, represented exactly as Decimal."""

    id: str | None = None
    value: Decimal | None = None
    available: Decimal | None = None
    frozen: Decimal | None = None
    withdrawable: Decimal | None = None
    pending_income: Decimal | None = None


class Attachment(Entity):
    url: str | None = None
    filename: str | None = None
    mime: str | None = None


class Item(Entity):
    name: str | None = None
    slug: str | None = None
    description: str | None = None
    price: Decimal | None = None
    raw_price: Decimal | None = None
    seller_type: str | None = None
    status: ItemState | None = None
    user: User | None = None
    priority: int | str | None = None
    created_at: Timestamp | None = None


class Chat(Entity):
    type: str | None = None
    unread_messages_counter: int | None = None
    bookmarked: bool | None = None
    status: str | None = None
    last_message: Message | None = None
    participants: list[User] = Field(default_factory=list)

    @field_validator("participants", mode="before")
    @classmethod
    def _null_participants_become_empty(cls, value):
        # Verified live: participants may be explicitly null (e.g. SUPPORT chats).
        return value or []


class Deal(Entity):
    user: User | None = None
    status: DealState | None = None
    status_description: str | None = None
    direction: str | None = None

    @property
    def buyer(self) -> User | None:
        return self.user if self.direction == "OUT" else None

    @property
    def seller(self) -> User | None:
        return self.item.user if self.item else None

    item: Item | None = None
    chat: Chat | None = None
    testimonial: Review | None = None
    has_problem: bool | None = None
    created_at: Timestamp | None = None


class Message(Entity):
    text: str | None = Field(default=None, repr=False)
    user: User | None = None
    deal: Deal | None = None
    file: Attachment | None = None
    is_read: bool | None = None
    is_bulk_messaging: bool | None = None
    created_at: Timestamp | None = None


class Review(Entity):
    rating: int | None = None
    text: str | None = None
    user: User | None = None
    created_at: Timestamp | None = None


class Game(Entity):
    name: str | None = None
    slug: str | None = None
    categories: list[Category] = Field(default_factory=list)


class Category(Entity):
    name: str | None = None
    slug: str | None = None


class ObtainingType(Entity):
    name: str | None = None


class DataField(Entity):
    """Поле данных категории: человекочитаемое имя — `label` (подтверждено живой схемой)."""

    label: str | None = None
    name: str | None = None
    input_type: str | None = None
    required: bool | None = None
    type: str | None = None
    hidden: bool | None = None


class Priority(Entity):
    name: str | None = None
    price: Decimal | None = None
    type: str | None = None


class Transaction(Entity):
    value: Decimal | None = None
    operation: str | None = None
    direction: str | None = None
    provider_id: str | None = None
    status: str | None = None
    payment_method_id: str | None = None
    status_expiration_date: Timestamp | None = None
    created_at: Timestamp | None = None


class Payout(Transaction):
    pass


class Card(Entity):
    number: str | None = Field(default=None, repr=False)
    chosen: bool | None = None


class AutoResponse(Entity):
    question: str | None = None
    answer: str | None = None


class MessageTemplate(Entity):
    text: str | None = None
    type: str | None = None


class MutationReceipt(Entity):
    """Acknowledgement only, not a hydrated entity."""


class UploadReceipt(Model):
    client_attachment_id: str
    url: str | None = None


for _model in (Chat, Deal, Message, Game, Profile):
    _model.model_rebuild()
