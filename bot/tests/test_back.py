import unittest

from panel_fixture import panel_for, message


class Back(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_and_success(self):
        for step, text, dest in [
            (("product", "book"), "{product}", ("lot", "book")),
            (("priority", "book", "one"), "120 10", ("lot", "book")),
            (("command",), "!hi hi", ("commands",)),
            (("group",), "-111", ("alerts",)),
            (("budget",), "100", ("auto",)),
            (("reply", "chat", None), "product", ("chat", "chat")),
        ]:
            with self.subTest(step=step):
                p = panel_for(self)
                view = await p.route("input", step, text)
                self.assertIn(("Отмена", dest), view[2][-1])
                if step[0] in ("product", "priority"):
                    result = await p.route(*view[2][0][0][1])
                    self.assertIn(dest, [a for row in result[2] for _, a in row])

    async def test_price_options_and_disabled_delivery_have_back_link(self):
        p = panel_for(self)
        p.api.call.return_value = []
        prices = await p.route("prices", "book")
        self.assertIn(("lot", "book"), [a for row in prices[2] for _, a in row])
        failed = await p.route("apply", "deliver", "order")
        self.assertIn(("deal", "order"), [a for row in failed[2] for _, a in row])

    async def test_cancel_command_recovers_input_context(self):
        p = panel_for(self)
        await p.open(("ask", "command"))
        await p.message(message("/cancel"))
        self.assertEqual(p.ui.show.await_args.args[1], "Автоответы")
        self.assertIsNone(p.prompt)
