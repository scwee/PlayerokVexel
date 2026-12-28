import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from vexel.automation import Engine
from vexel.bridge import Failure
from vexel.store import Store


class RaiseBackoff(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = Store(":memory:", 1, "seller")
        self.addCleanup(self.db.db.close)
        self.db.set("raise", True)
        self.db.set("budget", 100)
        self.db.set(
            "priorities",
            {
                key: {"id": "basic", "minutes": 5, "max": 100, "next": 0}
                for key in ("first", "second")
            },
        )
        self.call = AsyncMock()
        self.api = SimpleNamespace(call=self.call)
        self.notify = AsyncMock()
        self.engine = Engine(self.db, self.api, self.notify)
        self.engine.ready = True

    async def test_one_outage_across_lots_persists_until_success(self):
        self.call.side_effect = Failure("network")
        with patch("vexel.automation.time.time", return_value=1000) as now:
            await self.engine.raise_lots()
            self.assertEqual(self.call.await_count, 1)
            engine = Engine(self.db, self.api, self.notify)
            engine.ready = True
            now.return_value = 1060
            await engine.raise_lots()
            self.assertEqual(self.call.await_count, 1)
            now.return_value = 1120
            await engine.raise_lots()
            now.return_value = 1240
            await engine.raise_lots()
            self.assertEqual(self.call.await_count, 2)
            self.assertEqual(self.notify.await_count, 1)
            self.call.side_effect = None
            self.call.return_value = {"status": "SOLD"}
            now.return_value = 1360
            await engine.raise_lots()
            self.assertEqual(self.notify.await_count, 2)
            self.assertIn("восстановлена", self.notify.await_args.args[1])
            self.assertEqual(self.db.spent(), 0)

    async def test_ambiguous_raise_stays_blocked_after_cooldown(self):
        self.db.update("priorities", "second", None)

        async def rpc(op, **kwargs):
            if op == "item":
                return {"status": "APPROVED"}
            if op == "priorities":
                return [{"id": "basic", "price": "1"}]
            raise Failure("unknown")

        self.call.side_effect = rpc
        with patch("vexel.automation.time.time", return_value=1000) as now:
            await self.engine.raise_lots()
            now.return_value = 10000
            await self.engine.raise_lots()
        self.assertEqual(self.call.await_count, 3)
        self.assertTrue(self.db.blocked("raise", "first"))
