"""Reviews contract."""
from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol, runtime_checkable

from ..models import CreateReview, MutationReceipt, Page, Pagination, Review, UpdateReview, UserFilter


@runtime_checkable
class ReviewsPort(Protocol):
    async def list(self, *, filter: UserFilter | None = None,
                   page: Pagination | None = None) -> Page[Review]: ...
    def iter(self, *, filter: UserFilter | None = None, page_size: int = 50,
             limit: int | None = None) -> AsyncIterator[Review]: ...
    async def create(self, review: CreateReview) -> Review: ...
    async def update(self, id: str, changes: UpdateReview) -> Review: ...
    async def remove(self, id: str) -> MutationReceipt: ...
