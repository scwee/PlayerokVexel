import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from vexel.panel import Panel
from vexel.store import Store
from vexel.updates import Updates, latest, repository, version


class UpdateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        env = patch.dict("os.environ", {"VEXEL_REPO": ""})
        env.start()
        self.addCleanup(env.stop)
        self.db = Store(":memory:", 42, "seller")
        self.addCleanup(self.db.db.close)
        self.bot = AsyncMock()
        self.panel = Panel(self.bot, 42, self.db, AsyncMock())
        self.u = self.panel.updates

    def test_validation(self):
        self.assertEqual(repository("https://github.com/Test/Vexel.git"), "test/vexel")
        for value in (
            "https://example.com/a/b",
            "../a",
            "user/a?redirect=1",
            "user/repo/releases",
        ):
            with self.assertRaises(ValueError):
                repository(value)
        self.assertGreater(version("v0.10.1"), version("0.9.9"))
        for tag in ("v1.0.0-beta", "nightly", None, "v1.0.0/../other"):
            with self.assertRaises(ValueError):
                version(tag)

    @patch("vexel.updates.latest")
    async def test_unconfigured_and_disabled(self, fetch):
        await self.u.check(True)
        self.u.configure("org/vexel", False)
        await self.u.check(True)
        fetch.assert_not_awaited()
        fetch.return_value = "v0.1.0"
        _, text, _ = await self.panel.route("check_updates")
        self.assertIn("Обновлений нет", text)
        self.bot.assert_not_awaited()

    @patch("vexel.updates.latest", return_value="v1.0.0")
    async def test_one_notification_to_owner(self, fetch):
        self.db.update("chats", "-111", True)
        view = await self.panel.input(("repository",), "org/vexel")
        self.assertIsNone(self.u.repo)
        await self.panel.route(*view[2][0][0][1])
        await self.u.check(True)
        await Updates(self.db, self.u.ui, 42).check(True)
        self.bot.assert_awaited_once()
        msg = self.bot.await_args.args[0]
        self.assertEqual(msg.chat_id, 42)
        self.assertEqual(
            msg.reply_markup.inline_keyboard[0][0].url,
            "https://github.com/org/vexel/releases/tag/v1.0.0",
        )
        fetch.return_value = "v1.1.0"
        await self.u.check(True)
        self.assertEqual(self.bot.await_count, 2)

    @patch("vexel.updates.latest", side_effect=asyncio.TimeoutError)
    async def test_timeout(self, fetch):
        self.u.configure("org/vexel", True)
        await self.u.check(True)
        self.assertIn("Не удалось", self.u.view()[1])
        self.bot.assert_not_awaited()

    @patch("vexel.updates.latest", return_value="v1.0.0")
    async def test_retry_after_telegram_failure(self, fetch):
        self.u.configure("org/vexel", True)
        self.bot.side_effect = [asyncio.TimeoutError(), True]
        with self.assertRaises(asyncio.TimeoutError):
            await self.u.check(True)
        await self.u.check(True)
        self.assertEqual(self.bot.await_count, 2)

    @patch("vexel.updates.aiohttp.ClientSession")
    async def test_response_filter(self, session):
        client = session.return_value.__aenter__.return_value
        client.get = MagicMock()
        response = client.get.return_value.__aenter__.return_value
        response.status = 404
        self.assertIsNone(await latest("org/vexel"))
        response.status = 200
        response.json.return_value = dict(
            draft=False, prerelease=True, tag_name="v1.0.0"
        )
        with self.assertRaises(ValueError):
            await latest("org/vexel")
        response.json.return_value["prerelease"] = False
        self.assertEqual(await latest("org/vexel"), "v1.0.0")
        client.get.assert_called_with(
            "https://api.github.com/repos/org/vexel/releases/latest",
            allow_redirects=False,
        )

    @patch("vexel.updates.latest", return_value="v1.0.0")
    async def test_watch_wakes_on_configuration(self, fetch):
        task = asyncio.create_task(self.u.watch())
        try:
            await asyncio.sleep(0)
            fetch.assert_not_awaited()
            self.u.configure("org/vexel", True)
            for _ in range(20):
                if fetch.await_count:
                    break
                await asyncio.sleep(0.01)
            self.bot.assert_awaited_once()
            self.assertFalse(task.done())
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
