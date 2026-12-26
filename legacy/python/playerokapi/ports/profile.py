"""Profile and user lookup contracts."""
from __future__ import annotations

from typing import Protocol, runtime_checkable

from ..models import Balance, Profile, User


@runtime_checkable
class ProfilePort(Protocol):
    async def get(self) -> Profile: ...
    async def balance(self) -> Balance | None: ...
    async def notifications_enabled(self) -> bool: ...


@runtime_checkable
class UsersPort(Protocol):
    async def get(self, id: str | None = None, *, username: str | None = None) -> User | None: ...
