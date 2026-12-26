"""Event stream contract (implemented by playerokapi.eventstream.EventStream)."""
from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol, runtime_checkable

from ..eventstream import Event


@runtime_checkable
class EventsPort(Protocol):
    def listen(self) -> AsyncIterator[Event]: ...
    async def stop(self) -> None: ...
