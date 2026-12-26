"""Pluggable call policies: rate limiting, retry delays and the middleware chain."""
from __future__ import annotations

import asyncio
import logging
import math
import random
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
from typing import Awaitable, Callable, Protocol, Sequence

from .transport import FileUpload, Operation, Response


class LocalRateLimiter:
    def __init__(self, interval: float = 0.25):
        if interval < 0:
            raise ValueError("interval must be nonnegative")
        self.interval = interval
        self._lock = asyncio.Lock()
        self._next = 0.0

    async def acquire(self) -> None:
        async with self._lock:
            await asyncio.sleep(max(0.0, self._next - time.monotonic()))
            self._next = time.monotonic() + self.interval


class RetryPolicy(Protocol):
    def delay(self, attempt: int, retry_after: str | None) -> float: ...


def retry_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


class FixedExponentialBackoff:
    """Exponential delay with jitter; honors a numeric or HTTP-date Retry-After."""

    def __init__(self, base: float = 0.5, cap: float = 5.0, jitter: float = 0.1):
        if base <= 0 or cap < base or jitter < 0:
            raise ValueError("invalid backoff parameters")
        self.base, self.cap, self.jitter = base, cap, jitter

    def delay(self, attempt: int, retry_after: str | None) -> float:
        explicit = retry_seconds(retry_after)
        if explicit is not None:
            return explicit
        return min(self.base * 2 ** (attempt - 1), self.cap) + random.random() * self.jitter


@dataclass(frozen=True)
class CallContext:
    """Everything a middleware may inspect or alter for one transport call."""
    operation: Operation
    payload: dict[str, object]
    use_get: bool
    timeout: float
    uploads: dict[str, FileUpload] | None = None


Handler = Callable[[CallContext], Awaitable[Response]]


class Middleware(Protocol):
    async def __call__(self, context: CallContext, nxt: Handler) -> Response: ...


class MiddlewareChain:
    """Composes middlewares over a base handler; the first middleware runs outermost."""

    def __init__(self, middlewares: Sequence[Middleware], handler: Handler):
        self._middlewares = tuple(middlewares)
        self._handler = handler

    async def __call__(self, context: CallContext) -> Response:
        async def dispatch(index: int, ctx: CallContext) -> Response:
            if index >= len(self._middlewares):
                return await self._handler(ctx)
            middleware = self._middlewares[index]

            async def nxt(c: CallContext) -> Response:
                return await dispatch(index + 1, c)

            return await middleware(ctx, nxt)

        return await dispatch(0, context)


class LoggingMiddleware:
    """Логирует имя операции, статус и длительность вызова; payload и cookies не логируются."""

    def __init__(self, logger: logging.Logger | None = None):
        self._logger = logger or logging.getLogger("playerokapi.transport")

    async def __call__(self, context: CallContext, nxt: Handler) -> Response:
        started = time.monotonic()
        try:
            response = await nxt(context)
        except Exception:
            self._logger.warning("%s failed (%.0f ms)", context.operation.name,
                                 (time.monotonic() - started) * 1000)
            raise
        self._logger.info("%s -> %s (%.0f ms)", context.operation.name, response.status,
                          (time.monotonic() - started) * 1000)
        return response
