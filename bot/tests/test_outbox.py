import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage

from vexel.panel import Panel
from vexel.store import Store
from vexel.ui import Card


class Notifications(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = Store(":memory:", 1, "seller")
        self.addCleanup(self.db.db.close)
        self.bot = SimpleNamespace(id=12)
        self.panel = Panel(self.bot, 1, self.db, SimpleNamespace(account="seller"))

    async def test_slow_notification_does_not_hold_payment_and_retries_only_failed_target(
        self,
    ):
        entered = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def send(target, *args, **kwargs):
            calls.append(target)
            if target == 1 and calls.count(1) == 1:
                entered.set()
                await release.wait()
                raise TelegramRetryAfter(
                    method=SendMessage(chat_id=1, text="fixture"),
                    message="retry",
                    retry_after=0,
                )

        self.panel.ui.show = send
        self.db.set("chats", {"-10": "group"})
        await asyncio.wait_for(
            self.panel.notify("deals", "paid", "text", ("deal", "order")), 0.5
        )
        await asyncio.wait_for(entered.wait(), 0.5)
        await asyncio.sleep(0)
        self.assertIn(-10, calls)
        release.set()
        await asyncio.wait_for(self.panel.outbox.drain(), 2)
        self.assertEqual(calls.count(1), 2)
        self.assertEqual(calls.count(-10), 1)

    async def test_restart_recovers_navigation_without_storing_message_or_attachments(
        self,
    ):
        self.panel.ui.show = AsyncMock(side_effect=asyncio.CancelledError)
        self.db.incoming("chat", "msg", "buyer")
        await self.panel.notify(
            "messages",
            "private-title",
            Card(quote="private-text"),
            ("chat", "chat", "msg"),
            attachments=["https://i.playerok.com/private-url"],
        )
        await self.panel.outbox.close()
        self.assertNotIn("private-", "\n".join(self.db.db.iterdump()))
        other = Panel(self.bot, 1, self.db, SimpleNamespace(account="seller"))
        other.ui.show = AsyncMock(return_value=SimpleNamespace(message_id=7))
        other.outbox.start()
        await other.outbox.drain()
        self.assertEqual(other.ui.show.await_count, 1)
        self.assertEqual(self.db.alert_chat(12, 7), "chat")
        self.assertEqual(other.outbox.pending, 0)
