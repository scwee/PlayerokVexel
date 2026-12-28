"""Owner-only refund previews and single-use confirmations for forum cards."""

from .bridge import Failure
from .forum_orders import Order, unpack
from .ui import HOME, Card, confirm
from .ui import button as b


class Refunds:
    def __init__(self, forum):
        self.forum = forum
        self.db = forum.db
        self.api = forum.api

    def source(self, message, data):
        if (
            message.chat.type != "supergroup"
            or not message.is_topic_message
            or not message.message_thread_id
            or message.chat.id != self.forum.group
            or not self.forum.enabled
            or not data
            or not data.startswith("refund:")
        ):
            return None
        source = (
            message.chat.id,
            message.message_thread_id,
            message.message_id,
            data.removeprefix("refund:"),
            self.forum.generation,
        )
        return source if self._refundable(source) else None

    def _refundable(self, source):
        group, thread, mid, token, generation = source
        if (
            not self.forum.enabled
            or self.forum.group != group
            or generation != self.forum.generation
        ):
            return None
        chat = self.db.topic_chat(group, thread)
        row = self.forum.orders.latest(group, chat) if chat else None
        if not row or row["dirty"] or row["mid"] != mid or row["token"] != token:
            return None
        order = unpack(row)
        return order if order.refundable(self.db) else None

    @staticmethod
    def unavailable():
        return (
            "Возврат недоступен",
            "Проверьте статус сделки, выдачу и журнал. Запрос на возврат не отправлен.",
            [[b("Журнал", "audit"), b("Сделки", "deals")], HOME],
        )

    async def preview(self, source):
        order = self._refundable(source)
        if not order or not await self.forum.verify(force=True):
            return self.unavailable()
        data = await self.api.call("deal", key=order.deal)
        if not data or self._refundable(source) != order:
            return self.unavailable()
        current = Order.read(data, self.api.account)
        if current != order:
            if current and current.deal == order.deal and current.chat == order.chat:
                await self.forum.order_event(data)
            return self.unavailable()
        self.db.remember_deal(data)
        return confirm(
            "Вернуть деньги покупателю?",
            Card(
                fields=(
                    ("Покупатель", order.name),
                    ("Товар", order.title),
                    ("Сумма возврата", order.price),
                ),
                code=order.deal,
                note="После подтверждения бот запросит полный возврат на Playerok. Отменить его в боте нельзя.",
            ),
            "refund",
            order.deal,
            source,
            back=("deal", order.deal),
            submit="Вернуть " + order.price,
        )

    async def apply(self, deal, source):
        if not self._refundable(source) or not await self.forum.verify(force=True):
            return self.unavailable()
        order = self._refundable(source)
        key = "refund:" + deal
        if (
            not order
            or order.deal != deal
            or not self.db.begin(key, "refund", deal, order.amount)
        ):
            return self.unavailable()
        # The bridge reads the deal again and verifies the exact approved purchase.
        # An interrupted or uncertain mutation remains locked for manual review.
        success = False
        try:
            with self.db.performing(key):
                result = await self.api.call(
                    "refund",
                    key=deal,
                    item=order.item,
                    chat=order.chat,
                    buyer=order.buyer,
                    price=f"{order.amount // 100}.{order.amount % 100:02d}",
                )
                if result is not True:
                    raise Failure("unknown")
                success = True
        finally:
            await self.forum.update_action(
                order.deal, "ROLLED_BACK" if success else None, group=source[0]
            )
        return (
            "↩️  Возврат подтверждён",
            Card(
                order.title,
                (("Покупатель", order.name), ("Сумма", order.price)),
                code=deal,
            ),
            [[b("К сделке", "deal", deal)], HOME],
        )
