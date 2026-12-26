"""Primitives: model bases, timestamps, enums, pagination, credentials, uploads."""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Annotated, Generic, NewType, TypeVar

from pydantic import (BaseModel, BeforeValidator, ConfigDict, Field, JsonValue,
                      SecretStr, alias_generators)

AccountId = NewType("AccountId", str)
ChatId = NewType("ChatId", str)
MessageId = NewType("MessageId", str)
ItemId = NewType("ItemId", str)
DealId = NewType("DealId", str)
ReviewId = NewType("ReviewId", str)
Identifier = Annotated[str, Field(min_length=1, strict=True)]
T = TypeVar("T")


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True,
                              alias_generator=alias_generators.to_camel, strict=True, frozen=True)

    def wire(self) -> dict[str, JsonValue]:
        # exclude_unset preserves the distinction between omitted and explicit null.
        return self.model_dump(by_alias=True, exclude_unset=True)


class Model(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True,
                              alias_generator=alias_generators.to_camel, frozen=True)


class UnknownStatus(Model):
    raw: str


class DealStatus(str, Enum):
    PENDING = "PENDING"
    PAID = "PAID"
    SENT = "SENT"
    CONFIRMED = "CONFIRMED"
    CONFIRMED_AUTOMATICALLY = "CONFIRMED_AUTOMATICALLY"
    ROLLED_BACK = "ROLLED_BACK"


class ItemStatus(str, Enum):
    DRAFT = "DRAFT"
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    EXPIRED = "EXPIRED"
    DECLINED = "DECLINED"
    SOLD = "SOLD"
    REMOVED = "REMOVED"
    BLOCKED = "BLOCKED"


def _status(enum: type[Enum], value: object) -> object:
    if isinstance(value, str):
        try:
            return enum(value)
        except ValueError:
            return UnknownStatus(raw=value)
    return value


DealState = Annotated[DealStatus | UnknownStatus, BeforeValidator(lambda v: _status(DealStatus, v))]
ItemState = Annotated[ItemStatus | UnknownStatus, BeforeValidator(lambda v: _status(ItemStatus, v))]


def _aware(value: object) -> object:
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("Timestamp must contain a timezone")
        return value.astimezone(timezone.utc)
    return value


Timestamp = Annotated[datetime, BeforeValidator(_aware)]


class Entity(Model):
    id: Identifier


class Page(Model, Generic[T]):
    items: list[T]
    end_cursor: str | None = None
    has_next_page: bool = False
    total_count: int | None = None


class Failure(Model):
    kind: str
    operation: str | None = None
    code: str | None = None
    uncertain: bool = False


class Outcome(Model, Generic[T]):
    key: str
    value: T | None = None
    error: Failure | None = None


    @property
    def message(self) -> str:
        return self.error.kind if self.error else ""


class BatchResult(Model, Generic[T]):
    results: list[Outcome[T]]

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def errors(self) -> list[Outcome[T]]:
        return [r for r in self.results if r.error is not None]

    @property
    def success_count(self) -> int:
        return self.total - len(self.errors)

    @property
    def uncertain_count(self) -> int:
        return sum(1 for r in self.results if r.error is not None and r.error.uncertain)

    @property
    def failed_count(self) -> int:
        return len(self.errors) - self.uncertain_count

    @property
    def successful(self) -> bool:
        return all(x.error is None for x in self.results)


class WorkflowResult(BatchResult[T], Generic[T]):
    completed: bool


class UserFilter(Input):
    user_id: str | None = None


class FileUpload(Input):
    filename: Identifier
    content: bytes = Field(repr=False)
    content_type: str = "application/octet-stream"


class Credentials(Input):
    cookies: SecretStr
    user_agent: str | None = None
