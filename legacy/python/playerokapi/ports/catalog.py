"""Catalog contract: games, categories, obtaining types, data fields."""
from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol, TypeVar, runtime_checkable

from ..models import Category, DataField, Game, ObtainingType, Page, Pagination

T = TypeVar("T")


@runtime_checkable
class CollectionPort(Protocol[T]):
    async def list(self, *, filter: object = None,
                   page: Pagination | None = None) -> Page[T]: ...
    def iter(self, *, filter: object = None, page_size: int = 50,
             limit: int | None = None) -> AsyncIterator[T]: ...


@runtime_checkable
class CatalogPort(Protocol):
    games: CollectionPort[Game]
    obtaining_types: CollectionPort[ObtainingType]
    data_fields: CollectionPort[DataField]

    async def game(self, id: str | None = None, *, slug: str | None = None) -> Game | None: ...
    async def category(self, id: str | None = None,
                       *, slug: str | None = None) -> Category | None: ...
