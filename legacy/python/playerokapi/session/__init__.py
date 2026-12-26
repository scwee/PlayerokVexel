"""Проверка личности до смены сессии, единый владелец credentials на один клиент."""
from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.errors import AuthenticationError, BotCheckError, ClientClosedError, PlayerokError, RateLimitError
from ..core.executor import Executor
from ..core.middleware import CallContext, Handler, retry_seconds
from ..core.transport import Operation, Response, SubscriptionFrame, Transport
from ..graphql.registry import OPERATIONS
from ..models import Credentials, Profile
from .storage import CookieManager, FileCookieStore


@dataclass(frozen=True)
class CookieAuth:
    store: FileCookieStore
    auto_update: bool = True
    check_interval: float = 1800
    watch_file: bool = True

    @classmethod
    def from_file(cls, path: str | Path, *, auto_update: bool = True, check_interval: float = 1800,
                  watch_file: bool = True) -> CookieAuth:
        if check_interval <= 0:
            raise ValueError("check_interval must be positive")
        return cls(FileCookieStore(path), auto_update, check_interval, watch_file)

    async def get(self) -> Credentials:
        return self.store.read().credentials()

    async def on_rejected(self, reason: str) -> bool:
        return False


class SessionMonitor:
    def __init__(self, transport: Transport, auth: CookieAuth, timeout: float):
        self.inner, self.auth, self.timeout = transport, auth, timeout
        self.state = "INITIALIZING"
        self.account_id: str | None = None
        self.events: asyncio.Queue[str] = asyncio.Queue(maxsize=64)
        self._lock = asyncio.Lock()
        self._disk: CookieManager | None = None
        self._current: CookieManager | None = None
        self._task: asyncio.Task | None = None
        self._next = 0.0
        self._blocked = True
        self._retry_at = 0.0
        self._limited_until = 0.0
        self._rejected: str | None = None
        if not hasattr(transport, "subscribe"):
            self.subscribe = None  # type: ignore[assignment,method-assign]
        self.subscribe_many = self._subscribe_many if callable(getattr(transport, "subscribe_many", None)) else None

    def _emit(self, name: str) -> None:
        if self.events.full():
            self.events.get_nowait()
        self.events.put_nowait(name)

    def _expire(self, challenge: bool = False) -> None:
        self._blocked = True
        self._rejected = self._disk.source if self._disk else None
        self.state = "CHALLENGE_REQUIRED" if challenge else "WAITING_FOR_COOKIES"
        self._emit("session.challenge_required" if challenge else "session.expired")

    def _save(self) -> bool:
        if self._blocked or not self._disk or not self._current:
            return False
        try:
            if self.auth.store.replace(self._disk, self._current):
                self._disk = self._current
                return True
        except OSError:
            pass
        self._emit("session.error")
        return False

    async def save(self) -> bool:
        async with self._lock:
            return self._save()

    async def _merge(self, headers: tuple[str, ...]) -> None:
        if not self._current or not headers:
            return
        newer = self._current.merged(headers)
        if newer.source == self._current.source:
            return
        try:
            creds = newer.credentials()
        except AuthenticationError:
            self._expire()
            return
        try:
            old = self._current.credentials()
        except AuthenticationError:
            old = None
        if old != creds:
            self._blocked = True
            refresh = getattr(self.inner, "refresh_cookies", self.inner.update_credentials)
            await refresh(creds)
            self._blocked = False
        self._current = newer
        if self.auth.auto_update:
            self._save()
        self._emit("session.updated")

    async def _verify(self, candidate: CookieManager) -> Profile:
        creds = candidate.credentials()
        previous = self._current
        was_blocked = self._blocked
        self._blocked = True
        captured: list[str] = []

        async def capture(ctx: CallContext, nxt: Handler) -> Response:
            response = await nxt(ctx)
            if response.status == 429:
                self._limited_until = time.monotonic() + (retry_seconds(response.headers.get("retry-after")) or 30)
            captured.extend(response.set_cookies)
            return response

        if previous is not candidate or was_blocked:
            await self.inner.update_credentials(creds)
        probe = Executor(self.inner, operations=OPERATIONS, timeout=self.timeout, attempts=1,
                         middlewares=[capture])
        try:
            data = await probe.execute("viewer")
            if not isinstance(data.get("viewer"), dict):
                raise AuthenticationError("Не удалось проверить профиль")
            profile = Profile.model_validate(data["viewer"])
            if self.account_id and profile.id != self.account_id:
                raise AuthenticationError("В файле сессия другого аккаунта")
        except (AuthenticationError, BotCheckError) as exc:
            self._expire(isinstance(exc, BotCheckError))
            self._rejected = candidate.source
            raise
        except BaseException:
            self._retry_at = time.monotonic() + 30
            self.state = "NETWORK_ERROR"
            self._emit("session.error")
            raise
        first = self.account_id is None
        self.account_id = profile.id
        if candidate is not previous:
            self._disk = candidate
        self._current = candidate
        self._rejected = None
        self._blocked = False
        self.state = "ACTIVE"
        self._retry_at = 0.0
        self._next = time.monotonic() + self.auth.check_interval
        self._emit("session.ready" if first else "session.restored" if was_blocked else "session.checked")
        await self._merge(tuple(captured))
        return profile

    async def _ensure(self, force: bool = False) -> Profile | None:
        if self.state == "CLOSED":
            raise ClientClosedError("Client is closed")
        remaining = self._limited_until - time.monotonic()
        if remaining > 0:
            raise RateLimitError("Пауза Playerok", status_code=429, retry_after=remaining)
        if self._task is None:
            self._task = asyncio.create_task(self._watch())
        candidate = self._current
        if self.auth.watch_file or force or self._blocked:
            try:
                disk = self.auth.store.read()
                disk.credentials()
                if self._disk and self._disk.source != disk.source and self._rejected != disk.source:
                    # Редактор может перезаписывать cookies несколькими порциями.
                    await asyncio.sleep(0.5)
                    if self.auth.store.read().source != disk.source:
                        raise AuthenticationError("Файл cookies ещё меняется")
                if not self._disk or disk.source != self._disk.source or self._blocked:
                    candidate = disk
            except (OSError, ValueError, AuthenticationError):
                if not candidate or self._blocked or force:
                    self.state = "WAITING_FOR_COOKIES"
                    raise AuthenticationError("Проверьте файл cookies") from None
        if not candidate or (self._blocked and self._rejected is not None
                             and candidate.source == self._rejected):
            raise AuthenticationError("Ожидается обновление файла cookies")
        if not force and self._blocked and time.monotonic() < self._retry_at:
            raise AuthenticationError("Проверка сессии временно недоступна")
        if force or self._blocked or candidate is not self._current or time.monotonic() >= self._next:
            return await self._verify(candidate)
        try:
            candidate.credentials()
        except AuthenticationError:
            self._expire()
            raise
        return None

    async def check(self) -> Profile:
        async with self._lock:
            profile = await self._ensure(True)
            if not profile or self._blocked:
                raise AuthenticationError("Сессия недействительна")
            return profile

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(min(5, self.auth.check_interval))
            try:
                async with self._lock:
                    await self._ensure()
            except (PlayerokError, ValueError, OSError):
                continue

    async def send(self, operation: Operation, payload: dict[str, object], **kwargs: Any) -> Response:
        async with self._lock:
            profile = await self._ensure()
            if self._blocked:
                raise AuthenticationError("Обновите cookies")
            if profile and operation.name == "viewer":
                return Response(200, {"data": {"viewer": profile.model_dump(by_alias=True)}}, {})
            for attempt in range(2):
                response = await self.inner.send(operation, payload, **kwargs)
                if response.status == 429:
                    delay = retry_seconds(response.headers.get("retry-after"))
                    if delay is not None:
                        self._limited_until = time.monotonic() + delay
                body = response.body if isinstance(response.body, dict) else {}
                errors = body.get("errors") if isinstance(body.get("errors"), list) else []
                rejected = response.status == 401 or any(
                    isinstance(err, dict) and isinstance(err.get("extensions"), dict)
                    and err["extensions"].get("code") == "UNAUTHENTICATED" for err in errors)
                if response.bot_check or rejected:
                    self._expire(response.bot_check)
                    if not attempt and not response.bot_check and operation.kind == "query":
                        try:
                            await self._ensure()
                        except PlayerokError:
                            return response
                        if not self._blocked:
                            continue
                elif 200 <= response.status < 300:
                    await self._merge(response.set_cookies)
                return response
        raise AssertionError("unreachable")

    async def _authorize_subscription(self) -> None:
        async with self._lock:
            await self._ensure()
            if self._blocked:
                raise AuthenticationError("Обновите cookies")

    async def _subscribe_many(self, subscriptions: Sequence[tuple[Operation, dict[str, object]]]
                              ) -> AsyncGenerator[SubscriptionFrame, None]:
        await self._authorize_subscription()
        subscribe_many = getattr(self.inner, "subscribe_many")
        async with aclosing(subscribe_many(subscriptions)) as frames:
            async for frame in frames:
                if self._blocked or self.state == "CLOSED":
                    raise AuthenticationError("Обновите cookies")
                yield frame

    async def subscribe(self, operation: Operation, variables: dict[str, object]):
        await self._authorize_subscription()
        async for message in self.inner.subscribe(operation, variables):
            yield message

    async def update_credentials(self, credentials: Credentials) -> None:
        raise ValueError("Обновите файл сессии или вызовите reload_cookies()")

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        async with self._lock:
            self.state = "CLOSED"
            await self.inner.close()
