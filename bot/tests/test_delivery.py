import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from vexel.journal import Journal
from vexel.panel import Panel
from vexel.store import Store


class DeliveryReconciliation(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "panel.sqlite"
        self.db = Store(self.path, 7, "seller")
        self.addCleanup(lambda: self.db.db.close())
        self.db.put("book", ["sample-stock-value"])
        self.assertEqual(self.db.reserve("book", "order"), "sample-stock-value")
        self.key = "delivery:order"

    def test_generic_check_cannot_destroy_unconfirmed_stock(self):
        self.db.checked(self.key)
        self.assertEqual(self.db.pending_count(), 1)
        self.assertEqual(
            self.db.db.execute("SELECT content FROM stock").fetchone()[0],
            "sample-stock-value",
        )

    def test_active_and_confirmed_send_cannot_be_restocked(self):
        with self.assertRaises(TimeoutError), self.db.performing(self.key):
            self.assertFalse(self.db.reconcile_delivery(self.key, delivered=False))
            self.db.finish(self.key, "sent")
            raise TimeoutError()
        self.assertFalse(self.db.reconcile_delivery(self.key, delivered=False))
        self.db.checked(self.key)
        self.assertEqual(self.db.pending_count(), 0)
        self.assertEqual(self.db.count("book"), 0)

    async def test_crash_and_manual_return(self):
        self.db.db.close()
        self.db = Store(self.path, 7, "seller")
        api = AsyncMock()
        panel = Panel(AsyncMock(), 7, self.db, api)
        view = panel.journal.detail(self.key)
        actions = {name: action for row in view[2] for name, action in row}
        self.assertIn("Доставлено", actions)
        self.assertIn("Не доставлено", actions)
        confirm = await panel.route(*actions["Не доставлено"])
        self.assertNotIn("sample-stock-value", repr((view, confirm)))
        self.assertEqual(self.db.count("book"), 0)
        action = confirm[2][0][0][1]
        self.assertEqual(action[0], "apply")
        await panel.route(*action)
        self.assertEqual(self.db.pending_count(), 0)
        self.assertEqual(self.db.count("book"), 1)
        self.assertEqual(self.db.history(10, 0)[0]["state"], "returned")
        self.assertIsNone(self.db.reserve("book", "order"))
        self.assertEqual(self.db.reserve("book", "new-order"), "sample-stock-value")
        await panel.route(*action)
        self.assertFalse(self.db.reconcile_delivery(self.key, delivered=True))
        self.assertEqual(self.db.count("book"), 0)
        api.call.assert_not_awaited()

    def test_failed_delivery_confirmed_by_owner_is_erased_once(self):
        with self.assertRaises(TimeoutError), self.db.performing(self.key):
            raise TimeoutError()
        self.assertEqual(self.db.action(self.key)["state"], "check")
        self.assertTrue(self.db.reconcile_delivery(self.key, delivered=True))
        self.assertFalse(self.db.reconcile_delivery(self.key, delivered=False))
        self.assertIsNone(self.db.db.execute("SELECT content FROM stock").fetchone()[0])
        self.assertNotIn("Не доставлено", repr(Journal(self.db, None).detail(self.key)))
        self.assertEqual(self.db.pending_count(), 0)
