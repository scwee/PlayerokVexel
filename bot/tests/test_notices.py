import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from aiogram.types import Message

from vexel.outbox import Notice
from vexel.panel import Panel
from vexel.store import Store
from vexel.ui import button


class NoticeButtons(unittest.IsolatedAsyncioTestCase):
    async def test_preserves_alert_on_navigation_after_restart(self):
        db = Store(":memory:", 1, "seller")
        self.addCleanup(db.db.close)
        bot = NS(id=42)
        api = NS(account="seller")
        p = Panel(bot, 1, db, api)
        p.ui._send = AsyncMock(return_value=NS(message_id=7))
        db.incoming("chat", "msg", "buyer")
        msg = Message(message_id=7, chat={"id": 1, "type": "private"}, date=1)
        for topic, action, index, expected in [
            ("deals", ("deal", "order"), 0, ("deal", "order")),
            ("messages", ("chat", "chat", "msg"), 1, ("chat", "chat")),
            ("messages", ("chat", "chat", "msg"), 0, ("ask", "reply", "chat", "msg")),
        ]:
            with self.subTest(topic=topic, index=index):
                await p._send_notice(1, Notice(topic, "incoming", "text", action, ()))
                key = (
                    p.ui._send.await_args.args[2]
                    .inline_keyboard[0][index]
                    .callback_data
                )
                other = Panel(bot, 1, db, api)
                other.open = AsyncMock()
                query = NS(
                    data=key, from_user=NS(id=1), message=msg, answer=AsyncMock()
                )
                await other.callback(query)
                other.open.assert_awaited_once_with(expected, None)
                if topic == "messages":
                    self.assertEqual("chat", db.alert_chat(42, 7))
                self.assertEqual(expected, other.ui.lookup(key, source=(1, 7)))
        await p.ui.show(1, "Menu", "Actions", [[button("К лоту", "lot", "book")]])
        key = p.ui._send.await_args.args[2].inline_keyboard[0][0].callback_data
        p.open = AsyncMock()
        await p.callback(
            NS(data=key, from_user=NS(id=1), message=msg, answer=AsyncMock())
        )
        p.open.assert_awaited_once_with(("lot", "book"), 7)
