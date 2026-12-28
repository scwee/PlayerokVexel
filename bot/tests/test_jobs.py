import asyncio
import unittest

from panel_fixture import panel_for
from vexel.bridge import Failure


class Jobs(unittest.IsolatedAsyncioTestCase):
    async def test_stalled_read_does_not_block_local_panel_or_erase_navigation(self):
        p = panel_for(self)
        started = asyncio.Event()
        release = asyncio.Event()

        async def call(op, **params):
            started.set()
            await release.wait()
            return {"id": "book", "name": "previous-screen"}

        p.api.call.side_effect = call
        try:
            await asyncio.wait_for(p.open(("lot", "book"), 7), 0.5)
            await asyncio.wait_for(started.wait(), 0.5)
            self.assertIn("Выполняется", str(p.ui.show.await_args.args))
            await asyncio.wait_for(p.open(("home",), 7), 0.5)
            self.assertIn("Мой магазин", str(p.ui.show.await_args.args[1]))
        finally:
            release.set()
        await p.close_jobs()
        self.assertNotIn("previous-screen", str(p.ui.show.await_args_list))

    async def test_serial_writes_survive_navigation_and_shutdown(self):
        p = panel_for(self)
        release = asyncio.Event()
        calls = []

        async def call(op, key, **kwargs):
            calls.append(key)
            await release.wait()
            if key == "one":
                raise Failure("unknown")
            return True

        p.api.call.side_effect = call
        try:
            await asyncio.wait_for(p.open(("apply", "price", "one", "100.00"), 7), 0.5)
            await asyncio.wait_for(p.open(("apply", "price", "two", "200.00"), 8), 0.5)
            await asyncio.wait_for(p.open(("home",), 7), 0.5)
            self.assertIn("Мой магазин", str(p.ui.show.await_args.args))
            self.assertEqual(["one"], calls)
        finally:
            release.set()
        await p.close_jobs()
        self.assertEqual(["one", "two"], calls)
        self.assertEqual(p.db.pending_count(), 1)
        self.assertFalse(
            any(
                c.kwargs.get("mid") == 7
                for c in p.ui.show.await_args_list
                if c.args[1] == "Не удалось выполнить"
            )
        )
        self.assertIn("Цена изменена", str(p.ui.show.await_args_list))
