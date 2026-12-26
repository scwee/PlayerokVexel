"""Finance contracts."""
from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol, runtime_checkable

from ..models import (Card, FinanceFilter, Page, Pagination, Payment, Payout, ProviderInput,
                      Transaction, UserFilter)


@runtime_checkable
class TransactionsPort(Protocol):
    async def list(self, *, filter: FinanceFilter | None = None,
                   page: Pagination | None = None) -> Page[Transaction]: ...
    def iter(self, *, filter: FinanceFilter | None = None, page_size: int = 50,
             limit: int | None = None) -> AsyncIterator[Transaction]: ...


@runtime_checkable
class PayoutsPort(Protocol):
    async def list(self, *, filter: FinanceFilter | None = None,
                   page: Pagination | None = None) -> Page[Payout]: ...
    def iter(self, *, filter: FinanceFilter | None = None, page_size: int = 50,
             limit: int | None = None) -> AsyncIterator[Payout]: ...


@runtime_checkable
class CardsPort(Protocol):
    async def list(self, *, filter: UserFilter | None = None,
                   page: Pagination | None = None) -> Page[Card]: ...
    def iter(self, *, filter: UserFilter | None = None, page_size: int = 50,
             limit: int | None = None) -> AsyncIterator[Card]: ...


@runtime_checkable
class FinancePort(Protocol):
    transactions: TransactionsPort
    payouts: PayoutsPort
    cards: CardsPort

    async def transaction(self, id: str) -> Transaction | None: ...
    async def withdraw(self, payment: Payment, *,
                       provider_fields: ProviderInput | None = None) -> Transaction: ...
    async def create_payout(self, input: ProviderInput) -> Payout: ...
    async def payment_url(self, payment: Payment, *,
                          provider_fields: ProviderInput | None = None) -> str: ...
    async def choose_card(self, id: str) -> bool: ...
