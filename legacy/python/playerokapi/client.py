"""Public client lifecycle and sync bridge."""
from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Coroutine, Iterator, Sequence
from typing import Any, TypeVar

from .adapters.transport_curl import CurlTransport
from .core.auth import AuthStrategy
from .core.errors import ClientClosedError
from .core.executor import Executor
from .core.middleware import Middleware, RetryPolicy
from .core.transport import CredentialProvider, RateLimiter, Transport
from .eventstream import CheckpointStore, EventStream
from .graphql.registry import OPERATIONS
from .models import Credentials
from .session import CookieAuth, SessionMonitor
from .adapters.services import (CatalogService, ChatsService, DealsService, FinanceService,
                                ItemsService, ProfileService, RawService, ReviewsService,
                                UsersService, WorkflowsService)

T = TypeVar("T")


class _ProviderAuth:
    """Adapts the historical credential_provider protocol to AuthStrategy (no recovery)."""

    def __init__(self, provider: CredentialProvider):
        self._provider = provider

    async def get(self) -> Credentials:
        return await self._provider.get()

    async def on_rejected(self, reason: str) -> bool:
        return False


class AsyncPlayerokClient:
    def __init__(self, credentials: Credentials | None = None, *, transport: Transport | None = None,
                 credential_provider: CredentialProvider | None = None, auth: AuthStrategy | None = None,
                 proxy: str | None = None, proxies: Sequence[str] | None = None,
                 timeout: float = 30, attempts: int = 3, limiter: RateLimiter | None = None,
                 retry_policy: RetryPolicy | None = None, middlewares: Sequence[Middleware] = (),
                 checkpoint_store: CheckpointStore | None = None,
                 include_reviews: bool = False, mark_read_on_start: bool = False):
        if auth is not None and credential_provider is not None:
            raise ValueError("Provide either auth or credential_provider, not both")
        if credentials is not None and auth is not None:
            raise ValueError("Provide either credentials or auth, not both: credentials would silently override the strategy")
        if transport is None and credentials is None and credential_provider is None and auth is None:
            raise ValueError("Provide credentials, an auth strategy, a credential provider or a transport")
        self._auth = auth if auth is not None else (
            _ProviderAuth(credential_provider) if credential_provider is not None else None)
        self._credentials = credentials
        # Auth is resolved on enter/before identity lookup, never at import time.
        backend = transport or CurlTransport(credentials or Credentials(cookies=""), proxy=proxy, proxies=proxies)
        self.session: SessionMonitor | None = None
        if isinstance(auth, CookieAuth):
            if isinstance(backend, CurlTransport):
                backend.managed_cookies = True
            self.session = SessionMonitor(backend, auth, timeout)
            backend = self.session
            self._auth = None
        self._executor = Executor(
            backend,
            operations=OPERATIONS, timeout=timeout, attempts=attempts, limiter=limiter,
            retry_policy=retry_policy, middlewares=middlewares, auth=self._auth)
        self._id: str | None = None
        self._identity_lock = asyncio.Lock()
        self.profile = ProfileService(self._executor, self.account_id)
        self.users = UsersService(self._executor, self.account_id)
        self.chats = ChatsService(self._executor, self.account_id)
        self.items = ItemsService(self._executor, self.account_id)
        self.deals = DealsService(self._executor, self.account_id)
        self.reviews = ReviewsService(self._executor, self.account_id)
        self.catalog = CatalogService(self._executor, self.account_id)
        self.finance = FinanceService(self._executor, self.account_id)
        self.workflows = WorkflowsService(self.items)
        self.raw = RawService(self._executor)
        self.events = EventStream(self, store=checkpoint_store, include_reviews=include_reviews,
                                  mark_read_on_start=mark_read_on_start)

    async def account_id(self) -> str:
        async with self._identity_lock:
            if self._executor.closed:
                raise ClientClosedError("Client is closed")
            if self._id is None:
                await self._load_credentials()
                self._id = (await self.profile.get()).id
            return self._id

    async def _load_credentials(self) -> None:
        if self._auth is not None and self._credentials is None:
            await self.update_credentials(await self._auth.get())

    async def update_credentials(self, credentials: Credentials) -> None:
        if self._executor.closed:
            raise ClientClosedError("Client is closed")
        await self._executor.transport.update_credentials(credentials)
        self._credentials = credentials
        self._id = None

    async def close(self) -> None:
        if self._executor.closed:
            return
        self._executor.closed = True
        await self.events.stop()
        await self._executor.transport.close()

    async def __aenter__(self) -> AsyncPlayerokClient:
        if self._executor.closed:
            raise ClientClosedError("Client is closed")
        try:
            if self.session and self.session.account_id is None:
                self._id = (await self.session.check()).id
            await self._load_credentials()
        except BaseException:
            await self.close()
            raise
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()


class _Bridge:
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.closed = False
        self.thread = threading.Thread(target=self.loop.run_forever, name="playerok-sdk", daemon=True)
        self.thread.start()

    def call(self, coroutine: Coroutine[Any, Any, T]) -> T:
        if self.closed:
            coroutine.close()
            raise ClientClosedError("Client is closed")
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            coroutine.close()
            raise RuntimeError("Use AsyncPlayerokClient inside an async application")
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result()

    def iterate(self, source: AsyncIterator[T]) -> Iterator[T]:
        async def next_value() -> T:
            return await source.__anext__()
        try:
            while True:
                try:
                    yield self.call(next_value())
                except StopAsyncIteration:
                    return
        finally:
            if not self.closed and hasattr(source, "aclose"):
                self.call(source.aclose())

    def close(self) -> None:
        if self.closed:
            return
        async def shutdown() -> None:
            pending = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await self.loop.shutdown_asyncgens()
        self.call(shutdown())
        self.closed = True
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=10)
        if self.thread.is_alive():
            raise RuntimeError("SDK thread failed to stop")
        self.loop.close()


class PlayerokClient:
    def __init__(self, credentials: Credentials | None = None, *, transport: Transport | None = None,
                 credential_provider: CredentialProvider | None = None, auth: AuthStrategy | None = None,
                 proxy: str | None = None, proxies: Sequence[str] | None = None,
                 timeout: float = 30, attempts: int = 3, limiter: RateLimiter | None = None,
                 retry_policy: RetryPolicy | None = None, middlewares: Sequence[Middleware] = (),
                 checkpoint_store: CheckpointStore | None = None,
                 include_reviews: bool = False, mark_read_on_start: bool = False):
        from . import sync_services as sync
        self._bridge = _Bridge()
        async def create() -> AsyncPlayerokClient:
            return AsyncPlayerokClient(credentials, transport=transport, credential_provider=credential_provider,
                                       auth=auth, proxy=proxy, proxies=proxies, timeout=timeout,
                                       attempts=attempts, limiter=limiter, retry_policy=retry_policy,
                                       middlewares=middlewares, checkpoint_store=checkpoint_store,
                                       include_reviews=include_reviews, mark_read_on_start=mark_read_on_start)
        try:
            self._async = self._bridge.call(create())
        except BaseException:
            self._bridge.close()
            raise
        self.profile = sync.ProfileService(self._async.profile, self._bridge)
        self.users = sync.UsersService(self._async.users, self._bridge)
        self.chats = sync.ChatsService(self._async.chats, self._bridge)
        self.items = sync.ItemsService(self._async.items, self._bridge)
        self.deals = sync.DealsService(self._async.deals, self._bridge)
        self.reviews = sync.ReviewsService(self._async.reviews, self._bridge)
        self.catalog = sync.CatalogService(self._async.catalog, self._bridge)
        self.finance = sync.FinanceService(self._async.finance, self._bridge)
        self.workflows = sync.WorkflowsService(self._async.workflows, self._bridge)
        self.raw = sync.RawService(self._async.raw, self._bridge)
        self.events = sync.EventsService(self._async.events, self._bridge)

    def account_id(self) -> str:
        return self._bridge.call(self._async.account_id())

    def update_credentials(self, credentials: Credentials) -> None:
        self._bridge.call(self._async.update_credentials(credentials))

    def close(self) -> None:
        if not self._bridge.closed:
            try:
                self._bridge.call(self._async.close())
            finally:
                self._bridge.close()

    def __enter__(self) -> PlayerokClient:
        try:
            self._bridge.call(self._async.__aenter__())
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class ClientBuilder:
    """Аккумулирует конфигурацию клиента для DI (конфиги сайта, тесты); строит async- или sync-клиент.

    Методы возвращают self, финализаторы — `build()` (AsyncPlayerokClient) и `build_sync()`
    (PlayerokClient). Повторный вызов одного метода перезаписывает значение; `middleware()`
    добавляет в список.
    """

    def __init__(self) -> None:
        self._options: dict[str, object] = {}

    def _set(self, key: str, value: object) -> "ClientBuilder":
        self._options[key] = value
        return self

    def credentials(self, value: Credentials) -> "ClientBuilder":
        return self._set("credentials", value)

    def transport(self, value: Transport) -> "ClientBuilder":
        return self._set("transport", value)

    def auth(self, value: AuthStrategy) -> "ClientBuilder":
        return self._set("auth", value)

    def credential_provider(self, value: CredentialProvider) -> "ClientBuilder":
        return self._set("credential_provider", value)

    def middleware(self, *values: Middleware) -> "ClientBuilder":
        self._options.setdefault("middlewares", []).extend(values)
        return self

    def retry_policy(self, value: RetryPolicy) -> "ClientBuilder":
        return self._set("retry_policy", value)

    def limiter(self, value: RateLimiter) -> "ClientBuilder":
        return self._set("limiter", value)

    def timeout(self, seconds: float) -> "ClientBuilder":
        return self._set("timeout", seconds)

    def attempts(self, value: int) -> "ClientBuilder":
        return self._set("attempts", value)

    def proxy(self, value: str) -> "ClientBuilder":
        return self._set("proxy", value)

    def proxies(self, value: Sequence[str]) -> "ClientBuilder":
        return self._set("proxies", value)

    def checkpoint_store(self, value: CheckpointStore) -> "ClientBuilder":
        return self._set("checkpoint_store", value)

    def include_reviews(self, value: bool) -> "ClientBuilder":
        return self._set("include_reviews", value)

    def mark_read_on_start(self, value: bool) -> "ClientBuilder":
        return self._set("mark_read_on_start", value)

    def build(self) -> AsyncPlayerokClient:
        return AsyncPlayerokClient(**self._options)  # type: ignore[arg-type]

    def build_sync(self) -> PlayerokClient:
        return PlayerokClient(**self._options)  # type: ignore[arg-type]
