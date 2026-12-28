import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from vexel.automation import Engine
from vexel.bridge import Failure
from vexel.store import Store

PAID = {
    "id": "order",
    "status": "PAID",
    "direction": "OUT",
    "hasProblem": False,
    "item": {"id": "book", "name": "Книга", "user": {"id": "seller"}},
    "chat": {"id": "chat"},
}


class Payment(unittest.IsolatedAsyncioTestCase):
    async def test_error_does_not_hide_payment_or_skip_plugin(self):
        db = Store(":memory:", 1, "seller")
        self.addCleanup(db.db.close)
        db.set("delivery", True)
        db.set("products", {"book": "{product}"})
        db.put("book", ["private-content"])
        db.set("plugins_on", True)
        db.set("plugins", {"demo": True})
        order = []

        async def call(op, **kwargs):
            order.append(op)
            if op == "deliver":
                raise Failure("network")
            if op == "deal":
                return PAID

        async def notify(topic, *args):
            order.append(topic)

        sink = AsyncMock(side_effect=notify)
        forum = SimpleNamespace(enabled=True, order_event=AsyncMock())
        engine = Engine(db, SimpleNamespace(call=call, account="seller"), sink, forum)
        plugin = SimpleNamespace(on_event=AsyncMock())
        engine.plugins["demo"] = plugin
        with patch("vexel.automation.local_plugins", return_value={"demo": None}):
            await engine.handle_frame(
                {"event": {"DealPaid": PAID}, "key": "paid:order"}
            )
        self.assertEqual(order, ["deals", "deal", "deliver", "error", "defer"])
        self.assertNotIn("private-content", repr(sink.await_args_list))
        self.assertEqual(sink.await_args.args[-1], ("deal", "order"))
        self.assertIn("связ", repr(sink.await_args).lower())
        self.assertEqual(db.pending_count(), 1)
        plugin.on_event.assert_awaited_once()
        forum.order_event.assert_awaited_once()
