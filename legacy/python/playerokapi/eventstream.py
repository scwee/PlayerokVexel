"""Bounded event stream with explicit gaps and pluggable durable checkpoints."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import aclosing
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Literal, Protocol, TypeVar

from pydantic import Field, JsonValue

from .core.errors import (
    AuthenticationError,
    PermissionDeniedError,
    PlayerokError,
    ProtocolError,
)
from .core.transport import Operation, SubscriptionFrame, encode_json
from .graphql.registry import OPERATIONS
from .models import Chat, Item, MessageFilter, Model, User

if TYPE_CHECKING:
    from .client import AsyncPlayerokClient


_Row_co = TypeVar("_Row_co", covariant=True)
_log = logging.getLogger(__name__)
_CHAT_SYNC_INTERVAL = 300
_SYNC_COALESCE_WINDOW = 3


class _SnapshotSource(Protocol[_Row_co]):
    def iter(self, *, limit: int) -> AsyncIterator[_Row_co]: ...


class Event(Model):
    key: str
    account_id: str
    kind: str
    entity_id: str | None = None
    detected_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    source: Literal["poll", "ws", "system"] = "poll"
    payload: dict[str, JsonValue] = Field(default_factory=dict, repr=False)


class CheckpointStore(Protocol):
    async def load(self, account_id: str) -> dict[str, JsonValue]: ...
    async def commit(self, account_id: str, checkpoint: dict[str, JsonValue], events: list[Event]) -> None: ...


class MemoryCheckpointStore:
    def __init__(self):
        self._values: dict[str, dict[str, JsonValue]] = {}

    async def load(self, account_id: str) -> dict[str, JsonValue]:
        return self._values.get(account_id, {})

    async def commit(self, account_id: str, checkpoint: dict[str, JsonValue], events: list[Event]) -> None:
        self._values[account_id] = checkpoint


class EventStream:
    def __init__(self, client: AsyncPlayerokClient, *, capacity: int = 256,
                 poll_interval: float = 25, store: CheckpointStore | None = None,
                 snapshot_limit: int = 5000, include_reviews: bool = False,
                 mark_read_on_start: bool = False):
        if capacity < 2 or poll_interval <= 0 or snapshot_limit < 1:
            raise ValueError("Invalid event stream configuration")
        self._client = client
        self.include_reviews = include_reviews
        self.mark_read_on_start = mark_read_on_start
        self._capacity, self._interval, self._limit = capacity, poll_interval, snapshot_limit
        self._store = store or MemoryCheckpointStore()
        self._active = False
        self._ready_emitted = False
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._inbox: deque[SubscriptionFrame] = deque()
        self._connected = self._chat_push = False
        self._overflow = self._resync = False
        self._last_full_sync: float | None = None
        self._tasks: list[asyncio.Task] = []
        self._queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=capacity)
        self.last_success_at: float | None = None

    @property
    def websocket_connected(self) -> bool:
        """The server acknowledged the socket. Individual subscriptions can still fail."""
        return self._connected

    async def listen(self) -> AsyncIterator[Event]:
        if self._active:
            raise RuntimeError("One consumer per event stream is supported")
        self._active = True
        self._ready_emitted = False
        self._stop.clear()
        self._wake.clear()
        self._inbox.clear()
        self._last_full_sync = None
        self.last_success_at = None
        self._overflow = self._resync = False
        self._connected = self._chat_push = False
        try:
            account_id = await self._client.account_id()
            transport = self._client._executor.transport
            subscriptions = self._subscriptions(account_id)
            if callable(getattr(transport, "subscribe_many", None)):
                self._tasks.append(asyncio.create_task(self._ws(subscriptions)))
            elif callable(getattr(transport, "subscribe", None)):
                for operation, variables in subscriptions:
                    self._tasks.append(asyncio.create_task(self._legacy_ws(operation, variables)))
            self._tasks.append(asyncio.create_task(self._poll(account_id)))
            while not self._stop.is_set():
                try:
                    event = await asyncio.wait_for(self._queue.get(), 0.5)
                except asyncio.TimeoutError:
                    continue
                if event.account_id == account_id:
                    yield event
        finally:
            await self.stop()
            self._active = False

    async def stop(self) -> None:
        self._stop.set()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self._inbox.clear()

    def _event(self, account_id: str, kind: str, entity_id: str | None = None,
               payload: dict | None = None, *, version: object = None,
               source: Literal["poll", "ws", "system"] = "poll") -> Event:
        key = hashlib.sha256(encode_json([account_id, kind, entity_id, version]).encode()).hexdigest()
        return Event(key=key, account_id=account_id, kind=kind, entity_id=entity_id,
                     payload=payload or {}, source=source)

    async def _emit(self, event: Event) -> None:
        # Blocking put provides backpressure; no unbounded background buffer.
        await self._queue.put(event)

    def _subscriptions(self, account_id: str) -> list[tuple[Operation, dict[str, object]]]:
        result = []
        for name in ("chatUpdated", "chatMarkedAsRead", "chatCreated", "itemUpdated", "itemCreated", "userUpdated"):
            values: dict[str, object] = (
                {"userId": account_id} if name == "userUpdated" else {"filter": {"userId": account_id}}
            )
            if "showForbiddenImage" in OPERATIONS[name].variables:
                values["showForbiddenImage"] = True
            result.append((OPERATIONS[name], values))
        return result

    def _request_sync(self) -> None:
        self._chat_push = False
        self._resync = True
        self._wake.set()

    def _enqueue_frame(self, frame: SubscriptionFrame) -> None:
        # Never block the socket reader behind a slow consumer or an HTTP fetch.
        if len(self._inbox) >= self._capacity:
            self._inbox.clear()
            self._overflow = True
            self._request_sync()
        self._inbox.append(frame)
        self._wake.set()

    async def _ws(self, subscriptions: list[tuple[Operation, dict[str, object]]]) -> None:
        subscribe = getattr(self._client._executor.transport, "subscribe_many")
        failures = 0
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                async with aclosing(subscribe(subscriptions)) as frames:
                    async for frame in frames:
                        if frame.kind == "connected":
                            self._connected = True
                            # A timer tick during reconnect may already have fetched both
                            # lists. Keep the next short chat check in that case.
                            if (self._last_full_sync is not None
                                    and time.monotonic() - self._last_full_sync >= _SYNC_COALESCE_WINDOW):
                                self._request_sync()
                        else:
                            if frame.kind != "next" and frame.operation.startswith("chat"):
                                self._chat_push = False
                            self._enqueue_frame(frame)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _log.debug("WebSocket interrupted (%s), using HTTP", type(exc).__name__)
            finally:
                self._connected = self._chat_push = False
            if self._stop.is_set():
                return
            if time.monotonic() - started > 35:
                failures = 0
            failures += 1
            await asyncio.sleep(min(2 ** min(failures - 1, 5), 30) + random.uniform(0, 0.5))

    async def _legacy_ws(self, operation: Operation, values: dict[str, object]) -> None:
        """Keep supporting injected transports exposing only the original subscribe API."""
        subscribe = getattr(self._client._executor.transport, "subscribe")
        failures = 0
        while not self._stop.is_set():
            try:
                async for payload in subscribe(operation, values):
                    failures = 0
                    self._enqueue_frame(SubscriptionFrame("next", operation.name, payload))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _log.debug("Subscription interrupted (%s), using HTTP", type(exc).__name__)
            failures += 1
            await asyncio.sleep(min(2 ** min(failures, 5), 30))

    async def _poll(self, account_id: str) -> None:
        """Single writer for both sources. Push traffic must not postpone the deals poll."""
        checkpoint = await self._store.load(account_id)
        transport = self._client._executor.transport
        generation = getattr(transport, "generation", None)
        mark_pending = self.mark_read_on_start
        next_poll = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            scheduled = self._resync or now >= next_poll
            try:
                if self._overflow:
                    self._overflow = False
                    await self._emit(self._event(account_id, "stream.gap", source="system",
                                                 payload={"reason": "websocket buffer full"}, version=time.time_ns()))
                if scheduled:
                    check_chats = (self._resync or not self._chat_push or self._last_full_sync is None
                                   or now - self._last_full_sync >= _CHAT_SYNC_INTERVAL)
                    self._resync = False
                    updated, events = await self._snapshot(account_id, checkpoint, check_chats=check_chats)
                elif self._inbox:
                    frame = self._inbox.popleft()
                    change = await self._push(account_id, checkpoint, frame)
                    if change is None:
                        continue
                    updated, events = change
                else:
                    self._wake.clear()
                    try:
                        await asyncio.wait_for(self._wake.wait(), max(0, next_poll - now))
                        if not self._inbox:
                            self._resync = True
                    except asyncio.TimeoutError:
                        pass
                    continue

                # RotatingAuth may replace credentials inside Executor without going
                # through the client's cached account_id().
                current_generation = getattr(transport, "generation", None)
                if current_generation != generation:
                    if (await self._client.profile.get()).id != account_id:
                        raise AuthenticationError("Account changed during event stream")
                    generation = current_generation
                    self._inbox.clear()
                    self._request_sync()
                    continue
                if await self._client.account_id() != account_id:
                    raise AuthenticationError("Account changed during event stream")
                events = self._deduplicate(checkpoint, updated, events)
                if len(events) > self._capacity or self._queue.full():
                    await self._emit(self._event(account_id, "stream.backpressure", source="system",
                                                 version=time.time_ns()))
                await self._store.commit(account_id, updated, events)
                checkpoint = updated
                if scheduled:
                    self.last_success_at = time.monotonic()
                    next_poll = self.last_success_at + self._interval
                    if check_chats:
                        self._last_full_sync = self.last_success_at
                for event in events:
                    await self._emit(event)
                if not self._ready_emitted:
                    if mark_pending:
                        # The full chat list is committed. Never replay a partial pass
                        # on an HTTP retry or a WebSocket reconnect.
                        mark_pending = False
                        await self._mark_startup_chats(account_id, checkpoint["chats"], generation)
                    self._ready_emitted = True
                    await self._emit(self._event(account_id, "stream.ready", source="system",
                                                 version=time.time_ns()))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self._emit(self._event(account_id, "stream.error", payload={"error": type(exc).__name__},
                                              source="system", version=time.time_ns()))
                self._chat_push = False
                self._resync = True
                if scheduled:
                    await asyncio.sleep(self._interval)

    async def _mark_startup_chats(self, account_id: str, chats: dict, generation: int | None) -> None:
        transport = self._client._executor.transport
        for chat_id, state in chats.items():
            if (state.get("unread") or 0) <= 0:
                continue
            try:
                if (await self._client.account_id() != account_id
                        or getattr(transport, "generation", None) != generation):
                    raise AuthenticationError("Session changed during startup")
                receipt = await self._client.chats.mark_read(chat_id)
                if receipt.id != chat_id:
                    raise ProtocolError("Unexpected chat acknowledgement", operation="markChatAsRead")
            except PlayerokError as exc:
                await self._emit(self._event(
                    account_id, "stream.error", chat_id, source="system", version=time.time_ns(),
                    payload={"operation": "markChatAsRead", "error": type(exc).__name__},
                ))
                # An individual chat may be inaccessible. Stop on session failure,
                # rate limits or an unconfirmed mutation instead of retrying it.
                if not isinstance(exc, PermissionDeniedError):
                    return

    def _deduplicate(self, previous: dict, updated: dict, events: list[Event]) -> list[Event]:
        # Acknowledging an outbox entry deletes it. Keep a bounded replay window for
        # immutable event identities, but allow a status/counter to change back.
        if "wsVersions" in previous:
            updated.setdefault("wsVersions", previous["wsVersions"])
        seen = dict.fromkeys(previous.get("recent", ()))
        result = []
        for event in events:
            if event.kind in {"chat.message", "chat.created", "deal.paid", "item.created"}:
                if event.key in seen:
                    continue
                seen[event.key] = None
            result.append(event)
        if seen:
            updated["recent"] = list(seen)[-self._limit:]
        return result

    async def _push(self, account_id: str, previous: dict,
                    frame: SubscriptionFrame) -> tuple[dict, list[Event]] | None:
        name = frame.operation
        if frame.kind != "next":
            await self._emit(self._event(account_id, "stream.error", source="system",
                                         payload={"source": "ws", "operation": name, "error": frame.kind},
                                         version=time.time_ns()))
            if name.startswith("chat"):
                self._request_sync()
            return None
        data = frame.payload.get("data")
        raw = data.get(name) if isinstance(data, dict) else None
        if not isinstance(raw, dict):
            if name.startswith("chat"):
                self._request_sync()
            return None
        if name.startswith("chat"):
            return await self._push_chat(account_id, previous, name, raw)

        entity: User | Item
        if name == "userUpdated":
            entity = User.model_validate(raw)
            if entity.id != account_id:
                return None
            kind = "user.updated"
        else:
            item = Item.model_validate(raw)
            if not item.user or item.user.id != account_id:
                return None
            entity = item
            kind = "item.created" if name == "itemCreated" else "item.updated"
        wire = entity.model_dump(mode="json", by_alias=True, exclude_unset=True)
        version = hashlib.sha256(encode_json(wire).encode()).hexdigest() if kind != "item.created" else None
        event = self._event(account_id, kind, entity.id, wire, version=version, source="ws")
        versions = dict(previous.get("wsVersions", {}))
        key = f"{kind}:{entity.id}"
        if versions.get(key) == event.key:
            return None
        if len(versions) >= self._limit and key not in versions:
            versions.pop(next(iter(versions)))
        versions[key] = event.key
        return {**previous, "wsVersions": versions}, [event]

    async def _push_chat(self, account_id: str, previous: dict, name: str,
                         raw: dict) -> tuple[dict, list[Event]] | None:
        chat = Chat.model_validate(raw)
        chats = previous["chats"]
        prior = chats.get(chat.id)
        if prior is None and (name != "chatCreated" or len(chats) >= self._limit):
            # A partial update cannot establish the initial state of an unknown chat.
            self._request_sync()
            return None
        if name == "chatCreated" and prior is not None:
            return None
        if name != "chatCreated" and ("lastMessage" not in raw or "unreadMessagesCounter" not in raw):
            self._request_sync()
            return None
        boundary = prior.get("last") if prior else None
        last = chat.last_message.id if chat.last_message else None
        state = {"last": last, "unread": chat.unread_messages_counter}
        if prior == state:
            return None

        messages: list[Event] = []
        if last != boundary:
            if not last:
                self._request_sync()
                return None
            # The subscription only contains the last message. Read up to the
            # committed boundary so a burst is delivered in chronological order.
            messages = await self._message_events(account_id, chat.id, boundary, last)
            if not messages or messages[0].kind == "stream.gap" or messages[-1].entity_id != last:
                self._request_sync()
                return None

        updated = {**previous, "chats": {**chats, chat.id: state}}
        events: list[Event] = []
        if any(message.payload.get("deal") for message in messages):
            # A message can refer to a deal, but it never proves payment. Preserve
            # the existing order: confirmed deal transitions precede chat messages.
            updated["deals"] = await self._deal_snapshot(account_id, previous, events)
        kind = "chat.created" if prior is None else "chat.updated"
        wire = chat.model_dump(mode="json", by_alias=True, exclude_unset=True)
        events.append(self._event(account_id, kind, chat.id, wire, version=state, source="ws"))
        events.extend(messages)
        if name == "chatUpdated" and self._connected and not self._resync:
            self._chat_push = True
        elif name == "chatCreated" and "lastMessage" not in raw:
            self._chat_push = False
        return updated, events

    async def _snapshot(self, account_id: str, previous: dict, *,
                        check_chats: bool = True) -> tuple[dict, list[Event]]:
        events: list[Event] = []
        current: dict = {}
        current["deals"] = await self._deal_snapshot(account_id, previous, events)
        if check_chats:
            current["chats"] = await self._chat_snapshot(account_id, previous, events)
        else:
            current["chats"] = previous["chats"]
        if self.include_reviews:
            reviews = await self._review_snapshot(account_id, previous, events)
            if reviews is not None or "reviews" in previous:
                current["reviews"] = reviews
        current["initialized"] = True
        return current, events

    async def _snapshot_rows(self, source: _SnapshotSource[_Row_co], *,
                             overflow: str = "Snapshot exceeds configured limit; checkpoint retained") -> list[_Row_co]:
        # Read one extra row to distinguish an exact fit from a truncated snapshot.
        values = [row async for row in source.iter(limit=self._limit + 1)]
        if len(values) > self._limit:
            raise ProtocolError(overflow)
        return values

    async def _deal_snapshot(self, account_id: str, previous: dict, events: list[Event]) -> dict:
        deals = await self._snapshot_rows(self._client.deals)
        old = previous.get("deals", {})
        snapshot = {}
        for deal in deals:
            wire = deal.model_dump(mode="json", by_alias=True)
            status = wire.get("status")
            state = {"status": status, "hasProblem": deal.has_problem}
            snapshot[deal.id] = state
            prior = old.get(deal.id)
            if not previous.get("initialized") or prior == state:
                continue

            kind = "deal.created" if prior is None else "deal.updated"
            events.append(self._event(account_id, kind, deal.id, wire, version=state))
            if status == "PAID" and (prior is None or prior.get("status") != "PAID"):
                events.append(self._event(account_id, "deal.paid", deal.id, wire))
            elif prior is not None and prior.get("status") != status:
                events.append(self._event(account_id, "deal.status_changed", deal.id, wire, version=status))
            if deal.has_problem and (prior is None or not prior.get("hasProblem")):
                events.append(self._event(account_id, "deal.problem", deal.id, wire, version=status))
        return snapshot

    async def _chat_snapshot(self, account_id: str, previous: dict, events: list[Event]) -> dict:
        chats = await self._snapshot_rows(self._client.chats)
        old = previous.get("chats", {})
        snapshot = {}
        for chat in chats:
            wire = chat.model_dump(mode="json", by_alias=True)
            last = chat.last_message.id if chat.last_message else None
            state = {"last": last, "unread": chat.unread_messages_counter}
            snapshot[chat.id] = state
            prior = old.get(chat.id)
            if not previous.get("initialized") or prior == state:
                continue

            kind = "chat.created" if prior is None else "chat.updated"
            events.append(self._event(account_id, kind, chat.id, wire, version=state))
            boundary = prior.get("last") if prior else None
            if last and last != boundary:
                events.extend(await self._message_events(account_id, chat.id, boundary, last))
        return snapshot

    async def _message_events(self, account_id: str, chat_id: str, boundary: str | None, last: str) -> list[Event]:
        messages = []
        found = boundary is None
        async for message in self._client.chats.messages.iter(
                filter=MessageFilter(chat_id=chat_id), limit=self._limit):
            if message.id == boundary:
                found = True
                break
            messages.append(message)

        events = []
        if not found:
            events.append(self._event(account_id, "stream.gap", chat_id,
                                      {"reason": "message boundary unavailable"}, version=last))
        for message in reversed(messages):
            payload = message.model_dump(mode="json", by_alias=True)
            payload["chatId"] = chat_id
            events.append(self._event(account_id, "chat.message", message.id, payload))
        return events

    async def _review_snapshot(self, account_id: str, previous: dict, events: list[Event]) -> dict | None:
        try:
            reviews = await self._snapshot_rows(self._client.reviews, overflow="Review snapshot exceeds configured limit")
        except Exception as exc:
            # Only fetch failures are optional. Never seed an empty baseline on failure.
            error = type(exc).__name__
            events.append(self._event(account_id, "stream.error", source="system",
                                      payload={"source": "reviews", "error": error},
                                      version=["reviews", error, int(time.time() // 3600)]))
            return previous.get("reviews")

        old = previous.get("reviews", {})
        initialized = previous.get("initialized") and "reviews" in previous
        snapshot = {}
        for review in reviews:
            wire = review.model_dump(mode="json", by_alias=True)
            version = hashlib.sha256(encode_json(wire).encode()).hexdigest()
            snapshot[review.id] = version
            if initialized and old.get(review.id) != version:
                kind = "review.updated" if review.id in old else "review.created"
                events.append(self._event(account_id, kind, review.id, wire, version=version))
        return snapshot
