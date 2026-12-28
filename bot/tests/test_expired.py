import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from vexel import __main__ as app
from vexel.automation import Engine
from vexel.bridge import Failure
from vexel.store import Store
from vexel.ui import UI


class ExpiredSession(unittest.IsolatedAsyncioTestCase):
    async def test_unbound_expired_session_keeps_private_login_available(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "session.cookies").write_text("# expired legacy export")
            ready = asyncio.Event()
            notices = []

            async def show(ui, chat, title, body, rows, **kwargs):
                notices.append((chat, title, body, rows))
                ready.set()

            async def poll(*args, **kwargs):
                await asyncio.wait_for(ready.wait(), 3)
                await asyncio.sleep(0)

            bot = AsyncMock()
            bot.id = 10
            api = AsyncMock()
            api.open.side_effect = Failure("auth")
            api.account = None
            api.offline = True
            with (
                patch.object(app, "STATE", root),
                patch.object(app, "Connection", return_value=api),
                patch.object(
                    app, "load", return_value={"owner": 1, "token": "fixture"}
                ),
                patch("aiogram.Bot", return_value=bot),
                patch("aiogram.Dispatcher.start_polling", new=poll),
                patch.object(UI, "show", new=show),
            ):
                await app.run("run")
            self.assertEqual(len(notices), 1)
            self.assertEqual(notices[0][0], 1)
            self.assertIn("cookies", repr(notices[0]))
            self.assertFalse((root / "panel.sqlite").exists())
            api.call.assert_not_awaited()

    async def test_live_auth_failure_stops_automation_and_waits_for_owner(self):
        db = Store(":memory:", 1, "seller")
        self.addCleanup(db.db.close)
        api = SimpleNamespace(
            events=asyncio.Queue(),
            call=AsyncMock(),
            close=AsyncMock(),
            open=AsyncMock(),
        )
        api.events.put_nowait({"warning": "auth"})
        notice = asyncio.Event()

        async def send(*args):
            notice.set()

        notify = AsyncMock(side_effect=send)
        engine = Engine(db, api, notify)
        engine.ready = True
        task = asyncio.create_task(engine.supervise())
        try:
            await asyncio.wait_for(notice.wait(), 1)
            await engine.raise_lots()
            self.assertFalse(task.done())
            self.assertFalse(engine.ready)
            self.assertIsNone(engine.retry_at)
            api.open.assert_not_awaited()
            self.assertEqual(notify.await_count, 1)
            self.assertEqual(notify.await_args.args[-1], ("cookies",))
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
