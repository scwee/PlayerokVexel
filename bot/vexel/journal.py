"""Private, read-only history and separate reconciliation of uncertain outcomes."""

import time

from .bridge import Failure
from .store import rub
from .ui import HOME, Card, clip, confirm
from .ui import button as b

PAGE = 8
OPERATIONS = {
    "delivery": "Выдача",
    "reply": "Ответ",
    "raise": "Поднятие",
    "sent": "Отправка",
    "refund": "Возврат",
    "read": "Чтение",
    "restore": "Восстановление",
    "price": "Цена",
    "edit": "Редактирование",
    "draft": "Черновик",
    "publish": "Публикация",
}
EVENTS = {
    "message": "Сообщение",
    "paid": "Оплата",
    "chat": "Новый чат",
    "item": "Новый лот",
}
BACK = [b("‹ Журнал", "audit")]


def target(op, key):
    if op in ("reply", "read", "message", "chat"):
        return b("Открыть чат", "chat", key)
    if op in ("paid", "delivery", "sent", "refund"):
        return b("Открыть сделку", "deal", key)
    if op == "draft" and not key:
        return b("Мои лоты", "items")
    if op in ("price", "edit", "draft", "publish", "raise", "restore", "item"):
        return b("Открыть лот", "lot", key)
    return None


def subject(db, op, obj, item=None):
    link = target(op, obj)
    if not link:
        return ()
    fields = db.names(link[1][0], obj)
    if op == "delivery" and item and "Лот" not in dict(fields):
        fields = db.names("lot", item) + fields
    return fields


def entry(db, record, action):
    stamp = time.strftime("%d.%m %H:%M", time.gmtime(record["ts"]))
    label = OPERATIONS.get(record["kind"], "Операция")
    obj = (
        record["k"].removeprefix("delivery:")
        if record["kind"] == "delivery"
        else record["item"]
    )
    names = subject(db, record["kind"], obj, record["item"])
    if names:
        label += "  ·  " + clip(" · ".join(value for _, value in names), 22)
    if record["cost"]:
        label += "  ·  " + rub(record["cost"])
    return [b(f"{label}  ·  {stamp}", action, record["k"])]


def nav(kind, page, more):
    row = []
    if page:
        row.append(b("‹ Назад", kind, page - 1))
    row.append(b("↻ Обновить", kind, page))
    if more:
        row.append(b("Дальше ›", kind, page + 1))
    return row


class Journal:
    ACTIONS = frozenset(
        {"audit", "check", "resolve", "history", "operation", "verify_delivery"}
    )

    def __init__(self, db, api):
        self.db = db
        self.api = api

    @property
    def waiting(self):
        return self.db.pending_count() + len(getattr(self.api, "claims", None) or ())

    async def view(self, action, *args):
        if action == "verify_delivery":
            key, delivered = args
            record = self.db.action(key)
            if (
                not record
                or record["kind"] != "delivery"
                or record["state"] not in ("pending", "check")
                or key in self.db.active
            ):
                return self.detail(key)
            deal = key.removeprefix("delivery:")
            return confirm(
                "Подтвердить доставку?" if delivered else "Вернуть товар на склад?",
                Card(
                    "Проверьте переписку и сделку на Playerok.",
                    fields=subject(self.db, "delivery", deal, record["item"]),
                    code=deal,
                    note="Содержимое резерва будет удалено без возможности восстановления."
                    if delivered
                    else "Товар станет доступен другим покупателям. Подтверждайте только если уверены, что покупатель его не получил.",
                ),
                "reconcile_delivery",
                key,
                delivered,
                back=("check", key),
                submit="Доставлено · удалить резерв"
                if delivered
                else "Вернуть на склад",
            )
        if action == "audit":
            return await self.audit(*args)
        if action == "history":
            return self.history(*args)
        if action == "resolve":
            return self.event(*args)
        return self.detail(*args)

    async def audit(self, page=0):
        try:
            keys = await self.api.call("claimed")
            event_count = len(keys)
        except Failure:
            keys = []
            event_count = "Нет связи"
        count = self.db.pending_count()
        total = count + len(keys)
        page = min(page, max(0, (total - 1) // PAGE))
        offset = page * PAGE
        rows = [
            entry(self.db, record, "check") for record in self.db.pending(PAGE, offset)
        ]
        start = max(0, offset - count)
        for i, key in enumerate(keys[start : start + PAGE - len(rows)], start + 1):
            kind, _, obj = key.partition(":")
            title = EVENTS.get(kind, "Событие")
            if kind == "message":
                obj = obj.rpartition(":")[0]
            for _, value in subject(self.db, kind, obj):
                title += "  ·  " + clip(value, 16)
            rows.append([b(f"{title}  ·  №{i}", "resolve", key)])
        return (
            "🗂  Журнал",
            Card(
                "Сверьте результат вручную перед подтверждением."
                if rows
                else "Все операции проверены."
                if event_count == 0
                else "Не удалось получить события. Повторите проверку позже.",
                fields=(("Операции", count), ("События", event_count)),
                note="Время по UTC. Сверка не повторяет операцию. Возврат на склад требует отдельного подтверждения."
                if rows
                else "",
            ),
            rows
            + [
                nav("audit", page, offset + PAGE < total),
                [b("История", "history"), b("Состояние", "health")],
                HOME,
            ],
        )

    def history(self, page=0):
        records = self.db.history(PAGE + 1, page * PAGE)
        rows = [entry(self.db, record, "operation") for record in records[:PAGE]]
        return (
            "🕓  История",
            Card(
                "Выполненные и проверенные вручную операции."
                if rows
                else "Завершённых операций пока нет.",
                note="Сначала новые. Время указано по UTC." if rows else "",
            ),
            rows + [nav("history", page, len(records) > PAGE), BACK, HOME],
        )

    def detail(self, key):
        record = self.db.action(key)
        if not record or key in self.db.active:
            return (
                "Операция недоступна",
                "Обновите журнал после завершения операции.",
                [BACK, HOME],
            )
        op = record["kind"]
        obj = key.removeprefix("delivery:") if op == "delivery" else record["item"]
        link = target(op, obj)
        fields = [
            *subject(self.db, op, obj, record["item"]),
            ("Время, UTC", time.strftime("%d.%m · %H:%M", time.gmtime(record["ts"]))),
        ]
        if record["cost"]:
            fields.append(("Сумма", rub(record["cost"])))
        state = record["state"]
        caption = OPERATIONS.get(op, "Операция")
        if state in ("done", "checked", "returned"):
            status = {
                "done": "Выполнено",
                "checked": "Сверено вручную",
                "returned": "Возвращено на склад",
            }
            fields.append(("Статус", status[state]))
            rows = [[link]] if link else []
            return (
                caption,
                Card(fields=tuple(fields), code=obj),
                rows + [[b("‹ История", "history")], BACK, HOME],
            )
        note = (
            "Товар отправлен. Проверьте статус сделки."
            if state == "sent"
            else "Перед повтором убедитесь, что операция не выполнилась."
        )
        if op == "delivery" and state in ("pending", "check"):
            return (
                "Покупатель получил товар?",
                Card(
                    "Проверьте переписку перед выбором. При сомнении оставьте товар в резерве.",
                    tuple(fields),
                    code=obj,
                ),
                [
                    [link],
                    [
                        b("Доставлено", "verify_delivery", key, True),
                        b("Не доставлено", "verify_delivery", key, False),
                    ],
                    BACK,
                ],
            )
        if op == "refund":
            note = "Проверьте возврат на Playerok. Сверка не запустит повторный возврат и не разблокирует выдачу."
        return self.review(
            "check", key, Card(caption, tuple(fields), code=obj, note=note), link
        )

    def event(self, key):
        kind, _, obj = key.partition(":")
        if kind == "message":
            obj = obj.rpartition(":")[0]
        link = target(kind, obj) if obj else None
        return self.review(
            "resolve",
            key,
            Card(
                EVENTS.get(kind, "Событие"),
                fields=subject(self.db, kind, obj),
                code=obj if link else key,
                note="Проверьте результат. Подтверждение уберёт событие из журнала без повторного запуска.",
            ),
            link,
        )

    @staticmethod
    def review(action, key, card, link):
        title, text, rows = confirm(
            "Результат сверен вручную?",
            card,
            action,
            key,
            back=("audit",),
            submit="Отметить проверенным",
        )
        if link:
            rows.insert(0, [link])
        return title, text, rows
