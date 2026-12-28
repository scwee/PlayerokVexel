import unittest

from panel_fixture import message, panel_for, NS


def file_msg(size=None, name="stock.TXT"):
    return message(doc=NS(file_name=name, file_id="local", file_size=size))


class StockUpload(unittest.IsolatedAsyncioTestCase):
    async def test_file_import_bom_duplicates_long_and_private(self):
        p = panel_for(self)
        p.db.put("book", ["reserved-value"])
        p.db.reserve("book", "order")
        await p.open(("ask", "stock", "book"))
        msg = file_msg()

        async def download(file_id, destination):
            msg.delete.assert_awaited_once()
            self.assertEqual(file_id, "local")
            destination.write(
                (
                    "\ufeffprivate-value\r\nprivate-value\nreserved-value\n\n"
                    + "x" * 3001
                    + "\nsecond-code"
                ).encode()
            )

        p.ui.bot.download.side_effect = download
        await p.message(msg)
        self.assertEqual(2, p.db.count("book"))
        self.assertIsNone(p.prompt)
        view = p.ui.show.await_args.args
        fields = dict(view[2].fields)
        self.assertEqual(2, fields["Добавлено"])
        self.assertEqual(2, fields["Дубли"])
        self.assertEqual(1, fields["Слишком длинные"])
        self.assertNotIn("private-value", str(view))
        self.assertEqual("private-value", p.db.reserve("book", "next"))
        p.api.call.assert_not_awaited()

    async def test_stock_text_delete_failure_and_duplicates(self):
        p = panel_for(self)
        await p.open(("ask", "stock", "book"))
        msg = message("private-value\nprivate-value")
        msg.delete.side_effect = OSError()
        await p.message(msg)
        view = p.ui.show.await_args.args
        self.assertEqual(1, dict(view[2].fields)["Дубли"])
        self.assertIn("Удалите", view[2].note)
        self.assertNotIn("private-value", str(view))

    async def test_invalid_upload_rejected_without_partial_changes(self):
        for size, name, payload in [
            (1048577, "stock.txt", None),
            (5, "stock.py", None),
            (None, "codes.txt", b"x" * 1048577),
            (7, "stock.txt", b"ok\n\xffbad"),
            (6, "stock.txt", b"a\x00b"),
            (None, "stock.txt", b"value\ntoken=redacted"),
            (1, "stock.txt", b"\n"),
        ]:
            with self.subTest(name=name, size=size):
                p = panel_for(self)
                await p.open(("ask", "stock", "book"))
                msg = file_msg(size, name)

                async def download(file_id, destination):
                    destination.write(payload)

                p.ui.bot.download.side_effect = download
                await p.message(msg)
                if payload is None:
                    p.ui.bot.download.assert_not_awaited()
                msg.delete.assert_awaited_once()
                self.assertEqual(0, p.db.count("book"))
                self.assertEqual(("stock", "book"), p.prompt[1])
                self.assertIn("Отмена", str(p.ui.show.await_args.args[3]))
                self.assertNotIn("redacted", str(p.ui.show.await_args.args))
