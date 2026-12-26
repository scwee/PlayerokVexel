"""Offline contracts for the public clients, pagination and event consumers."""
import asyncio
import hashlib
import unittest

from playerokapi import (
    AsyncPlayerok,
    AsyncPlayerokClient,
    Playerok,
    SQLiteCheckpointStore,
)
from playerokapi import models as m
from playerokapi.core.errors import (
    AuthenticationError,
    PermissionDeniedError,
    ProtocolError,
    TransportError,
    UnknownMutationResultError,
)
from playerokapi.core.middleware import LocalRateLimiter
from playerokapi.core.transport import Response, encode_json
from playerokapi.eventstream import EventStream


def data(**fields):
    return Response(200, {"data": fields}, {})


def page(*nodes, cursor=None):
    return {
        "edges": [{"node": node} for node in nodes],
        "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor},
    }


class ScriptedTransport:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []
        self.closed = False

    async def send(self, operation, payload, *, use_get, timeout, uploads=None):
        self.calls.append((operation.name, payload["variables"], use_get))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response

    async def close(self):
        self.closed = True


class ClientTest(unittest.IsolatedAsyncioTestCase):
    def client(self, *responses, attempts=1):
        self.transport = ScriptedTransport(*responses)
        client = AsyncPlayerokClient(transport=self.transport, attempts=attempts, limiter=LocalRateLimiter(0))
        self.addAsyncCleanup(client.close)
        return client

    async def test_accounts_aliases_and_explicit_null(self):
        raw = page({"id": "a", "participants": None}, None, cursor="next")
        raw["edges"].extend([None, {}])
        raw["totalCount"] = 7
        client = self.client(data(viewer={"id": "u"}), data(chats=raw), data(chats=page()),
                             data(deals=page()), data(chats=page()))
        result = await client.chats.list(filter=m.ChatFilter(bookmarked=False))
        self.assertIs(type(result), m.Page[m.Chat])
        self.assertEqual(result.items, [m.Chat(id="a")])
        self.assertEqual((result.total_count, result.end_cursor, result.has_next_page), (7, "next", True))
        await client.chats.list(filter=m.ChatFilter(user_id=None))
        await client.deals.list()
        await client.chats.search()
        calls = self.transport.calls
        self.assertEqual([name for name, _, _ in calls], ["viewer", "userChats", "userChats", "deals", "chats"])
        self.assertEqual(calls[1][1], {"filter": {"bookmarked": False, "userId": "u"}, "pagination": {"first": 20}})
        self.assertEqual([v["filter"] for _, v, _ in calls[2:]], [{"userId": None}, {"userId": "u"}, {}])

    async def test_limits_and_filter_validation_before_requests(self):
        client = self.client()
        self.assertEqual([x async for x in client.items.iter(limit=0)], [])
        with self.assertRaisesRegex(TypeError, "Expected DealFilter"):
            await client.deals.list(filter=m.ItemFilter())
        for kwargs in ({"limit": True}, {"limit": -1}, {"page_size": 0}, {"page_size": 101}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                await anext(client.items.iter(**kwargs))
        self.assertEqual(self.transport.calls, [])

    async def test_template_default_and_override(self):
        client = self.client(*(data(messageTemplates=page()) for _ in range(3)))
        for chosen in (None, m.TemplateFilter(), m.TemplateFilter(type="OTHER")):
            await client.deals.message_templates.list(filter=chosen)
        self.assertEqual([v["filter"]["type"] for _, v, _ in self.transport.calls],
                         ["ACTIVE_DEAL_PROBLEM", "ACTIVE_DEAL_PROBLEM", "OTHER"])

    async def test_page_protocol_errors(self):
        for raw in (None, {}, {"edges": {}}, page({}), page(7), {"edges": [], "pageInfo": None}):
            with self.subTest(raw=raw), self.assertRaises(ProtocolError) as raised:
                await self.client(data(items=raw)).items.list()
            self.assertEqual(raised.exception.operation, "items")
            self.assertEqual(str(raised.exception), "Expected a connection object" if raw is None
                             else "Invalid paginated response")

    async def test_repeated_cursor(self):
        response = data(items=page(cursor="same"))
        client = self.client(response, response)
        with self.assertRaisesRegex(ProtocolError, "cursor did not advance"):
            await anext(client.items.iter())
        self.assertEqual(len(self.transport.calls), 2)

    async def test_empty_page_advances_and_missing_cursor_stops(self):
        client = self.client(data(items=page(None, cursor="a")), data(items=page({"id": "i"}, cursor="")))
        rows = client.items.iter(page_size=1)
        self.assertEqual((await anext(rows)).id, "i")
        with self.assertRaises(ProtocolError) as error:
            await anext(rows)
        self.assertEqual(error.exception.operation, "items")
        self.assertEqual([v["pagination"] for _, v, _ in self.transport.calls],
                         [{"first": 1}, {"first": 1, "after": "a"}])

    async def test_explicit_owner_and_mine(self):
        client = self.client(data(deals=page()), data(viewer={"id": "me"}), data(items=page()))
        await client.deals.list(filter=m.DealFilter(user_id="other"))
        selected = m.ItemFilter(user_id="other", with_official=False, category_id=None)
        await client.items.mine(filter=selected)
        self.assertEqual(selected.user_id, "other")
        self.assertEqual([v.get("filter") for _, v, _ in self.transport.calls],
                         [{"userId": "other"}, None, {"userId": "me", "withOfficial": False, "categoryId": None}])

    async def test_session_and_permission_errors(self):
        for status, expected in ((401, AuthenticationError), (403, PermissionDeniedError)):
            with self.subTest(status=status), self.assertRaises(expected):
                await self.client(Response(status, {}, {})).items.list()
            self.assertEqual(len(self.transport.calls), 1)

    async def test_query_retry_and_persisted_query_fallback(self):
        miss = {"errors": [{"extensions": {"code": "PERSISTED_QUERY_NOT_FOUND"}}]}
        client = self.client(Response(200, miss, {}), Response(503, {}, {"retry-after": "0"}),
                             data(items=page()), attempts=2)
        self.assertEqual((await client.items.list()).items, [])
        self.assertEqual([get for _, _, get in self.transport.calls], [True, False, False])

    async def test_mutation_never_replayed(self):
        for outcome in (OSError(), Response(503, {}, {}),
                        Response(200, {"data": {"removeItem": None}, "errors": [{}]}, {})):
            client = self.client(outcome, attempts=3)
            with self.subTest(outcome=outcome), self.assertRaises(UnknownMutationResultError):
                await client.items.remove("a")
            self.assertEqual(len(self.transport.calls), 1)


class SyncClientTest(unittest.TestCase):
    def test_my_items_stops_at_limit(self):
        transport = ScriptedTransport(data(viewer={"id": "u"}),
                                      data(items=page({"id": "1"}, cursor="c")),
                                      data(items=page({"id": "2"}, cursor="more")))
        with Playerok(transport=transport) as api:
            self.assertEqual([x.id for x in api.active_items(limit=2)], ["1", "2"])
        self.assertTrue(transport.closed)
        self.assertEqual([name for name, _, _ in transport.calls], ["viewer", "items", "items"])
        self.assertEqual(transport.calls[-1][1], {"pagination": {"first": 2, "after": "c"},
                                                  "filter": {"userId": "u", "status": ["APPROVED"]},
                                                  "showForbiddenImage": True})


class SnapshotTest(unittest.IsolatedAsyncioTestCase):
    def stream(self, *responses, reviews=False, limit=10):
        self.transport = ScriptedTransport(data(viewer={"id": "u"}), *responses)
        client = AsyncPlayerokClient(transport=self.transport, limiter=LocalRateLimiter(0), attempts=1)
        self.addAsyncCleanup(client.close)
        return EventStream(client, include_reviews=reviews, snapshot_limit=limit)

    async def test_default_poll_interval_and_early_wakeup(self):
        stream = self.stream(data(deals=page()), data(chats=page()),
                             data(deals=page()), data(chats=page({"id": "c"})))
        self.assertEqual(stream._interval, 25)
        source = stream.listen()
        try:
            self.assertEqual((await asyncio.wait_for(anext(source), 5)).kind, "stream.ready")
            stream._wake.set()
            self.assertEqual((await asyncio.wait_for(anext(source), 5)).kind, "chat.created")
        finally:
            await source.aclose()

    async def test_baseline_changes_and_repeated_snapshot(self):
        deal = {"id": "d", "status": "PAID", "hasProblem": True}
        chat = {"id": "c", "lastMessage": {"id": "new"}, "unreadMessagesCounter": 2}
        changed = [data(deals=page(deal)), data(chats=page(chat))]
        stream = self.stream(data(deals=page({"id": "d", "status": "PENDING"})),
                             data(chats=page({"id": "c", "lastMessage": {"id": "old"}})),
                             *changed, data(chatMessages=page({"id": "new"}, {"id": "mid"}, {"id": "old"})),
                             *changed)
        baseline, events = await stream._snapshot("u", {})
        self.assertEqual(events, [])
        self.assertEqual(baseline, {"initialized": True, "deals": {"d": {"status": "PENDING", "hasProblem": None}},
                                    "chats": {"c": {"last": "old", "unread": None}}})
        current, events = await stream._snapshot("u", baseline)
        self.assertEqual([e.kind for e in events], ["deal.updated", "deal.paid", "deal.problem",
                                                    "chat.updated", "chat.message", "chat.message"])
        self.assertEqual([e.entity_id for e in events[-2:]], ["mid", "new"])
        self.assertEqual(events[-1].payload["chatId"], "c")
        self.assertEqual(events[0].payload, m.Deal(**deal).model_dump(mode="json", by_alias=True))
        self.assertEqual(events[1].key, hashlib.sha256(encode_json(["u", "deal.paid", "d", None]).encode()).hexdigest())
        self.assertEqual(await stream._snapshot("u", current), (current, []))
        self.assertEqual([x[0] for x in self.transport.calls],
                         ["viewer", "deals", "userChats", "deals", "userChats", "chatMessages", "deals", "userChats"])

    async def test_missing_message_boundary_and_status_change(self):
        stream = self.stream(data(deals=page({"id": "d", "status": "SENT"}, {"id": "other"})),
                             data(chats=page({"id": "c", "lastMessage": {"id": "m"}}, {"id": "new"})),
                             data(chatMessages=page({"id": "m"})))
        _, events = await stream._snapshot("u", {"initialized": True, "deals": {"d": {"status": "PAID"}},
                                                 "chats": {"c": {"last": "gone"}}})
        self.assertEqual([e.kind for e in events], ["deal.updated", "deal.status_changed", "deal.created",
                                                    "chat.updated", "stream.gap", "chat.message", "chat.created"])
        self.assertEqual(events[4].payload, {"reason": "message boundary unavailable"})

    async def test_reviews_baseline_failure_and_recovery(self):
        required = [data(deals=page()), data(chats=page())]
        denied = Response(403, {}, {})
        stream = self.stream(*required, denied, *required, data(testimonials=page({"id": "r"})),
                             *required, denied, *required, data(testimonials=page({"id": "r", "rating": 5},
                                                                                 {"id": "s"})), reviews=True)
        first, errors = await stream._snapshot("u", {})
        self.assertNotIn("reviews", first)
        self.assertEqual(errors[0].payload, {"source": "reviews", "error": "PermissionDeniedError"})
        good, events = await stream._snapshot("u", first)
        self.assertEqual(events, [])
        retained, errors = await stream._snapshot("u", good)
        self.assertEqual(retained["reviews"], good["reviews"])
        self.assertEqual([(e.source, e.kind) for e in errors], [("system", "stream.error")])
        _, events = await stream._snapshot("u", retained)
        self.assertEqual([e.kind for e in events], ["review.updated", "review.created"])

    async def test_snapshot_limits(self):
        too_many = page({"id": "1"}, {"id": "2"})
        for responses in ([data(deals=too_many)], [data(deals=page()), data(chats=too_many)]):
            with self.assertRaisesRegex(ProtocolError, "checkpoint retained"):
                await self.stream(*responses, limit=1)._snapshot("u", {})
        stream = self.stream(data(deals=page()), data(chats=page()), data(testimonials=too_many),
                             reviews=True, limit=1)
        result, errors = await stream._snapshot("u", {})
        self.assertNotIn("reviews", result)
        self.assertEqual(errors[0].payload["error"], "ProtocolError")

    async def test_required_source_failure(self):
        stream = self.stream(data(deals=page()), OSError())
        with self.assertRaises(TransportError):
            await stream._snapshot("u", {})

    async def test_problem_change_and_unknown_status_have_stable_keys(self):
        deal = {"id": "d", "status": "PAID", "hasProblem": True}
        stream = self.stream(data(deals=page(deal)), data(chats=page()),
                             data(deals=page({**deal, "status": "FUTURE"})), data(chats=page()))
        previous = {"initialized": True, "deals": {"d": {"status": "PAID", "hasProblem": False}}}
        checkpoint, events = await stream._snapshot("u", previous)
        self.assertEqual([e.kind for e in events], ["deal.updated", "deal.problem"])
        self.assertFalse(previous["deals"]["d"]["hasProblem"])
        current, events = await stream._snapshot("u", checkpoint)
        status = {"raw": "FUTURE"}
        self.assertEqual(current["deals"]["d"], {"status": status, "hasProblem": True})
        self.assertEqual([e.kind for e in events], ["deal.updated", "deal.status_changed"])
        for event, version in zip(events, [current["deals"]["d"], status]):
            expected = hashlib.sha256(encode_json(["u", event.kind, "d", version]).encode()).hexdigest()
            self.assertEqual(event.key, expected)

    async def test_unread_only_and_new_chat_at_limit(self):
        chats = page({"id": "c", "lastMessage": {"id": "old"}, "unreadMessagesCounter": 1},
                     {"id": "n", "lastMessage": {"id": "2"}})
        stream = self.stream(data(deals=page()), data(chats=chats),
                             data(chatMessages=page({"id": "2"}, {"id": "1"}, cursor="more")), limit=2)
        previous = {"initialized": True, "chats": {"c": {"last": "old", "unread": 0}}}
        _, events = await stream._snapshot("u", previous)
        self.assertEqual([(e.kind, e.entity_id) for e in events],
                         [("chat.updated", "c"), ("chat.created", "n"), ("chat.message", "1"), ("chat.message", "2")])
        self.assertEqual([v["filter"] for name, v, _ in self.transport.calls if name == "chatMessages"],
                         [{"chatId": "n"}])

    async def test_message_failure_retains_checkpoint_and_outbox(self):
        store = SQLiteCheckpointStore(":memory:")
        self.addCleanup(store.close)
        previous = {"initialized": True, "deals": {}, "chats": {}}
        await store.commit("u", previous, [])
        transport = ScriptedTransport(data(viewer={"id": "u"}), data(deals=page({"id": "d"})),
                                      data(chats=page({"id": "c", "lastMessage": {"id": "m"}})), OSError())
        async with AsyncPlayerokClient(transport=transport, attempts=1, limiter=LocalRateLimiter(0),
                                       checkpoint_store=store) as client:
            source = client.events.listen()
            try:
                error = await asyncio.wait_for(anext(source), 5)
                self.assertEqual((error.kind, error.payload), ("stream.error", {"error": "TransportError"}))
                self.assertEqual(await store.load("u"), previous)
                self.assertEqual(store.pending("u"), [])
            finally:
                await source.aclose()

    async def test_poll_commit_before_delivery_and_duplicate_claim(self):
        store = SQLiteCheckpointStore(":memory:")
        self.addCleanup(store.close)
        await store.commit("u", {"initialized": True}, [])
        transport = ScriptedTransport(data(viewer={"id": "u"}), data(deals=page()), data(chats=page({"id": "c"})))
        async with AsyncPlayerok(transport=transport, checkpoint_store=store) as api:
            seen = []

            @api.on_chat()
            async def handle(chat):
                seen.append(chat.id)

            source = api.events.listen()
            try:
                event = await asyncio.wait_for(anext(source), 5)
                self.assertEqual(event.kind, "chat.created")
                self.assertIn("c", (await store.load("u"))["chats"])
                self.assertEqual(store.pending("u"), [event])
                await api._process(event)
                await api._process(event)
                self.assertEqual(seen, ["c"])
                self.assertEqual(store.pending("u"), [])
                self.assertEqual((await asyncio.wait_for(anext(source), 5)).kind, "stream.ready")
            finally:
                await source.aclose()
