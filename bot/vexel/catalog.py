"""Read-only shop pages and contextual actions for the private panel."""

import time

from . import media
from .bridge import Failure
from .forum import buyer_name
from .labels import flag, label, money, person, stars, state, when
from .profile import SellerProfile, offset_name
from .store import rub
from .ui import HOME, Card, clip
from .ui import button as b

TITLES = {
    "items": "🏷  Мои лоты",
    "chats": "💬  Чаты",
    "deals": "📦  Сделки",
    "reviews": "⭐  Отзывы",
    "messages": "💬  Переписка",
}


def chat_entries(messages, key, latest, rows):
    """Fit every header and a preview in one card. Share spare room among long texts."""
    budget = 1700 - sum(len(header) + 8 for header, _, _ in messages)
    sizes = [0] * len(messages)
    for index, remaining in zip(
        sorted(range(len(messages)), key=lambda i: len(messages[i][1])),
        range(len(messages), 0, -1),
    ):
        sizes[index] = min(len(messages[index][1]), max(1, budget // remaining))
        budget -= sizes[index]
    entries = []
    for i, ((header, text, files), size) in enumerate(zip(messages, sizes), 1):
        entries.append((header, clip(text, size)))
        actions = []
        if len(text) > size:
            actions.append(
                b(
                    f"Читать целиком · №{i}",
                    "full_message",
                    key,
                    header,
                    text,
                    0,
                    latest,
                )
            )
        if len(files) == 1:
            actions.append(
                b(f"📎 {files[0][0]} · №{i}", "attachment", key, files[0][1])
            )
        elif files:
            actions.append(
                b(f"📎 Вложения ({len(files)}) · №{i}", "attachments", key, files)
            )
        if actions:
            rows.append(actions)
    return entries


class Catalog:
    ACTIONS = frozenset(
        {
            *TITLES,
            "page",
            "profile",
            "timezone",
            "chat",
            "deal",
            "lot",
            "inventory",
            "prices",
            "full_message",
            "attachments",
        }
    )

    def __init__(self, db, api, replies, forum):
        self.db = db
        self.api = api
        self.replies = replies
        self.forum = forum
        self.cached_reviews = None
        self.profile = SellerProfile(db, api)

    def remember_lots(self, items):
        names = self.db.get("lot_names", {})
        tracked = {key for key, _ in self.db.inventory()}
        updated = {key: value for key, value in names.items() if key in tracked}
        for item in items:
            if item.get("name"):
                self.db.remember("lot", item["id"], lot=item["name"])
                updated[item["id"]] = clip(" ".join(item["name"].split()), 54)
        if updated != names:
            self.db.set("lot_names", updated)

    def inventory(self, page=0):
        items = self.db.inventory()
        names = self.db.get("lot_names", {})
        last = max(0, (len(items) - 1) // 8)
        page = min(max(0, page), last)
        rows = []
        for key, count in items[page * 8 : page * 8 + 8]:
            title = names.get(key) or key
            rows.append(
                [
                    b(f"{count} шт. · {clip(title, 37)}", "lot", key),
                    b("＋ Пополнить", "ask", "stock", key),
                ]
            )
        nav = []
        if page:
            nav.append(b("‹ Назад", "inventory", page - 1))
        nav.append(b("↻ Обновить", "inventory", page))
        if page < last:
            nav.append(b("Дальше ›", "inventory", page + 1))
        return (
            "📚  Склад",
            Card(
                "Сначала лоты с наименьшим остатком."
                if items
                else "Откройте лот и нажмите «Пополнить склад».",
                fields=(
                    ("В наличии", sum(n for _, n in items)),
                    ("Без остатка", sum(n == 0 for _, n in items)),
                ),
                note="Зарезервированные позиции исключены.",
            ),
            rows + [nav, [b("Все лоты", "items"), *HOME]],
        )

    async def listing(self, kind, key="", after=None):
        rows = []
        entries = []
        messages = []
        offset = self.profile.offset
        # Capture before the request, including an empty inbox. A newer event
        # must not silently become the target of an older reply button.
        latest = self.db.latest_incoming(key) if kind == "messages" else None
        try:
            data = await self.api.call(kind, key=key, after=after)
        except Failure as exc:
            if kind != "reviews" or str(exc) == "auth":
                raise
            if not self.db.get("reviews_error"):
                self.db.set("reviews_error", int(time.time()))
            note = "Попробуйте ещё раз позже."
            if not after and self.cached_reviews:
                stamp, entries = self.cached_reviews
                note = f"Показаны данные за {stamp} UTC."
            return (
                TITLES[kind],
                Card("Не удалось обновить отзывы.", note=note, entries=tuple(entries)),
                [[b("Повторить", "page", kind, key, after)], HOME],
            )
        unread = 0
        for obj in data["items"]:
            ident = obj["id"]
            if kind == "items":
                rows.append(
                    [b(f"{clip(label(obj), 32)}  ·  {money(obj)}", "lot", ident)]
                )
            elif kind == "chats":
                name = buyer_name(obj, self.api.account)
                self.replies.remember(ident, name)
                count = obj.get("unreadMessagesCounter") or 0
                unread += count
                marker = f"🔵 {count}  " if count else ""
                last = obj.get("lastMessage") or {}
                snippet = last.get("text") or (
                    "📎 Вложение" if media.links(last) else ""
                )
                caption = marker + clip(name, 23)
                if snippet:
                    caption += "  ·  " + snippet
                rows.append([b(caption, "chat", ident)])
            elif kind == "deals":
                self.db.remember_deal(obj)
                product = label(obj.get("item") or {})
                marker = "⚠️ " if obj.get("hasProblem") else ""
                rows.append([b(f"{marker}{state(obj)}  ·  {product}", "deal", ident)])
            elif kind == "reviews":
                entries.append(
                    (
                        f"{stars(obj)}   {clip(person(obj.get('creator')), 24)}",
                        clip(obj.get("text") or "Без комментария", 218),
                    )
                )
            else:
                user = obj.get("user") or {}
                author = "Вы" if user.get("id") == self.api.account else person(user)
                if (
                    user.get("id")
                    and user["id"] != self.api.account
                    and user.get("username")
                ):
                    self.replies.remember(key, author)
                stamp = when(obj.get("createdAt"), offset)
                number = len(data["items"]) - len(messages)
                header = f"№{number}  {clip(author, 24)}" + (
                    "  ·  " + stamp if stamp else ""
                )
                files = media.attachments(obj)
                body = "\n".join(filter(None, (media.summary(files), obj.get("text"))))
                messages.append((header, body or "Событие чата", files))
        lead = ""
        note = ""
        if not data["items"]:
            lead = "Здесь пока пусто."
        elif kind == "chats":
            lead = (
                f"Непрочитанных на странице  ·  {unread}"
                if unread
                else "Выберите диалог, чтобы ответить."
            )
        elif kind == "items":
            lead = "Откройте лот, чтобы настроить цену, склад и выдачу."
        elif kind == "deals":
            lead = "Выберите сделку, чтобы увидеть детали заказа."
        if kind == "reviews":
            if self.db.get("reviews_error"):
                self.db.set("reviews_error", None)
            if not after:
                self.cached_reviews = (
                    time.strftime("%d.%m в %H:%M", time.gmtime()),
                    entries,
                )
        heading = TITLES[kind]
        if kind == "items":
            self.remember_lots(data["items"])
            rows.insert(0, [b("＋ Создать лот", "new_lot"), b("📚 Склад", "inventory")])
        if kind == "chats":
            rows.insert(0, [b(f"📥 Ждут ответа  ·  {self.db.inbox_count()}", "inbox")])
            pins = self.db.get("pins", {})
            tools = [b("⚡ Быстрые ответы", "quick")]
            if pins:
                tools.insert(0, b(f"📌 Закреплённые · {len(pins)}", "pins"))
            rows.append(tools)
        if kind == "messages":
            heading = "💬  " + self.replies.recipient(key)
            messages.reverse()
            entries = chat_entries(messages, key, latest, rows)
            extra = [b("⚡ Быстрые ответы", "quick", key, latest)]
            pinned = key in self.db.get("pins", {})
            extra.append(
                b("Открепить" if pinned else "📌 Закрепить", "pin", key, not pinned)
            )
            topic = self.forum.topic_link(key)
            if topic:
                links = [b("Открыть тему ↗", "url", topic)]
                order = self.forum.orders.latest(self.forum.group, key)
                if order:
                    links.append(b("Последний заказ", "deal", order["deal"]))
                rows.insert(0, links)
            rows.insert(0, extra)
            rows.insert(
                0,
                [
                    b("📎 Ответить", "ask", "reply", key, latest),
                    b("Прочитано", "confirm", "read", key),
                ],
            )
            if latest and not after:
                rows.insert(
                    2,
                    [
                        b("✓ Разобрано", "dismiss_chat", key, latest),
                        b("Ждут ответа", "inbox"),
                    ],
                )
            if any(when(obj.get("createdAt")) for obj in data["items"]):
                note = "Время указано по " + offset_name(offset) + "."
        nav = []
        if after:
            nav.append(b("К началу", "page", kind, key))
        else:
            nav.append(b("↻ Обновить", "page", kind, key))
        if data.get("next"):
            nav.append(
                b(
                    "Ранее ›" if kind == "messages" else "Дальше ›",
                    "page",
                    kind,
                    key,
                    data["next"],
                )
            )
        rows.append(nav)
        if kind == "messages":
            rows.append([b("‹ Чаты", "chats"), *HOME])
        else:
            rows.append(HOME)
        return heading, Card(lead, note=note, entries=tuple(entries)), rows

    async def view(self, action, *args):
        db = self.db
        call = self.api.call
        if action == "attachments":
            key, files = args
            return (
                "📎  Вложения",
                self.replies.recipient(key),
                [
                    [b(f"{i} · {kind}", "attachment", key, url)]
                    for i, (kind, url) in enumerate(files, 1)
                ]
                + [[b("‹ Чат", "chat", key)], HOME],
            )
        if action == "full_message":
            key, author, text, offset, latest = args
            nav = []
            if offset > 0:
                nav.append(
                    b(
                        "‹ Назад",
                        "full_message",
                        key,
                        author,
                        text,
                        offset - 1500,
                        latest,
                    )
                )
            if offset + 1500 < len(text):
                nav.append(
                    b(
                        "Дальше ›",
                        "full_message",
                        key,
                        author,
                        text,
                        offset + 1500,
                        latest,
                    )
                )
            return (
                "💬  " + author,
                Card(quote=text[offset : offset + 1500]),
                [
                    *([nav] if nav else []),
                    [
                        b("📎 Ответить", "ask", "reply", key, latest),
                        b("‹ Чат", "chat", key),
                    ],
                    HOME,
                ],
            )
        if action == "profile":
            return await self.profile.view(*args)
        if action == "timezone":
            return self.profile.settings(*args)
        if action in TITLES:
            return await self.listing(action)
        if action == "page":
            return await self.listing(*args)
        if action == "chat":
            return await self.listing("messages", args[0])
        if action == "deal":
            d = await call("deal", key=args[0])
            if not d or d.get("id") != args[0]:
                raise ValueError()
            db.remember_deal(d)
            rows = []
            if d.get("chat"):
                chat = d["chat"]["id"]
                # /order can upgrade an existing card with the fresh links from this read.
                if (
                    len(args) > 1
                    and args[1] == self.forum.group
                    and d.get("id") == args[0]
                ):
                    current = self.forum.orders.latest(args[1], chat)
                    if current and current["deal"] == args[0]:
                        await self.forum.order_event(d)
                links = [b("Чат", "chat", chat)]
                card = self.forum.topic_link(chat, args[0])
                if card:
                    links.append(b("К карточке в теме ↗", "url", card))
                rows.append(links)
            sale = d.get("direction") == "OUT"
            item = d.get("item") or {}
            if (
                sale
                and d.get("status") == "PAID"
                and d.get("hasProblem") is False
                and not db.action("refund:" + args[0])
            ):
                rows.append([b("Отметить отправленным", "confirm", "sent", args[0])])
                if not db.refund_blocked(args[0]):
                    rows.append([b("Выдать со склада", "confirm", "deliver", args[0])])
                elif db.action("delivery:" + args[0]):
                    rows.append([b("Проверить выдачу", "check", "delivery:" + args[0])])
            facts = [("Статус", state(d)), ("Стоимость", money(item))]
            other = d.get("user") if sale else item.get("user")
            if other:
                facts.append(("Покупатель" if sale else "Продавец", person(other)))
            if d.get("createdAt"):
                facts.append(("Дата, UTC", when(d.get("createdAt"))))
            return (
                "📦  "
                + (
                    "Продажа"
                    if sale
                    else "Покупка"
                    if d.get("direction") == "IN"
                    else "Сделка"
                ),
                Card(
                    label(item),
                    tuple(facts),
                    note="Во время спора выдача приостановлена."
                    if d.get("hasProblem")
                    else "",
                ),
                rows + [[b("‹ Сделки", "deals"), *HOME]],
            )
        if action == "inventory":
            return self.inventory(*args)
        if action == "lot":
            key = args[0]
            lot = await call("item", key=key)
            self.remember_lots([lot])
            product = db.get("products", {}).get(key)
            priority = db.get("priorities", {}).get(key)
            facts = [
                ("Статус", state(lot)),
                ("Цена", money(lot)),
                ("На складе", f"{db.count(key)} шт."),
            ]
            if lot.get("viewsCounter") is not None:
                facts.append(("Просмотры", lot["viewsCounter"]))
            if priority:
                facts.append(
                    (
                        "Поднятие",
                        f"каждые {priority['minutes']} мин · до {rub(priority['max'])}",
                    )
                )
            detail = Card(
                fields=tuple(facts),
                lead=clip(lot.get("description") or "", 360),
                quote=product or "",
                note="Шаблон выдачи не задан." if not product else "",
            )
            rows = [
                [
                    b("Изменить цену", "ask", "price", key),
                    b("Создать копию", "new_lot", key),
                ],
                [
                    b("Название", "ask", "name", key),
                    b("Описание", "ask", "description", key),
                ],
                [
                    b("Пополнить склад", "ask", "stock", key),
                    b("Шаблон выдачи", "ask", "product", key),
                ],
                [
                    b(
                        flag(db.get("restore_items", {}).get(key)) + " Восстановление",
                        "switch",
                        "restore_items",
                        key,
                    )
                ],
                [b("Настроить поднятие", "prices", key)],
            ]
            if (
                lot.get("mayBePublished") is not False
                and lot.get("status") != "APPROVED"
            ):
                rows.insert(0, [b("Опубликовать", "tariffs", key)])
            if priority:
                rows.append([b("Убрать расписание", "delete", "priorities", key)])
            if product:
                rows.append([b("Убрать шаблон", "delete", "products", key)])
            return "🏷  " + label(lot), detail, rows + [[b("‹ Лоты", "items"), *HOME]]
        if action == "prices":
            prices = await call("priorities", key=args[0])
            return (
                "Приоритет",
                "Выберите вариант. Это только настройка расписания.",
                [
                    [b(f"{label(p)} · {money(p)}", "ask", "priority", args[0], p["id"])]
                    for p in prices
                    if p.get("price") is not None
                ]
                + [[b("К лоту", "lot", args[0]), *HOME]],
            )
        raise ValueError("unknown view")
