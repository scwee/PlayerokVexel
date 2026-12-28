import unittest

from panel_fixture import panel_for
from test_subjects import SALE


class Confirmations(unittest.IsolatedAsyncioTestCase):
    async def test_stock_count_buyer_and_lot_before_and_after_change(self):
        p = panel_for(self)
        p.api.call.return_value = SALE
        p.db.set("delivery", True)
        p.db.set("products", {"lot": "{product}"})
        p.db.put("lot", ["fixture-stock", "second-stock"])
        result = await p.route("confirm", "deliver", "order")
        self.assertIn("Книга", str(result[1].fields))
        self.assertIn("Alex", str(result[1].fields))
        self.assertIn("2 шт.", str(result[1].fields))
        self.assertNotIn("fixture-stock", str(result))
        action = result[2][0][0][1]
        p.api.call.return_value = dict(SALE, user={"id": "other", "username": "Other"})
        changed = await p.route(*action)
        self.assertNotIn("Товар отправлен", changed[0])
        self.assertEqual(p.db.count("lot"), 2)
        self.assertIsNone(p.db.action("delivery:order"))
        self.assertEqual(
            ["deal", "deal"], [c.args[0] for c in p.api.call.await_args_list]
        )

    async def test_empty_or_already_delivered_order_is_not_offered_twice(self):
        p = panel_for(self)
        p.api.call.return_value = SALE
        p.db.set("delivery", True)
        p.db.set("products", {"lot": "{product}"})
        empty = await p.route("confirm", "deliver", "order")
        self.assertIn("0 шт.", str(empty[1]))
        self.assertNotIn(
            ("apply", "deliver"), [a[:2] for row in empty[2] for _, a in row]
        )
        p.db.put("lot", ["fixture-stock", "second-stock"])
        view = await p.route("confirm", "deliver", "order")
        action = view[2][0][0][1]
        self.assertIn("Товар отправлен", (await p.route(*action))[0])
        self.assertNotIn("Товар отправлен", (await p.route(*action))[0])
        self.assertEqual(1, p.db.count("lot"))
        self.assertEqual(
            1, sum(c.args[0] == "deliver" for c in p.api.call.await_args_list)
        )

    async def test_price_shows_old_and_new(self):
        p = panel_for(self)
        p.api.call.return_value = SALE["item"]
        view = await p.route("input", ("price", "lot"), "100")
        self.assertEqual(
            dict(view[1].fields), {"Сейчас": "250 ₽", "Новая цена": "100 ₽"}
        )
