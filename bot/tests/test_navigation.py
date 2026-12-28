import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from vexel.panel import Panel
from vexel.store import Store
from vexel.ui import button


class Navigation(unittest.IsolatedAsyncioTestCase):
    async def test_only_read_navigation_survives_restart_and_matches_telegram_message(
        self,
    ):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "panel.sqlite"
            db = Store(path, 1, "seller")
            api = SimpleNamespace(account="seller")
            bot = SimpleNamespace(id=42)
            ui = Panel(bot, 1, db, api).ui
            ui._send = AsyncMock(return_value=SimpleNamespace(message_id=7))
            rows = [
                [
                    button("Открыть", "deal", "order"),
                    button("Подтвердить", "apply", "reply", "chat", "private-body"),
                    button("Читать", "full_message", "chat", "private-body"),
                ]
            ]
            await ui.show(1, "title", "body", rows)
            keys = [
                b.callback_data for b in ui._send.await_args.args[2].inline_keyboard[0]
            ]
            self.assertTrue(all(len(key.encode()) <= 64 for key in keys))
            self.assertNotIn("private-body", "\n".join(db.db.iterdump()))
            self.assertIsNotNone(ui.lookup(keys[1], source=(1, 7)))
            self.assertIsNone(ui.lookup(keys[1], source=(1, 7)))
            db.db.close()
            db = Store(path, 1, "seller")
            self.addCleanup(db.db.close)
            ui = Panel(bot, 1, db, api).ui
            self.assertEqual(ui.lookup(keys[0], source=(1, 7)), ("deal", "order"))
            self.assertIsNone(ui.lookup(keys[0], source=(1, 8)))
            self.assertIsNone(ui.lookup(keys[0], source=(2, 7)))
            self.assertIsNone(ui.lookup(keys[1], source=(1, 7)))
            self.assertIsNone(ui.lookup(keys[2], source=(1, 7)))
            other = Panel(SimpleNamespace(id=43), 1, db, api).ui
            self.assertIsNone(other.lookup(keys[0], source=(1, 7)))
            ui._send = AsyncMock(return_value=True)
            await ui.show(1, "Replaced", "body", mid=7)
            self.assertIsNone(ui.lookup(keys[0], source=(1, 7)))

    async def test_confirmation_expiry(self):
        db = Store(":memory:", 1, "seller")
        self.addCleanup(db.db.close)
        ui = Panel(SimpleNamespace(id=42), 1, db, SimpleNamespace(account="seller")).ui
        with patch("vexel.ui.time.monotonic", return_value=1) as clock:
            key = (
                ui.keyboard([[button("Сохранить", "apply", "draft", "draft")]])
                .inline_keyboard[0][0]
                .callback_data
            )
            clock.return_value = 302
            self.assertIsNone(ui.lookup(key))
