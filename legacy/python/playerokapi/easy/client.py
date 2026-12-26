"""Входные точки короткого API."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

from .. import sync_services
from ..client import AsyncPlayerokClient, _Bridge
from ..core.auth import AuthStrategy
from ..core.errors import AuthenticationError, ClientClosedError
from ..core.transport import Transport
from ..eventstream import Event
from ..login import EmailCodeAuth
from ..models import Credentials
from ..session import CookieAuth
from .automation import Delivery, Raising
from .commands import Commands
from .events import Handlers, SQLiteCheckpointStore
from .sync_commands import SyncCommands


class AsyncPlayerok(Commands, Handlers):
    """Асинхронный клиент и бот. Полные сервисы доступны через sdk."""
    def __init__(self, *, cookies_file: str | Path | None = None, cookies: str | None = None,
                 auto_update_cookies: bool = True, session_check_interval: float = 1800,
                 timeout: float = 30, retries: int = 2, proxy: str | None = None,
                 auth: AuthStrategy | None = None, transport: Transport | None = None,
                 checkpoint_store: SQLiteCheckpointStore | None = None,
                 mark_read_on_start: bool = True,
                 ledger_path: str | Path = "playerok-automation.sqlite3"):
        Handlers.__init__(self)
        if sum(x is not None for x in (cookies_file, cookies, auth)) > 1:
            raise ValueError("Укажите один источник авторизации")
        if cookies_file is not None:
            auth = CookieAuth.from_file(cookies_file, auto_update=auto_update_cookies,
                                        check_interval=session_check_interval)
        self.sdk = AsyncPlayerokClient(Credentials(cookies=cookies) if cookies is not None else None,
                                       auth=auth, transport=transport, timeout=timeout, attempts=retries + 1,
                                       proxy=proxy, checkpoint_store=checkpoint_store,
                                       mark_read_on_start=mark_read_on_start)
        self.items, self.chats, self.deals = self.sdk.items, self.sdk.chats, self.sdk.deals
        self.catalog, self.finance, self.profile = self.sdk.catalog, self.sdk.finance, self.sdk.profile
        self.workflows, self.raw, self.events = self.sdk.workflows, self.sdk.raw, self.sdk.events
        self.delivery = Delivery(self, ledger_path)
        self.raising = Raising(self, ledger_path)
        self._store = checkpoint_store
        self._runner: asyncio.Task | None = None
        self._workers: list[asyncio.Task] = []
        self._closed = False

    @classmethod
    def from_email(cls, email: str, code_provider: Callable, *, proxy: str | None = None,
                   mark_read_on_start: bool = True) -> AsyncPlayerok:
        return cls(auth=EmailCodeAuth(email, code_provider=code_provider, proxy=proxy), proxy=proxy,
                   mark_read_on_start=mark_read_on_start)

    def session_status(self) -> str:
        if self._closed:
            return "CLOSED"
        return self.sdk.session.state if self.sdk.session else "UNMONITORED"

    async def __aenter__(self) -> AsyncPlayerok:
        await self.sdk.__aenter__()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def _sessions(self) -> None:
        session = self.sdk.session
        if session:
            while True:
                name = await session.events.get()
                if name in {"session.error", "session.challenge_required"}:
                    await self._error(RuntimeError(name))
                await self._notify(name)

    async def _process(self, event: Event) -> None:
        persisted = self._store if event.source in {"poll", "ws"} else None
        durable = persisted if not event.kind.startswith("stream.") else None
        if event.kind.startswith("stream.") and persisted:
            persisted.ack(event)
        if durable and not durable.claim(event):
            return
        try:
            if await self._dispatch(event) and durable:
                durable.ack(event)
        except Exception as exc:
            await self._error(exc)

    async def _listen(self) -> None:
        if self._store:
            for event in self._store.pending(await self.my_id()):
                await self._process(event)
        async for event in self.events.listen():
            await self._process(event)

    async def start(self) -> None:
        if self._closed:
            raise ClientClosedError("Client is closed")
        if self._workers or (self._runner and not self._runner.done()):
            return
        if self.sdk.session:
            # При старте бота с истёкшим файлом оставляем монитор запущенным.
            self._workers = [asyncio.create_task(self._sessions())]
            try:
                while self._workers and not self._closed:
                    try:
                        await self.my_id()
                        break
                    except AuthenticationError:
                        await asyncio.sleep(5)
            except BaseException:
                await self.stop()
                raise
            if self._closed or not self._workers:
                return
        else:
            await self.sdk.__aenter__()
            await self.my_id()
        self.events.include_reviews = bool(self._callbacks["review.created"])
        self._runner = asyncio.create_task(self._listen())
        self._workers.append(asyncio.create_task(self.raising.run(self._error)))

    async def stop(self) -> None:
        tasks = [t for t in (self._runner, *self._workers) if t and t is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.events.stop()
        self._workers.clear()
        self._runner = None

    async def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                await self.stop()
                await self.sdk.close()
            finally:
                self.raising.close()
                self.delivery.close()

    async def _run(self) -> None:
        try:
            await self.start()
            if self._runner:
                await self._runner
        finally:
            await self.close()

    def run(self) -> None:
        """Запустить отдельный скрипт. В работающем event loop используйте await start()."""
        asyncio.run(self._run())


class Playerok(SyncCommands, Handlers):
    """Синхронные команды. Все запросы выполняются на одном цикле SDK."""
    def __init__(self, *, cookies_file: str | Path | None = None, cookies: str | None = None,
                 auto_update_cookies: bool = True, session_check_interval: float = 1800,
                 timeout: float = 30, retries: int = 2, proxy: str | None = None,
                 auth: AuthStrategy | None = None, transport: Transport | None = None,
                 checkpoint_store: SQLiteCheckpointStore | None = None,
                 mark_read_on_start: bool = True,
                 ledger_path: str | Path = "playerok-automation.sqlite3"):
        self._async = AsyncPlayerok(cookies_file=cookies_file, cookies=cookies, auth=auth,
                                    auto_update_cookies=auto_update_cookies, timeout=timeout, retries=retries,
                                    session_check_interval=session_check_interval, transport=transport,
                                    proxy=proxy, checkpoint_store=checkpoint_store, ledger_path=ledger_path,
                                    mark_read_on_start=mark_read_on_start)
        self._bridge = _Bridge()
        self._callbacks = self._async._callbacks
        self.delivery, self.raising = self._async.delivery, self._async.raising
        sdk = self._async.sdk
        self.items = sync_services.ItemsService(sdk.items, self._bridge)
        self.chats = sync_services.ChatsService(sdk.chats, self._bridge)
        self.deals = sync_services.DealsService(sdk.deals, self._bridge)
        self.profile = sync_services.ProfileService(sdk.profile, self._bridge)
        self.catalog = sync_services.CatalogService(sdk.catalog, self._bridge)
        self.finance = sync_services.FinanceService(sdk.finance, self._bridge)
        self.workflows = sync_services.WorkflowsService(sdk.workflows, self._bridge)
        self.raw = sync_services.RawService(sdk.raw, self._bridge)
        self.events = sync_services.EventsService(sdk.events, self._bridge)

    @classmethod
    def from_email(cls, email: str, code_provider: Callable[[str], str], *, proxy: str | None = None,
                   mark_read_on_start: bool = True) -> Playerok:
        async def code(prompt: str) -> str:
            return await asyncio.to_thread(code_provider, prompt)
        return cls(auth=EmailCodeAuth(email, code_provider=code, proxy=proxy), proxy=proxy,
                   mark_read_on_start=mark_read_on_start)

    def __enter__(self) -> Playerok:
        try:
            self._bridge.call(self._async.__aenter__())
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def session_status(self) -> str:
        return self._async.session_status()

    def start(self) -> None:
        self._bridge.call(self._async.start())

    def stop(self) -> None:
        self._bridge.call(self._async.stop())

    def run(self) -> None:
        try:
            self._bridge.call(self._async._run())
        finally:
            self.close()

    def close(self) -> None:
        if not self._bridge.closed:
            try:
                self._bridge.call(self._async.close())
            finally:
                self._bridge.close()
