import unittest

from panel_fixture import panel_for, message, NS
from vexel.ui import render


class ChatHistory(unittest.IsolatedAsyncioTestCase):
    async def test_complete_text_clock_and_attachment_types_on_large_page(self):
        p = panel_for(self)
        p.db.set("profile_utc_offset", 300)
        long = ("long & body " * 390) + "last-characters"
        rows = [
            {
                "id": str(i),
                "text": long,
                "createdAt": "2026-03-05T22:04:00Z",
                "user": {"id": "buyer", "username": "Alex"},
            }
            for i in range(12)
        ]
        rows[0].update(
            file={"url": "https://i.playerok.com/report.pdf?x=a"},
            images=[{"url": "https://i.playerok.com/image", "mime": "image/png"}],
        )
        p.api.call.return_value = {"items": rows, "next": "older"}
        view = await p.route("chat", "chat")
        self.assertIn("03:04", str(view[1]))
        self.assertIn("UTC+5", str(view[1]))
        self.assertIn("PDF", str(view[1]))
        self.assertIn("Фото", str(view[1]))
        html = render(*view[:2])[1]
        self.assertEqual(html.count("Alex  ·"), 12)
        self.assertIn("PDF", html)
        actions = [act for row in view[2] for _, act in row]
        self.assertIn(("page", "messages", "chat", "older"), actions)
        link = next(a for a in actions if a[0] == "full_message")
        pages = []
        while link:
            part = await p.route(*link)
            pages.append(part[1].quote)
            link = next(
                (a for row in part[2] for title, a in row if "Дальше" in title), None
            )
        self.assertIn("last-characters", "".join(pages))
        self.assertNotIn("last-characters", "\n".join(p.db.db.iterdump()))

    async def test_reply_to_notification_is_previewed_and_newer_message_invalidates_it(
        self,
    ):
        p = panel_for(self)
        p.db.incoming("chat", "m1", "Alex")
        p.db.bind_alert("chat", "m1", 42, 7)
        original = NS(chat=NS(id=1), from_user=NS(id=42, is_bot=True), message_id=7)
        await p.message(message("Ответ", reply=original))
        action = p.ui.show.await_args.args[3][0][0][1]
        self.assertEqual(action[:3], ("apply", "reply", "chat"))
        p.db.incoming("chat", "m2", "Alex")
        self.assertIn("изменилась", (await p.route(*action))[0])
        p.api.call.assert_not_awaited()

    async def test_notification_includes_timestamp_and_file_info(self):
        p = panel_for(self)
        p.engine.notify = p.api.call
        await p.engine.message(
            {
                "chat_id": "chat",
                "message": {
                    "id": "m1",
                    "text": "Hello",
                    "user": {"id": "buyer", "username": "Alex"},
                    "file": {"url": "https://i.playerok.com/report.pdf"},
                    "createdAt": "2026-03-05T22:04:00Z",
                },
            }
        )
        view = str(p.api.call.await_args.args[2])
        self.assertIn("01:04", view)
        self.assertIn("PDF", view)
        self.assertNotIn("https:", view)
