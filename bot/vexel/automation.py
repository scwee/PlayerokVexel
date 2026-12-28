import asyncio
import importlib.util
import logging
import time
from pathlib import Path

from . import media
from .bridge import Failure
from .config import STATE
from .diagnostics import log
from .labels import stars, state, when
from .profile import offset_name, seller_offset
from .store import cents, rub
from .ui import Card

BACKOFF = (5, 15, 30, 60, 120, 300)
RAISE_BACKOFF = (120, 240, 480, 960, 1800)
MANUAL = {
    "auth": "Сессия Playerok истекла. Откройте /cookies в личном чате и нажмите «Изменить куки».",
    "binding": "Аккаунт изменился. Верните прежнюю сессию или укажите отдельную папку данных.",
    "storage": "Проверьте свободное место и доступ к папке данных.",
    "missing": "Не найден файл подключения. Повторите установку в терминале.",
}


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


def delivery_target(deal):
    return {
        "item": deal["item"]["id"],
        "chat": deal["chat"]["id"],
        "buyer": (deal.get("user") or {}).get("id"),
    }


def local_plugins():
    folder = STATE / "plugins"
    if folder.is_symlink():
        return {}
    return {
        f.stem: f
        for f in folder.glob("*.py")
        if f.stem.isidentifier()
        and not f.stem.startswith("_")
        and not f.is_symlink()
        and f.is_file()
    }


class Engine:
    def __init__(self, db, api, notify, forum=None, replies=None, login=None):
        self.db = db
        self.api = api
        self.notify = notify
        self.forum = forum
        self.replies = replies
        self.login = login
        self.last_event = None
        self.draining = False
        self.event_lock = asyncio.Lock()
        self.timer_lock = asyncio.Lock()
        self.plugins = {}
        self.ready = False
        self.connected = False
        self.problem = None
        self.retry_at = None
        self.retry = asyncio.Event()

    async def drain(self, commit=None):
        """Finish both the current event (including ACK) and any paid operation."""
        if commit is None:
            self.draining = True
        async with self.timer_lock, self.event_lock:
            if commit is not None:
                commit()
                self.draining = True

    async def warn(self, key, title, text, action=None):
        flag = "outage:" + key
        if self.db.get(flag):
            return
        self.db.set(flag, True)
        await self.notify("error", title, text, action)

    async def recover(self, key, text, action=("health",)):
        flag = "outage:" + key
        if self.db.get(flag):
            self.db.set(flag, False)
            log("recovered")
            await self.notify("error", "✅  Работа восстановлена", text, action)

    async def once(self, key, kind, item, op, params, cost=0, budget=None):
        if self.problem:
            raise Failure("offline")
        if not self.db.begin(key, kind, item, cost, budget):
            return False
        with self.db.performing(key):
            await self.api.call(op, **params)
        return True

    async def deliver(self, deal_id, expected=None):
        if not self.db.get("delivery") or self.db.refund_blocked(deal_id):
            return False
        deal = await self.api.call("deal", key=deal_id)
        if not deal or deal.get("id") != deal_id or not sale(deal, self.api.account):
            return False
        target = delivery_target(deal)
        if expected is not None and target != expected:
            return False
        self.db.remember_deal(deal)
        item = deal["item"]
        code = item["id"]
        rule = self.db.get("products", {}).get(code)
        if not rule or not self.db.get("delivery"):
            return False
        content = self.db.reserve(code, deal_id)
        if content is None:
            await self.notify(
                "stock", "Склад пуст", item.get("name") or code, ("lot", code)
            )
            return False
        key = "delivery:" + deal_id
        text = template(
            rule,
            product=content,
            buyer=(deal.get("user") or {}).get("username", ""),
            item=item.get("name", ""),
            deal=deal_id,
        )
        with self.db.performing(key):
            if len(text) > 4000:
                raise Failure("length")
            await self.api.call("deliver", key=deal_id, text=text, **target)
            self.db.finish(key, "sent")
            # The Rust bridge re-reads the deal and checks seller, status and disputes.
            await self.api.call("sent", key=deal_id)
        await self.notify(
            "stock",
            "✅  Товар отправлен",
            f"{item.get('name') or code}\nОстаток на складе · {self.db.count(code)}",
            ("deal", deal_id),
        )
        if not self.db.count(code):
            await self.notify(
                "stock",
                "Последняя позиция выдана",
                "Автовосстановление приостановлено до пополнения.",
                ("lot", code),
            )
        return True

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
        if self.db.blocked("restore", item) or self.db.blocked("publish", item):
            return
        if item in self.db.get("products", {}) and not self.db.count(item):
            return
        current = await self.api.call("item", key=item)
        self.db.remember("lot", item, lot=current.get("name"))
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
        cooldown = self.db.get("raise_backoff") or {}
        if time.time() < cooldown.get("until", 0):
            return
        checked = False
        for item, rule in self.db.get("priorities", {}).items():
            if self.draining or not self.ready or not self.db.get("raise"):
                break
            now = int(time.time())
            if now < rule["next"] or self.db.blocked("raise", item):
                continue
            try:
                current = await self.api.call("item", key=item)
                self.db.remember("lot", item, lot=current.get("name"))
                checked = True
                if current.get("status") != "APPROVED" or not self.ready:
                    continue
                prices = await self.api.call("priorities", key=item)
                price = next((p for p in prices if p["id"] == rule["id"]), None)
                if not price or price.get("price") is None:
                    continue
                cost = cents(price["price"])
                budget = self.db.get("budget", 0)
                if (
                    not self.ready
                    or not self.db.get("raise")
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
                    await self.recover(
                        "raise:" + item, "Поднятие лота снова работает.", ("lot", item)
                    )
                    await self.notify(
                        "lots",
                        "Лот поднят",
                        f"{current.get('name') or item} · {rub(cost)}",
                        ("lot", item),
                    )
            except Exception as exc:  # noqa: BLE001 - isolate per-lot failures
                reason = (
                    str(exc)
                    if isinstance(exc, Failure)
                    else "network"
                    if isinstance(exc, (OSError, asyncio.TimeoutError))
                    else "invalid"
                )
                if reason in (
                    "network",
                    "bridge",
                    "offline",
                    "limit",
                    "auth",
                    "unknown",
                ):
                    step = min(cooldown.get("attempt", 0), len(RAISE_BACKOFF) - 1)
                    delay = RAISE_BACKOFF[step]
                    self.db.set(
                        "raise_backoff",
                        {"attempt": step + 1, "until": int(time.time()) + delay},
                    )
                    log("raise_paused", level=logging.WARNING, reason=reason)
                    await self.warn(
                        "raise_network",
                        "⏸  Поднятия на паузе",
                        f"Следующая проверка через {delay // 60} мин. Запросы с неизвестным результатом не повторяются. Проверьте /audit.",
                        ("audit",),
                    )
                    return
                await self.warn(
                    "raise:" + item,
                    "Поднятие не подтверждено",
                    "Проверьте журнал и состояние лота.",
                    ("lot", item),
                )

        if cooldown and checked:
            self.db.set("raise_backoff", None)
            await self.recover(
                "raise_network",
                "Проверка расписания поднятий возобновлена.",
                ("items",),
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
        group = self.forum.group if self.forum and self.forum.enabled else None
        if group and self.db.seen(group, chat, msg["id"]):
            return
        if not self.db.incoming(chat, msg["id"], name):
            return
        if self.replies:
            self.replies.remember(chat, name)
        mirrored = False
        if group:
            mirrored = await self.forum.mirror(chat, name, msg, expected_group=group)
        hide_copy = mirrored and not self.db.get("forum_copy")
        if not hide_copy or self.db.get("chats"):
            files = media.attachments(msg)
            offset = seller_offset(self.db)
            stamp = when(msg.get("createdAt"), offset)
            await self.notify(
                "messages",
                "💬  " + name,
                Card(
                    lead=media.summary(files),
                    fields=(("Время", f"{stamp} {offset_name(offset)}"),)
                    if stamp
                    else (),
                    quote=text or ("" if files else "Событие чата"),
                ),
                ("chat", chat, msg["id"]),
                skip_owner=hide_copy,
                attachments=[url for _, url in files],
            )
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

    async def delivery_error(self, deal, error):
        log(
            "delivery_failed",
            level=logging.ERROR,
            reason=str(error) if isinstance(error, Failure) else "unknown",
        )
        record = self.db.action("delivery:" + deal)
        sent = record and record["state"] in ("sent", "done")
        reason = {
            "network": "Прервалась связь с Playerok.",
            "bridge": "Нет связи с модулем Playerok.",
            "length": "Текст выдачи длиннее 4000 символов.",
            "auth": MANUAL["auth"],
            "denied": "Проверьте статус сделки и наличие спора.",
            "limit": "Площадка ограничила частоту запросов.",
            "unknown": "Площадка не подтвердила результат.",
        }.get(
            str(error) if isinstance(error, Failure) else "",
            "Не удалось завершить автовыдачу.",
        )
        await self.notify(
            "error",
            "Товар отправлен · проверьте статус"
            if sent
            else "⚠️  Выдача не подтверждена",
            Card(
                reason,
                code=deal,
                note="Проверьте переписку и /audit. Автоматического повтора не будет.",
            ),
            ("deal", deal),
        )

    async def event(self, raw):
        """Return True when the owner must reconcile a failed delivery."""
        defer = False
        self.last_event = time.monotonic()
        kind, body = (raw, {}) if isinstance(raw, str) else next(iter(raw.items()))
        if kind == "Ready":
            self.ready = True
            log("ready")
            if self.login:
                await self.login.monitor(self)
        elif kind == "Synchronized":
            await self.recover("auth", "Вход в Playerok восстановлен.", ("cookies",))
            await self.recover("sync", "Синхронизация с Playerok возобновлена.")
            if body.get("reviews_available"):
                self.db.set("reviews_error", None)
                await self.recover("reviews", "Отзывы снова доступны.", ("reviews",))
        elif kind == "Connected":
            self.connected = True
            await self.recover("gap", "Соединение с чатом восстановлено.")
        elif kind == "Gap" and body.get("chat_id"):
            await self.notify(
                "error",
                "Возможен пропуск сообщений",
                "Проверьте историю диалога.",
                ("chat", body["chat_id"]),
            )
        elif kind == "Gap":
            self.connected = False
            await self.warn(
                "gap", "Связь прервалась", "Проверяю пропущенные сообщения и сделки."
            )
        elif kind == "Message":
            await self.message(body)
        elif kind.startswith("Deal"):
            self.db.remember_deal(body)
            if kind in ("DealPaid", "DealProblem", "DealStatusChanged", "DealCreated"):
                title = {
                    "DealPaid": "💳  Заказ оплачен",
                    "DealProblem": "⚠️  Открыт спор",
                    "DealStatusChanged": "📦  Статус сделки изменился",
                    "DealCreated": "🛍  Новая сделка",
                }[kind]
                if kind != "DealCreated" or body.get("status") != "PAID":
                    await self.notify(
                        "deals",
                        title,
                        Card(
                            (body.get("item") or {}).get("name") or "Лот",
                            (("Статус", state(body)),),
                        ),
                        ("deal", body["id"]),
                    )
            try:
                if kind == "DealPaid":
                    try:
                        await self.deliver(body["id"])
                    except Exception as exc:  # noqa: BLE001 - keep the payment and plugin path alive
                        defer = True
                        await self.delivery_error(body["id"], exc)
                elif kind in ("DealStatusChanged", "DealUpdated", "DealCreated"):
                    await self.restore(body)
            finally:
                if self.forum and self.forum.enabled:
                    await self.forum.order_event(body, paid=kind == "DealPaid")
        elif kind in ("ItemCreated", "ItemUpdated"):
            self.db.remember("lot", body["id"], lot=body.get("name"))
            await self.notify(
                "lots",
                "Изменение лота",
                body.get("name") or body["id"],
                ("lot", body["id"]),
            )
        elif kind in ("ReviewCreated", "ReviewUpdated"):
            self.db.set("reviews_error", None)
            await self.notify(
                "reviews",
                "⭐  Новый отзыв" if kind == "ReviewCreated" else "⭐  Отзыв изменён",
                Card(stars(body), quote=body.get("text") or "Без комментария"),
                ("reviews",),
            )
        elif kind == "ReviewsUnavailable":
            if not self.db.get("reviews_error"):
                self.db.set("reviews_error", int(time.time()))
            await self.warn(
                "reviews",
                "Отзывы недоступны",
                "Повторю обновление автоматически.",
                ("reviews",),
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
                    await self.recover(
                        "plugin:" + name,
                        "Плагин снова работает · " + name,
                        ("plugins",),
                    )
                except Exception:  # noqa: BLE001 - isolate failures in third-party extensions
                    await self.warn(
                        "plugin:" + name, "Плагин не ответил", name, ("plugins",)
                    )

        return defer

    async def handle_frame(self, frame):
        if "warning" in frame:
            reason = {
                "auth": MANUAL["auth"],
                "renewal": "Не удалось проверить или записать обновление сессии. Проверьте /cookies и доступ к каталогу данных.",
                "limit": "Площадка временно ограничила частоту запросов.",
                "storage": "Не удалось записать данные. Проверьте место на диске.",
            }.get(frame["warning"], "Не удалось получить данные. Проверю ещё раз.")
            renewal = frame["warning"] == "renewal"
            if renewal:
                self.db.set("renewal_failed_at", time.time())
            await self.warn(
                "renewal" if renewal else "sync",
                "Не всё обновилось",
                reason,
                ("cookies",)
                if frame["warning"] in ("auth", "renewal")
                else ("health",),
            )
            return
        try:
            defer = await self.event(frame["event"])
        except Exception:  # noqa: BLE001 - defer unhandled events instead of acknowledging them
            log("event_deferred", level=logging.ERROR)
            if frame["key"]:
                await self.api.call("defer", key=frame["key"])
            await self.warn(
                "defer",
                "Событие требует сверки",
                "Проверьте журнал перед повтором.",
                ("audit",),
            )
        else:
            if frame["key"]:
                await self.api.call("defer" if defer else "ack", key=frame["key"])

    async def watch(self):
        await self.api.call("listen")
        self.problem = None
        self.retry_at = None
        while True:
            frame = await self.api.events.get()
            if frame is None:
                raise Failure("bridge")
            if "fatal" in frame:
                raise Failure(frame["fatal"])
            if frame.get("warning") in ("auth", "storage"):
                raise Failure(frame["warning"])
            if self.draining:
                await asyncio.Future()  # cancelled by shutdown
            async with self.event_lock:
                if not self.draining:
                    await self.handle_frame(frame)

    async def supervise(self, startup_error=None):
        """Recover the stream, never repeat a submitted command."""
        attempt = 0
        while True:
            try:
                if startup_error:
                    reason, startup_error = startup_error, None
                    raise Failure(reason)
                if self.problem:
                    await self.api.open()
                await self.watch()
            except (Failure, OSError, asyncio.TimeoutError, ValueError) as exc:
                if self.ready:
                    attempt = 0
                self.ready = self.connected = False
                reason = str(exc) if isinstance(exc, Failure) else "bridge"
                if isinstance(exc, FileNotFoundError):
                    reason = "missing"
                log("offline", level=logging.WARNING, reason=reason)
                self.problem = MANUAL.get(
                    reason, "Потеряна связь с площадкой. Пробую подключиться заново."
                )
                await self.api.close()
                delay = (
                    None
                    if reason in MANUAL
                    else BACKOFF[min(attempt, len(BACKOFF) - 1)]
                )
                self.retry_at = time.monotonic() + delay if delay is not None else None
                attempt += 1
                self.retry.clear()
                await self.warn(
                    "auth" if reason == "auth" else "sync",
                    "⏸  Магазин не на связи",
                    self.problem,
                    ("cookies",) if reason == "auth" else ("health",),
                )
                try:
                    await asyncio.wait_for(self.retry.wait(), delay)
                except asyncio.TimeoutError:
                    pass
                self.retry_at = None

    async def timer(self):
        while True:
            await asyncio.sleep(60)
            if not self.draining:
                async with self.timer_lock:
                    if not self.draining:
                        if self.login:
                            await self.login.monitor(self)
                        await self.raise_lots()
