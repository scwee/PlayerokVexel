import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from aiogram.exceptions import TelegramNotFound
from vexel.automation import Engine
from vexel.bridge import Failure
from vexel.config import cookies
from vexel.panel import Panel
from vexel.store import Store, cents
from vexel.ui import UI, button, owner_only


class Config(unittest.TestCase):
    def test_header(self):
        data = cookies("Cookie: token=abc==; refresh=def; other=private")
        self.assertIn("\ttoken\tabc==", data)
        self.assertIn("\trefresh\tdef", data)
        self.assertNotIn("private", data)
        self.assertEqual(cookies(data), data)

    def test_invalid(self):
        for text in [
            "token=a",
            "refresh=x",
            "token=x; refresh=",
            "token=\nb; refresh=a",
            "other.com\tTRUE\t/\tTRUE\t0\ttoken\tx",
        ]:
            with self.assertRaises(ValueError):
                cookies(text)

    def test_binding_and_recovery(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "test.db"
            db = Store(path, 1, "seller")
            self.assertEqual(db.put("i", ["one", "one", "two"]), 2)
            self.assertEqual(db.reserve("i", "d"), "one")
            db.db.close()
            with self.assertRaises(ValueError):
                Store(path, 2, "seller")
            with self.assertRaises(ValueError):
                Store(path, 1, "other")
            db = Store(path, 1, "seller")
            self.assertIsNone(db.reserve("i", "d"))
            self.assertEqual(db.count("i"), 1)
            db.db.close()

    def test_amount(self):
        self.assertEqual(cents("10,25"), 1025)
        for value in ["NaN", "-1", "1.001", "Infinity"]:
            with self.assertRaises(ValueError):
                cents(value)


class Scenario(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = Store(":memory:", 1, "s")
        self.addCleanup(self.db.db.close)
        self.deal = {
            "id": "d",
            "direction": "OUT",
            "status": "PAID",
            "hasProblem": False,
            "chat": {"id": "c"},
            "item": {"id": "i", "user": {"id": "s"}},
        }
        self.calls = []
        self.fail = None
        self.status = "APPROVED"
        self.api = AsyncMock()
        self.api.account = "s"
        self.api.events = asyncio.Queue()

        async def call(op, **params):
            self.calls.append(op)
            if self.fail == op:
                raise Failure("unknown")
            return {
                "deal": self.deal,
                "priorities": [{"id": "p", "price": "2.50"}],
                "item": {"status": self.status},
            }.get(op, True)

        self.api.call.side_effect = call
        self.notify = AsyncMock()
        self.e = Engine(self.db, self.api, self.notify)
        self.db.put("i", ["test", "second"])
        self.db.update("products", "i", "Code {product}")

    async def test_disabled(self):
        await self.e.event({"DealPaid": self.deal})
        await self.e.event("Ready")
        await self.e.raise_lots()
        self.assertFalse(self.calls)

    async def test_delivery(self):
        self.db.set("delivery", True)
        await asyncio.gather(self.e.deliver("d"), self.e.deliver("d"))
        self.assertEqual(self.calls.count("deliver"), 1)
        self.assertLess(self.calls.index("deliver"), self.calls.index("sent"))
        self.assertEqual(self.db.count("i"), 1)
        self.assertFalse(self.db.pending())
        self.assertIsNone(
            self.db.db.execute("SELECT content FROM stock WHERE deal='d'").fetchone()[0]
        )

    async def test_wrong_deal(self):
        self.db.set("delivery", True)
        base = self.deal
        for changes in [
            dict(status="SENT"),
            dict(hasProblem=True),
            dict(direction="IN"),
            dict(item={"id": "i", "user": {"id": "x"}}),
            dict(chat=None),
            dict(id="other"),
        ]:
            self.deal = {**base, **changes}
            await self.e.deliver("d")
        self.assertNotIn("deliver", self.calls)

    async def test_delivery_unknown(self):
        self.db.set("delivery", True)
        self.fail = "deliver"
        with self.assertRaises(Failure):
            await self.e.deliver("d")
        await self.e.deliver("d")
        self.assertNotIn("sent", self.calls)
        self.assertEqual(self.calls.count("deliver"), 1)
        self.assertEqual(self.db.pending()[0]["state"], "check")

    async def test_status_unknown(self):
        self.db.set("delivery", True)
        self.fail = "sent"
        with self.assertRaises(Failure):
            await self.e.deliver("d")
        await self.e.deliver("d")
        self.assertEqual(self.calls.count("deliver"), 1)
        self.assertEqual(self.db.pending()[0]["state"], "sent")

    async def test_raise(self):
        self.db.set("raise", True)
        self.e.ready = True
        for budget, limit in [(249, 250), (250, 249), (250, 250), (250, 250)]:
            self.db.set("budget", budget)
            self.db.update(
                "priorities",
                "i",
                dict(id="p", next=len(self.calls), minutes=20, max=limit),
            )
            await self.e.raise_lots()
        self.assertEqual(self.calls.count("raise"), 1)
        self.assertEqual(self.db.spent(), 250)

    async def test_restore(self):
        self.db.set("restore", True)
        self.db.update("restore_items", "i", True)
        self.status = "SOLD"
        for _ in range(2):
            await self.e.restore({**self.deal, "status": "SENT"})
        self.assertEqual(self.calls.count("restore"), 1)

    async def test_reply(self):
        self.db.set("reply", True)
        self.db.update("commands", "!help", "Hi {username}")
        for uid in ["s", "buyer", "buyer"]:
            await self.e.message(
                dict(
                    chat_id="c",
                    message=dict(
                        id=uid, user=dict(id=uid, username="Bob"), text="!HELP"
                    ),
                )
            )
        self.assertEqual(self.calls, ["send"])
        self.api.call.assert_awaited_with("send", key="c", text="Hi Bob")

    async def test_plugin_opt_in(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch("vexel.automation.STATE", Path(folder)),
        ):
            plugins = Path(folder) / "plugins"
            plugins.mkdir()
            (plugins / "demo.py").write_text(
                "async def on_event(kind,body,notify): await notify(kind)",
                encoding="utf8",
            )
            self.db.set("plugins_on", True)
            await self.e.event("Ready")
            self.notify.assert_not_awaited()
            self.db.update("plugins", "demo", True)
            await self.e.event("Ready")
            self.notify.assert_awaited_once_with("Ready")

    async def test_ack_defer(self):
        for value in [
            dict(key="1", event="Ready"),
            dict(key="2", event={"Message": {}}),
            None,
        ]:
            self.api.events.put_nowait(value)
        with self.assertRaises(Failure):
            await self.e.watch()
        self.assertEqual(self.calls, ["listen", "ack", "defer"])

    async def test_owner(self):
        self.assertTrue(owner_only(1, 1, 1, "private"))
        self.assertFalse(owner_only(1, 1, -1, "group"))
        self.assertFalse(owner_only(1, 2, 2, "private"))
        bot = AsyncMock()
        panel = Panel(bot, 1, self.db, self.api)
        await panel.open(("home",))
        self.assertEqual(bot.await_args.args[0].__api_method__, "sendRichMessage")
        self.db.update("chats", "-2", True)
        await panel.notify("messages", "sender", "private text")
        group = bot.await_args.args[0]
        self.assertIsNone(group.reply_markup)
        self.assertNotIn("private text", str(group.rich_message))

    async def test_fallback(self):
        bot = AsyncMock(side_effect=TelegramNotFound(method=None, message="Not Found"))
        ui = UI(bot)
        await ui.show(1, "<title>", "A&B", [[button("OK", "apply", "sent", "id")]])
        data = bot.send_message.await_args.kwargs
        self.assertIn("&lt;title&gt;", data["text"])
        self.assertIn("A&amp;B", data["text"])
        key = data["reply_markup"].inline_keyboard[0][0].callback_data
        self.assertLessEqual(len(key), 64)
        self.assertEqual(ui.lookup(key), ("apply", "sent", "id"))
        self.assertIsNone(ui.lookup(key))

    async def test_timeout(self):
        bot = AsyncMock(side_effect=asyncio.TimeoutError())
        with self.assertRaises(asyncio.TimeoutError):
            await UI(bot).show(1, "x", "y")
        bot.send_message.assert_not_called()


class Banner(unittest.TestCase):
    def test_clear_once_before_first_frame(self):
        from io import StringIO
        from vexel import banner

        for terminal, static in [(True, ""), (True, "1"), (False, "")]:
            with (
                patch.object(banner, "interactive", return_value=terminal),
                patch.dict("os.environ", VEXEL_STATIC=static),
                patch.object(banner.time, "monotonic", side_effect=[0, 2, 2, 3]),
                patch("sys.stdout", new_callable=StringIO) as output,
            ):
                with banner.display() as (draw, active):
                    draw("Build")
                text = output.getvalue()
                self.assertEqual(active, terminal and not static)
                self.assertEqual(text.count("\033[2J"), int(terminal))
                if terminal:
                    self.assertTrue(text.startswith("\033[2J\033[H"))
                else:
                    self.assertNotIn("\033", text)

    def test_progress_stays_in_place_after_resize(self):
        import os
        from io import StringIO
        from vexel import banner

        with (
            patch.object(banner, "interactive", return_value=True),
            patch.dict("os.environ", VEXEL_STATIC="", NO_COLOR="1"),
            patch.object(banner, "time") as clock,
            patch("sys.stdout", new_callable=StringIO) as output,
            patch.object(banner.shutil, "get_terminal_size") as dimensions,
        ):
            clock.monotonic.side_effect = [0, 2, 2, 44, 64, 74]
            dimensions.return_value = os.terminal_size((80, 24))
            with banner.display() as (draw, active):
                self.assertTrue(active)
                draw("44s")
                draw("64s")
                dimensions.return_value = os.terminal_size((36, 14))
                draw("74s")
            text = output.getvalue()
            self.assertNotIn("\n", text)
            self.assertEqual(text.count("\033[2J"), 2)
            self.assertEqual(text.count("\033[20;1H\033[2K"), 2)
            self.assertIn("\033[9;1H\033[2K", text.split("\033[2J")[-1])
            self.assertTrue(text.endswith("\033[?25h"))

    def test_animation(self):
        from vexel.banner import frame

        opening, blink, rest = [frame(t) for t in (0, 1.42, 1.95)]
        self.assertNotEqual(opening, rest)
        self.assertIn("------", blink[5])
        self.assertIn("@@", rest[5])
        self.assertEqual(len(opening), len(rest))
        self.assertTrue(set("%$#@!^&*()") <= set("".join(rest)))
        self.assertNotIn(chr(27), "".join(rest))
        self.assertIn(chr(27), "".join(frame(1.95, color=True)))

    def test_small(self):
        from vexel.banner import frame

        for w, h in [(80, 24), (41, 18), (33, 12), (15, 5)]:
            for t in (0, 0.4, 1.9, 22):
                lines = frame(t, w, h, "Checking build")
                self.assertLess(len(lines), h)
                self.assertLess(max(map(len, lines)), w)
