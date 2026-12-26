import asyncio
import importlib.util
import time
from pathlib import Path

from .bridge import Failure
from .config import STATE
from .store import cents, rub


def template(text, **fields):
    # No attribute traversal or format specifiers supplied by a remote user.
    import re

    return re.sub(
        r"\{(buyer|item|deal|product|username)\}",
        lambda m: str(fields.get(m[1], m[0])),
        text,
    )


def sale(deal, account):
    item = deal.get("item") or {}
    return (
        deal.get("direction") == "OUT"
        and deal.get("status") == "PAID"
        and deal.get("hasProblem") is False
        and (item.get("user") or {}).get("id") == account
        and bool(item.get("id") and (deal.get("chat") or {}).get("id"))
    )


def local_plugins():
    return {
        f.stem: f
        for f in (STATE / "plugins").glob("*.py")
        if f.stem.isidentifier() and not f.stem.startswith("_") and not f.is_symlink()
    }


class Engine:
    def __init__(self, db, api, notify):
        self.db = db
        self.api = api
        self.notify = notify
        self.plugins = {}
        self.ready = False
        self.connected = False

    async def once(self, key, kind, item, op, params, cost=0, budget=None):
        if not self.db.begin(key, kind, item, cost, budget):
            return False
        try:
            await self.api.call(op, **params)
        except Exception:
            self.db.finish(key, "check")
            raise
        self.db.finish(key)
        return True

    async def deliver(self, deal_id):
        if not self.db.get("delivery") or self.db.action("delivery:" + deal_id):
            return
        deal = await self.api.call("deal", key=deal_id)
        if not deal or deal.get("id") != deal_id or not sale(deal, self.api.account):
            return
        item = deal["item"]
        code = item["id"]
        rule = self.db.get("products", {}).get(code)
        if not rule or not self.db.get("delivery"):
            return
        content = self.db.reserve(code, deal_id)
        if content is None:
            await self.notify(
                "stock", "Склад пуст", item.get("name") or code, ("lot", code)
            )
            return
        key = "delivery:" + deal_id
        text = template(
            rule,
            product=content,
            buyer=(deal.get("user") or {}).get("username", ""),
            item=item.get("name", ""),
            deal=deal_id,
        )
        try:
            if len(text) > 4000:
                raise Failure("length")
            await self.api.call("deliver", key=deal_id, item=code, text=text)
        except Exception:
            self.db.finish(key, "check")
            raise
        self.db.finish(key, "sent")
        # The Rust bridge re-reads the deal and checks seller, status and disputes.
        await self.api.call("sent", key=deal_id)
        self.db.finish(key)
        await self.notify(
            "stock",
            "Товар выдан",
            f"{item.get('name') or code} · SENT\nОстаток: {self.db.count(code)}",
            ("deal", deal_id),
        )
        if not self.db.count(code):
            await self.notify(
                "stock",
                "Последняя позиция выдана",
                "Автовосстановление приостановлено до пополнения.",
                ("lot", code),
            )

    async def restore(self, deal):
        if (
            not self.db.get("restore")
            or deal.get("direction") != "OUT"
            or deal.get("status")
            not in ("SENT", "CONFIRMED", "CONFIRMED_AUTOMATICALLY")
        ):
            return
        item = (deal.get("item") or {}).get("id")
        if not self.db.get("restore_items", {}).get(item):
            return
        if self.db.blocked("restore", item):
            return
        if item in self.db.get("products", {}) and not self.db.count(item):
            return
        current = await self.api.call("item", key=item)
        if current.get("status") not in ("SOLD", "EXPIRED"):
            return
        if not self.db.get("restore") or not self.db.get("restore_items", {}).get(item):
            return
        if await self.once(
            "restore:" + deal["id"], "restore", item, "restore", {"key": item}
        ):
            await self.notify(
                "lots", "Лот опубликован", current.get("name") or item, ("lot", item)
            )

    async def raise_lots(self):
        if not self.db.get("raise") or not self.ready:
            return
        for item, rule in self.db.get("priorities", {}).items():
            now = int(time.time())
            if now < rule["next"] or self.db.blocked("raise", item):
                continue
            try:
                current = await self.api.call("item", key=item)
                if current.get("status") != "APPROVED":
                    continue
                prices = await self.api.call("priorities", key=item)
                price = next((p for p in prices if p["id"] == rule["id"]), None)
                if not price or price.get("price") is None:
                    continue
                cost = cents(price["price"])
                budget = self.db.get("budget", 0)
                if (
                    not self.db.get("raise")
                    or self.db.get("priorities", {}).get(item) != rule
                ):
                    continue
                if cost > rule["max"] or cost + self.db.spent() > budget or budget <= 0:
                    continue
                if item in self.db.get("products", {}) and not self.db.count(item):
                    continue
                key = f"raise:{item}:{rule['next']}"
                self.db.update(
                    "priorities", item, {**rule, "next": now + rule["minutes"] * 60}
                )
                if await self.once(
                    key,
                    "raise",
                    item,
                    "raise",
                    {"key": item, "priority": rule["id"], "cost": str(price["price"])},
                    cost,
                    budget,
                ):
                    await self.notify(
                        "lots",
                        "Лот поднят",
                        f"{current.get('name') or item} · {rub(cost)}",
                        ("lot", item),
                    )
            except Exception:
                await self.notify(
                    "error",
                    "Поднятие не подтверждено",
                    "Проверьте журнал и состояние лота.",
                    ("lot", item),
                )

    async def message(self, body):
        msg = body["message"]
        user = msg.get("user") or {}
        if (
            not user.get("id")
            or user["id"] == self.api.account
            or msg.get("isBulkMessaging")
        ):
            return
        text = msg.get("text") or ""
        chat = body["chat_id"]
        name = user.get("username") or "Покупатель"
        await self.notify("messages", name, text or "Вложение", ("chat", chat))
        if not self.db.get("reply") or not text:
            return
        command = text.strip().casefold()
        rule = self.db.get("commands", {}).get(command)
        if not rule:
            return
        throttle = f"cooldown:{chat}:{command}"
        if self.db.get(throttle, 0) > time.time():
            return
        self.db.set(throttle, int(time.time()) + 30)
        await self.once(
            "reply:" + msg["id"],
            "reply",
            chat,
            "send",
            {"key": chat, "text": template(rule, username=name)},
        )

    async def event(self, raw):
        kind, body = (raw, {}) if isinstance(raw, str) else next(iter(raw.items()))
        if kind == "Ready":
            self.ready = True
        elif kind == "Connected":
            self.connected = True
        elif kind == "Gap":
            self.connected = False
            await self.notify(
                "error", "Пропуск событий", "SDK выполняет сверку по HTTP."
            )
        elif kind == "Message":
            await self.message(body)
        elif kind.startswith("Deal"):
            if kind == "DealPaid":
                await self.deliver(body["id"])
            if kind in ("DealStatusChanged", "DealUpdated", "DealCreated"):
                await self.restore(body)
            if kind in ("DealPaid", "DealProblem", "DealStatusChanged", "DealCreated"):
                title = {
                    "DealPaid": "Оплата",
                    "DealProblem": "Проблема со сделкой",
                    "DealStatusChanged": "Статус изменён",
                    "DealCreated": "Новая сделка",
                }[kind]
                await self.notify(
                    "deals",
                    title,
                    f"{(body.get('item') or {}).get('name', 'Лот')} · {body.get('status', '')}",
                    ("deal", body["id"]),
                )
        elif kind in ("ItemCreated", "ItemUpdated"):
            await self.notify(
                "lots",
                "Изменение лота",
                body.get("name") or body["id"],
                ("lot", body["id"]),
            )
        elif kind in ("ReviewCreated", "ReviewUpdated"):
            await self.notify(
                "reviews",
                "Отзыв",
                f"★ {body.get('rating', '—')} · {body.get('text') or ''}",
            )
        elif kind == "ReviewsUnavailable":
            await self.notify(
                "error", "Отзывы недоступны", "Сохранён предыдущий снимок."
            )
        if self.db.get("plugins_on"):
            for name, path in local_plugins().items():
                if not self.db.get("plugins", {}).get(name):
                    continue
                try:
                    if name not in self.plugins:
                        spec = importlib.util.spec_from_file_location(name, Path(path))
                        module = importlib.util.module_from_spec(spec)
                        spec.loader.exec_module(module)
                        self.plugins[name] = module
                    await asyncio.wait_for(
                        self.plugins[name].on_event(kind, body, self.notify), 10
                    )
                except Exception:
                    await self.notify("error", "Ошибка плагина", name)

    async def watch(self):
        await self.api.call("listen")
        while True:
            frame = await self.api.events.get()
            if frame is None:
                raise Failure("bridge")
            if "warning" in frame:
                await self.notify("error", "Проверка Playerok", frame["warning"])
                continue
            try:
                await self.event(frame["event"])
            except Exception:
                if frame["key"]:
                    await self.api.call("defer", key=frame["key"])
                await self.notify(
                    "error",
                    "Событие требует сверки",
                    "Проверьте журнал перед повтором.",
                    ("audit",),
                )
                continue
            if frame["key"]:
                await self.api.call("ack", key=frame["key"])

    async def timer(self):
        while True:
            await asyncio.sleep(60)
            await self.raise_lots()
