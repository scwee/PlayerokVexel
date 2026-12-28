import unittest

from panel_fixture import message, panel_for, NS


class SurrenderedInput(unittest.IsolatedAsyncioTestCase):
    async def test_unexpected_and_expired_stock(self):
        for prompt, reply in [
            (None, None),
            (None, NS(from_user=None, chat=NS(id=1), message_id=7)),
            ((0, ("stock", "lot")), None),
            ((0, ("stock", "lot")), NS(message_id=8)),
        ]:
            panel = panel_for(self)
            panel.prompt = prompt
            msg = message("dummy-private-stock", reply=reply)
            await panel.message(msg)
            view = panel.ui.show.await_args.args
            self.assertIn("удалите", str(view).lower())
            self.assertNotIn("dummy-private-stock", str(view))
            self.assertIsNone(panel.prompt)
            self.assertEqual(0, panel.db.count("lot"))
            msg.delete.assert_not_awaited()
            panel.api.call.assert_not_awaited()

    async def test_orphan_document_and_other_user(self):
        panel = panel_for(self)
        await panel.message(message("dummy", owner=2))
        panel.ui.show.assert_not_awaited()
        await panel.message(message(doc=NS(file_name="stock.txt")))
        self.assertIn("удалите", str(panel.ui.show.await_args).lower())
        panel.ui.bot.download.assert_not_awaited()
