import asyncio
import unittest
from unittest.mock import AsyncMock
from panel_fixture import panel_for, message, NS


class Pending(unittest.IsolatedAsyncioTestCase):
    async def test_old_upload_does_not_replace_new_prompt(self):
        p = panel_for(self)
        release = asyncio.Event()

        async def late_failure(*args, **kwargs):
            await release.wait()
            raise OSError()

        p.ui.bot.download.side_effect = late_failure
        await p.open(("ask", "stock", "book"))
        await p.message(
            message(doc=NS(file_name="codes.txt", file_size=10, file_id="local"))
        )
        await p.open(("ask", "budget"))
        release.set()
        await p.close_jobs()
        self.assertEqual(p.prompt[1], ("budget",))

    async def test_draft_is_detached_from_subsequent_navigation(self):
        p = panel_for(self)
        release = asyncio.Event()
        editor = p.editor
        editor.token = "selected"
        saved = []

        async def save(token):
            await release.wait()
            saved.append(editor.token)
            return "Saved", "", []

        editor.save = AsyncMock(side_effect=save)
        await p.open(("apply", "draft", "selected"), 7)
        await p.open(("home",), 7)
        release.set()
        await p.close_jobs()
        self.assertEqual(saved, ["selected"])
        self.assertIsNone(p.editor.token)

    async def test_restart_waits_for_confirmed_action(self):
        p = panel_for(self)
        release = asyncio.Event()

        async def stalled(*args, **kwargs):
            await release.wait()

        p.api.call.side_effect = stalled
        await p.open(("apply", "price", "book", "20"), 7)
        await p.open(("apply", "restart", "bot"), 8)
        self.assertFalse(p.restart.is_set())
        await p.open(("apply", "price", "ignored", "25"), 9)
        release.set()
        await p.close_jobs()
        self.assertTrue(p.restart.is_set())
        p.api.call.assert_awaited_once_with("price", key="book", price="20")
