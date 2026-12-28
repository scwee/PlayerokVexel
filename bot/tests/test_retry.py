import unittest

from panel_fixture import message, panel_for


class InputRetry(unittest.IsolatedAsyncioTestCase):
    async def test_validation_retains_step_without_remote_writes(self):
        for action, bad, good, expected in [
            (("price", "book"), "oops", "199,90", "price"),
            (("priority", "book", "rate"), "3 abc", "120 10", "rule"),
            (("budget",), "-9", "20", "budget"),
            (("product", "book"), "noproduct", "code {product}", "rule"),
            (("group",), "abc", "-1234567", "group"),
            (("command",), "!hi", "!hi Привет", "rule"),
            (("reply", "chat", None), "a" * 1601, "Текст", "reply"),
        ]:
            with self.subTest(step=action):
                p = panel_for(self)
                p.api.call.return_value = {"id": "book", "name": "Книга", "price": "90"}
                await p.open(("ask", *action))
                await p.message(message(bad))
                self.assertIsNotNone(p.prompt)
                self.assertEqual(p.prompt[1], action)
                view = p.ui.show.await_args.args
                self.assertIn("Отмена", str(view[3]))
                self.assertNotIn(bad, str(view[2]))
                p.api.call.assert_not_awaited()
                await p.message(message(good))
                self.assertIsNone(p.prompt)
                self.assertEqual(
                    p.ui.show.await_args.args[3][0][0][1][:2], ("apply", expected)
                )

    async def test_cancel_after_typo(self):
        p = panel_for(self)
        p.api.call.return_value = {"id": "book", "name": "Книга"}
        await p.open(("ask", "price", "book"))
        await p.message(message("zero"))
        await p.message(message("/cancel"))
        p.api.call.assert_awaited_once_with("item", key="book")
        p.api.call.reset_mock()
        self.assertIsNone(p.prompt)
        await p.message(message("5"))
        self.assertIn("не принят", p.ui.show.await_args.args[1])
        p.api.call.assert_not_awaited()
