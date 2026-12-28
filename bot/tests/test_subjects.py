import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from vexel.panel import Panel
from vexel.store import Store

SALE = {
    "id": "order",
    "status": "PAID",
    "direction": "OUT",
    "hasProblem": False,
    "user": {"id": "buyer", "username": "Alex"},
    "item": {
        "id": "lot",
        "name": "Книга",
        "price": "250",
        "user": {"id": "seller"},
        "description": "private description",
    },
    "chat": {"id": "chat"},
}


class Subjects(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "panel.sqlite"
        self.api = AsyncMock(account="seller")
        self.api.call.return_value = SALE
        self.open_db()

    def open_db(self):
        self.db = Store(self.path, 7, "seller")
        self.addCleanup(self.db.db.close)
        self.panel = Panel(AsyncMock(), 7, self.db, self.api)

    async def test_confirmation_and_reconciliation_after_restart(self):
        view = await self.panel.route("confirm", "sent", "order")
        self.assertIn("Книга", str(view[1]))
        self.assertIn("Alex", str(view[1]))
        self.db.put("lot", ["dummy-stock"])
        self.db.reserve("lot", "order")
        self.db.db.close()
        self.open_db()
        for view in (
            self.panel.journal.detail("delivery:order"),
            await self.panel.route("verify_delivery", "delivery:order", False),
            await self.panel.route("resolve", "paid:order"),
        ):
            self.assertIn("Книга", str(view[1]))
            self.assertIn("Alex", str(view[1]))
            self.assertNotIn("dummy-stock", str(view[1]))
        self.db.reconcile_delivery("delivery:order", delivered=False)
        self.assertIn("Книга", str(self.panel.journal.history()[2]))
        self.assertNotIn("private description", "\n".join(self.db.db.iterdump()))

    async def test_lot_and_chat_names_after_answering_and_browsing(self):
        self.panel.catalog.remember_lots([SALE["item"]])
        self.panel.catalog.remember_lots([{"id": "other", "name": "Другое"}])
        self.panel.replies.remember("chat", "Alex")
        self.db.incoming("chat", "m", "Alex")
        self.db.answered("chat", "m")
        for kind, key in [("reply", "chat"), ("raise", "lot")]:
            self.db.begin(kind, kind, key)
            self.db.finish(kind)
        self.db.db.close()
        self.open_db()
        self.assertIn("Книга", str(self.panel.journal.detail("raise")[1]))
        self.assertIn("Alex", str(self.panel.journal.detail("reply")[1]))
        self.assertIn(
            "Alex", str((await self.panel.route("confirm", "read", "chat"))[1])
        )
