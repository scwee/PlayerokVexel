"""curl_cffi HTTP/2 transport with browser impersonation and WS subscriptions."""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Sequence
from contextlib import aclosing
from decimal import Decimal

from curl_cffi import CurlMime
from curl_cffi.requests import AsyncSession

from ..core.errors import ClientClosedError, GraphQLError, ProtocolError
from ..core.transport import Operation, Response, SubscriptionFrame, encode_json
from ..models import Credentials, FileUpload

API_URL = "https://playerok.com/graphql"
WS_URL = "wss://playerok.com/graphql"
_log = logging.getLogger(__name__)


class CurlTransport:
    def __init__(self, credentials: Credentials, *, proxy: str | None = None,
                 proxies: Sequence[str] | None = None):
        if proxy is not None and proxies is not None:
            raise ValueError("Provide either proxy or proxies, not both")
        if proxies is not None and not proxies:
            raise ValueError("proxies must not be empty")
        self._credentials = credentials
        self._proxy = proxy
        self._proxies: tuple[str, ...] = tuple(proxies) if proxies else ()
        self._proxy_index = 0
        self._session: AsyncSession | None = None
        self._lock = asyncio.Lock()
        self._closed = False
        self._sockets: set = set()
        self.generation = 0
        self.managed_cookies = False

    def _current_proxy(self) -> str | None:
        if self._proxies:
            return self._proxies[self._proxy_index % len(self._proxies)]
        return self._proxy

    def _headers(self, name: str) -> dict[str, str]:
        headers = {
            "cookie": self._credentials.cookies.get_secret_value(),
            "accept": "application/json", "origin": "https://playerok.com",
            "referer": "https://playerok.com/", "x-gql-op": name,
            "x-apollo-operation-name": name, "x-gql-path": "/",
            "x-timezone-offset": str(time.timezone // 60),
        }
        if self._credentials.user_agent:
            headers["user-agent"] = self._credentials.user_agent
        return headers

    def _get_session(self) -> AsyncSession:
        if self._closed:
            raise ClientClosedError("Client is closed")
        if self._session is None:
            self._session = AsyncSession(impersonate="chrome", proxy=self._current_proxy())
        return self._session

    async def rotate(self) -> None:
        """Переключается на следующий прокси пула; сессия пересоберётся при следующем запросе."""
        if not self._proxies:
            return
        self._proxy_index += 1
        async with self._lock:
            if self._session is not None:
                await self._session.close()
                self._session = None

    def session_cookies(self) -> dict[str, str]:
        """Содержимое cookie-jar текущей сессии (имя → значение); пусто без сессии."""
        if self._session is None:
            return {}
        try:
            jar = getattr(self._session.cookies, "jar", None)
            if jar is not None:
                result: dict[str, str] = {}
                for morsel in jar:
                    name = getattr(morsel, "name", None) or getattr(morsel, "key", None)
                    value = getattr(morsel, "value", None)
                    if name is not None and value is not None:
                        result[name] = value
                return result
            return dict(self._session.cookies.items())
        except Exception:  # noqa: BLE001 - jar может быть недоступен, это не ошибка сети
            return {}

    async def send(self, operation: Operation, payload: dict[str, object], *,
                   use_get: bool, timeout: float,
                   uploads: dict[str, FileUpload] | None = None) -> Response:
        # Serialize session replacement with active HTTP requests.
        async with self._lock:
            session = self._get_session()
            if self.managed_cookies:
                session.cookies.clear()
            headers = self._headers(operation.name)
            multipart = None
            try:
                if use_get:
                    params = {k: encode_json(v) if isinstance(v, dict) else v for k, v in payload.items()}
                    response = await session.get(API_URL, params=params, headers=headers, timeout=timeout)
                elif uploads:
                    multipart = CurlMime()
                    multipart.addpart(name="operations", data=encode_json(payload).encode())
                    multipart.addpart(name="map", data=encode_json({str(i): [path] for i, path in enumerate(uploads)}).encode())
                    for i, upload in enumerate(uploads.values()):
                        multipart.addpart(name=str(i), filename=upload.filename,
                                          content_type=upload.content_type, data=upload.content)
                    response = await session.post(API_URL, multipart=multipart, headers=headers, timeout=timeout)
                else:
                    headers["content-type"] = "application/json"
                    response = await session.post(API_URL, data=encode_json(payload).encode(),
                                                  headers=headers, timeout=timeout)
                if self.managed_cookies:
                    session.cookies.clear()
                text = response.text
                bot = any(x in text.lower() for x in ("ddos-guard", "cf-chl-", "just a moment", "cloudflare ray id"))
                try:
                    body = json.loads(text, parse_float=Decimal)
                except (ValueError, TypeError):
                    body = None
                return Response(response.status_code, body,
                                {k.lower(): v for k, v in response.headers.items()}, bot,
                                tuple(response.headers.get_list("set-cookie")) if self.managed_cookies else ())
            finally:
                if multipart is not None:
                    multipart.close()

    async def subscribe(self, operation: Operation, variables: dict[str, object]) -> AsyncIterator[dict[str, object]]:
        async with aclosing(self.subscribe_many([(operation, variables)])) as frames:
            async for frame in frames:
                if frame.kind == "error":
                    raise GraphQLError("WebSocket subscription rejected", operation=operation.name)
                if frame.kind == "next":
                    yield frame.payload

    async def subscribe_many(self, subscriptions: Sequence[tuple[Operation, dict[str, object]]]
                             ) -> AsyncGenerator[SubscriptionFrame, None]:
        """Run independent GraphQL subscriptions over one authenticated socket."""
        if not subscriptions or any(op.kind != "subscription" for op, _ in subscriptions):
            raise ValueError("Expected subscription operations")
        generation = self.generation
        headers = self._headers(subscriptions[0][0].name)
        headers["sec-websocket-protocol"] = "graphql-transport-ws"
        socket = await self._get_session().ws_connect(WS_URL, headers=headers, timeout=15, allow_redirects=False)
        self._sockets.add(socket)
        try:
            if generation != self.generation or self._closed:
                return
            await socket.send_json({"type": "connection_init", "payload": {"x-gql-op": "ws-subscription"}})
            deadline = time.monotonic() + 15
            while True:
                frame = await asyncio.wait_for(_receive(socket), max(0, deadline - time.monotonic()))
                if frame["type"] == "connection_ack":
                    break
                if frame["type"] != "ping":
                    raise ProtocolError("WebSocket handshake rejected")
                await socket.send_json({"type": "pong"})

            active = {}
            for operation, variables in subscriptions:
                key = str(uuid.uuid4())
                active[key] = operation.name
                await socket.send_json({"id": key, "type": "subscribe", "payload": {
                    "operationName": operation.name, "query": operation.text, "variables": variables}})
            _log.debug("WebSocket connected, sent %d subscriptions", len(active))
            yield SubscriptionFrame("connected")
            async with aclosing(_incoming(socket)) as incoming:
                async for frame in incoming:
                    if self._closed or generation != self.generation:
                        return
                    key = frame.get("id")
                    name = active.get(key)
                    if name is None:
                        continue  # Late frame for an operation that has already ended.
                    kind, payload = frame["type"], frame.get("payload")
                    if kind == "next" and isinstance(payload, dict) and not payload.get("errors"):
                        yield SubscriptionFrame("next", name, payload)
                    else:
                        active.pop(key)
                        yield SubscriptionFrame("complete" if kind == "complete" else "error", name)
                        if not active:
                            return
        finally:
            self._sockets.discard(socket)
            await _close_socket(socket)

    async def refresh_cookies(self, credentials: Credentials) -> None:
        def token(value: Credentials) -> str:
            return next((s.strip() for s in value.cookies.get_secret_value().split(";")
                         if s.strip().startswith("token=")), "")
        if token(credentials) != token(self._credentials):
            await self.update_credentials(credentials)
        else:
            async with self._lock:
                self._credentials = credentials

    async def update_credentials(self, credentials: Credentials) -> None:
        async with self._lock:
            if self._closed:
                raise ClientClosedError("Client is closed")
            self._credentials = credentials
            self.generation += 1
            for socket in list(self._sockets):
                await _close_socket(socket)
            if self._session is not None:
                await self._session.close()
                self._session = None

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            for socket in list(self._sockets):
                await _close_socket(socket)
            if self._session is not None:
                await self._session.close()
                self._session = None


async def _close_socket(socket) -> None:
    if not socket.closed:
        try:
            await asyncio.wait_for(socket.close(), 5)
        finally:
            if not socket.closed:
                socket.terminate()


async def _receive(socket) -> dict:
    raw, _ = await socket.recv()
    frame = json.loads(raw, parse_float=Decimal)
    if not isinstance(frame, dict) or not isinstance(frame.get("type"), str):
        raise ProtocolError("Invalid WebSocket frame")
    return frame


async def _incoming(socket) -> AsyncGenerator[dict, None]:
    """Keep one read in flight across heartbeat ticks, including fragmented frames."""
    deadline = time.monotonic() + 25
    awaiting_pong = False
    pending = asyncio.create_task(_receive(socket))
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if awaiting_pong:
                    raise ProtocolError("WebSocket heartbeat timed out")
                await asyncio.wait_for(socket.send_json({"type": "ping"}), 10)
                _log.debug("WebSocket ping sent")
                awaiting_pong = True
                deadline = time.monotonic() + 10
                continue
            done, _ = await asyncio.wait({pending}, timeout=remaining)
            if not done:
                continue
            frame = pending.result()
            pending = asyncio.create_task(_receive(socket))
            if frame["type"] == "ping":
                await asyncio.wait_for(socket.send_json({"type": "pong"}), 10)
            elif frame["type"] == "pong":
                _log.debug("WebSocket pong received")
                awaiting_pong = False
                deadline = time.monotonic() + 25
            else:
                yield frame
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
