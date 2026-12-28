"""Private forum mirror. Only the main bot polls Telegram for owner replies."""

import asyncio
import time
from dataclasses import replace

from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import EditForumTopic
from aiogram.types import LinkPreviewOptions, ReactionTypeEmoji

from . import media
from .bridge import Failure
from .config import HELPER_COUNT
from .forum_orders import ICONS, Order, OrderBook, unpack
from .ui import Card, clip
from .ui import button as b

CHECK_SECONDS = 120
TIMEOUT = 15
BACK = [b("‹ К синхронизации", "sync")]
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
TOPIC_COLORS = (0x6FB9F0, 0x8EEE98, 0xCB86DB, 0xFFD67E)


class TopicSession(AiohttpSession):
    def build_form_data(self, bot, method):
        form = super().build_form_data(bot, method)
        # aiogram 3.18 drops empty strings, but Telegram requires one to clear
        # a previous custom icon when falling back to an emoji in the title.
        if isinstance(method, EditForumTopic) and method.icon_custom_emoji_id == "":
            form.add_field("icon_custom_emoji_id", "")
        return form


class ForumError(Exception):
    """Fixed diagnostics that never include Telegram method or exception details."""

    def __init__(self, message, *, delay=0):
        super().__init__(message)
        self.delay = delay


def respect_limits(results):
    delay = max(
        (err.retry_after for err in results if isinstance(err, TelegramRetryAfter)),
        default=0,
    )
    if delay:
        raise ForumError(
            "Telegram временно ограничил запросы. Проверка продолжится после паузы.",
            delay=delay,
        )


def owner_message(msg, owner):
    return bool(
        msg.from_user
        and msg.from_user.id == owner
        and not msg.from_user.is_bot
        and not msg.sender_chat
        and not msg.via_bot
        and not msg.forward_origin
        and not msg.is_automatic_forward
    )


def buyer_name(chat, account):
    return next(
        (
            p["username"]
            for p in chat.get("participants") or []
            if p.get("id") != account and p.get("username")
        ),
        "Покупатель",
    )


class Forum:
    def __init__(self, bot, helpers, db, api, owner, ui):
        self.bot = bot
        self.helpers = helpers
        self.db = db
        self.api = api
        self.owner = owner
        self.ui = ui
        self.last_check = None
        self.guard = asyncio.Lock()
        self.recover = asyncio.Event()
        self.valid = False
        self.orders = OrderBook(db.db)
        self.icons = None
        self.generation = 0

    @property
    def binding(self):
        return self.db.get("forum") or {}

    @property
    def group(self):
        return self.binding.get("id")

    @property
    def enabled(self):
        return bool(self.binding.get("enabled") and self.group)

    @property
    def active(self):
        return (
            self.enabled
            and self.valid
            and not self.binding.get("problem")
            and getattr(self.api, "offline", False) is not True
        )

    @property
    def pending(self):
        return self.orders.pending_count(self.group) if self.group else 0

    def topic_link(self, chat, deal=None):
        group = self.group
        if not self.active or group >= -(10**12):
            return None
        topic = self.db.topic(group, chat)
        if not topic:
            return None
        url = f"https://t.me/c/{-group - 10**12}/{topic['thread']}"
        if deal:
            card = self.orders.get(group, deal)
            if not card or card["chat"] != chat or not card["mid"] or card["dirty"]:
                return None
            return f"{url}/{card['mid']}"
        return url

    @property
    def status(self):
        if not self.group:
            return "Не подключена"
        if not self.enabled:
            return "Выключена"
        if self.binding.get("problem") or getattr(self.api, "offline", False) is True:
            return "На паузе"
        return "Работает" if self.valid else "Проверка доступа"

    async def identities(self):
        if len(self.helpers) != HELPER_COUNT:
            raise ForumError(
                "Для подключения нужны четыре разных помощника. Настройте их в терминале."
            )
        results = await asyncio.gather(
            *(bot.get_me() for bot in self.helpers), return_exceptions=True
        )
        respect_limits(results)
        names = []
        ids = {self.bot.id}
        for slot, (bot, user) in enumerate(zip(self.helpers, results), 1):
            if isinstance(user, Exception):
                raise ForumError(
                    f"Помощник №{slot} недоступен. Проверьте его токен и соединение."
                )
            if user.id != bot.id or user.id in ids or not user.is_bot:
                raise ForumError(
                    f"Проверьте помощника №{slot}. Для каждого бота нужен свой токен."
                )
            ids.add(user.id)
            names.append("@" + user.username if user.username else f"Помощник №{slot}")
        return names

    async def _private_group(self, group):
        if type(group) is not int or group >= 0:
            raise ForumError("Выберите закрытую группу с темами.")
        try:
            info = await self.bot.get_chat(group)
        except TelegramRetryAfter as exc:
            raise ForumError(
                "Проверка группы временно ограничена. Повторю её позже.",
                delay=exc.retry_after,
            ) from exc
        if info.id != group or info.type != "supergroup" or not info.is_forum:
            raise ForumError("Откройте настройки группы и включите темы.")
        if info.username or info.active_usernames:
            raise ForumError(
                "У группы есть публичная ссылка. Для переписки нужна закрытая группа."
            )
        return clip(" ".join((info.title or "Группа").split()), 64)

    async def _inspect(self, group):
        title = await self._private_group(group)
        member = await self.bot.get_chat_member(group, self.owner)
        if member.status not in ("administrator", "creator"):
            raise ForumError("Владелец бота должен быть администратором группы.")
        me = await self.bot.get_chat_member(group, self.bot.id)
        if me.status != "administrator":
            raise ForumError("Назначьте основного бота администратором группы.")
        names = await self.identities()
        rights = await asyncio.gather(
            *(helper.get_chat_member(group, helper.id) for helper in self.helpers),
            return_exceptions=True,
        )
        respect_limits(rights)
        bad = [
            name
            for name, m in zip(names, rights)
            if isinstance(m, Exception)
            or m.status != "administrator"
            or not getattr(m, "can_manage_topics", False)
        ]
        if bad:
            raise ForumError(
                "Проверьте доступ и право управлять темами у " + ", ".join(bad) + "."
            )
        return title

    async def inspect(self, group):
        delay = self.binding.get("retry_at", 0) - int(time.time())
        if delay > 0:
            raise ForumError(
                "Действует ограничение Telegram. Дождитесь следующей проверки.",
                delay=delay,
            )
        try:
            return await asyncio.wait_for(self._inspect(group), TIMEOUT)
        except TelegramRetryAfter as exc:
            raise ForumError(
                "Проверка группы временно ограничена. Повторю её позже.",
                delay=exc.retry_after,
            ) from exc
        except (TelegramAPIError, OSError, asyncio.TimeoutError) as exc:
            raise ForumError(
                "Не вижу группу. Проверьте подключение и права всех пяти ботов."
            ) from exc

    async def connect(self, group):
        async with self.guard:
            if self.group and group != self.group:
                raise ForumError("Сначала отключите прежнюю группу.")
            if str(group) in self.db.get("chats", {}):
                raise ForumError("Сначала уберите эту группу из обычных уведомлений.")
            title = await self.inspect(group)
            self.db.set(
                "forum",
                {
                    "id": group,
                    "title": title,
                    "enabled": True,
                    "since": int(time.time()),
                },
            )
            self.generation += 1
            self.valid = True
            self.last_check = time.monotonic()
            self.recover.set()

    def disable(self, *, unlink=False):
        self.generation += 1
        self.valid = False
        if self.group:
            if unlink:
                self.orders.forget_pending(self.group)
            self.db.set(
                "forum",
                None if unlink else {**self.binding, "enabled": False, "problem": None},
            )

    async def _pause(self, reason, delay=0):
        self.valid = False
        current = self.binding
        if not current.get("enabled"):
            return
        # Persist an outage before notifying. A restart cannot generate a flood.
        first = not current.get("problem")
        updated = {**current, "problem": reason}
        if delay:
            updated["retry_at"] = int(time.time()) + delay + 1
        if current != updated:
            self.db.set("forum", updated)
        if first:
            try:
                await self.ui.show(
                    self.owner,
                    "⏸  Темы на паузе",
                    Card(
                        reason,
                        note="Панель работает. Новые сообщения пока доступны в «Чатах».",
                    ),
                    [[b("Проверить доступ", "sync_check"), b("Чаты", "chats")]],
                    notification=True,
                )
            except (TelegramAPIError, OSError, asyncio.TimeoutError):
                self.db.set("notify_fail", int(time.time()))

    async def verify(self, *, force=False):
        async with self.guard:
            return await self._verify(force=force)

    async def _verify(self, *, force=False, private=False):
        if not self.enabled:
            return False
        group = self.group
        if self.binding.get("retry_at", 0) > time.time():
            return False
        if (
            not force
            and self.last_check is not None
            and time.monotonic() - self.last_check < CHECK_SECONDS
        ):
            if private and self.active:
                # Changes to a public username need not produce a membership update.
                try:
                    await asyncio.wait_for(self._private_group(group), TIMEOUT)
                except ForumError as exc:
                    await self._pause(str(exc), exc.delay)
                    return False
                except (TelegramAPIError, OSError, asyncio.TimeoutError):
                    await self._pause("Не удалось проверить доступ к закрытой группе.")
                    return False
            return self.active and self.group == group
        self.last_check = time.monotonic()
        try:
            title = await self.inspect(group)
        except ForumError as exc:
            await self._pause(str(exc), exc.delay)
            return False
        if self.group != group or not self.enabled:
            return False
        current = self.binding
        if current.get("problem") or current.get("title") != title:
            self.db.set(
                "forum",
                {
                    **current,
                    "title": title,
                    "problem": None,
                    "retry_at": 0,
                    "since": int(time.time())
                    if current.get("problem")
                    else current["since"],
                },
            )
            self.recover.set()
            if current.get("problem"):
                try:
                    await self.ui.show(
                        self.owner,
                        "✅  Темы снова доступны",
                        "Доступ к группе восстановлен.",
                        [[b("К темам", "sync")]],
                        notification=True,
                    )
                except (TelegramAPIError, OSError, asyncio.TimeoutError):
                    self.db.set("notify_fail", int(time.time()))
        self.valid = True
        return True

    async def monitor(self):
        while True:
            try:
                if self.enabled:
                    await self.verify(force=True)
                self.recover.clear()
                group = self.group
                if self.active:
                    for deal, paid in self.orders.waiting(group):
                        if not self.active or group != self.group:
                            break
                        await self.order_event({"id": deal}, paid=paid, refresh=True)
                        await asyncio.sleep(1)
                while self.active and group == self.group:
                    chat = self.orders.next_chat(group)
                    if not chat or not await self.mirror(
                        chat, "", expected_group=group
                    ):
                        break
                    await asyncio.sleep(1)
            except Exception:  # noqa: BLE001 - a failed monitor must leave the panel running
                await self._pause("Не удалось проверить участников группы.")
            try:
                await asyncio.wait_for(self.recover.wait(), CHECK_SECONDS)
            except asyncio.TimeoutError:
                pass

    async def membership(self, change):
        if change.chat.id != self.group or not self.enabled:
            return
        member = change.new_chat_member
        uid = member.user.id
        if uid not in {self.owner, self.bot.id, *(bot.id for bot in self.helpers)}:
            return
        if member.status not in ("administrator", "creator") or (
            uid not in (self.bot.id, self.owner)
            and not getattr(member, "can_manage_topics", False)
        ):
            async with self.guard:
                await self._pause(
                    "Изменились права участников. Проверьте администраторов и управление темами."
                )
        else:
            await self.verify(force=True)

    async def order_event(self, data, *, paid=False, refresh=False):
        """The list query lacks chat and creation date. Fetch the full deal once."""
        group = self.group
        deal = data.get("id")
        if not self.enabled or not deal:
            return
        old = self.orders.get(group, deal)
        if not refresh:
            # Delivery may reserve stock before the following DealPaid event.
            if (
                not paid
                and not old
                and data.get("status") == "PAID"
                and not data.get("hasProblem")
                and self.db.get("delivery")
            ):
                return
            if data.get("direction") != "OUT" or data.get("status") not in ICONS:
                return
            seller = ((data.get("item") or {}).get("user") or {}).get("id")
            if seller and seller != self.api.account:
                return
            if old and not old["dirty"] and not data.get("chat"):
                previous = unpack(old)
                if (previous.status, previous.problem, previous.slug) == (
                    data["status"],
                    data.get("hasProblem"),
                    (data.get("item") or {}).get("slug") or previous.slug,
                ):
                    return
        if refresh or not (data.get("chat") or {}).get("id"):
            self.orders.queue_lookup(group, deal, paid)
            if not refresh:
                self.recover.set()
                return
            try:
                data = await self.api.call("deal", key=deal)
            except (Failure, OSError, asyncio.TimeoutError):
                return  # The monitor retries the read, never a mutation.
            if data is None:
                self.orders.finish_lookup(group, deal)
                return
            if data.get("id") != deal:
                return
        order = Order.read(data, self.api.account)
        async with self.guard:
            if not self.enabled or group != self.group:
                return
            if order is None:
                self.orders.finish_lookup(group, deal)
                return
            topic = self.db.topic(group, order.chat)
            if not (
                topic
                or self.orders.latest(group, order.chat)
                or paid
                or order.status == "PAID"
            ):
                self.orders.finish_lookup(group, deal)
                return
            delivery = self.db.action("delivery:" + deal)
            if order.status == "PAID" and delivery and delivery["state"] == "done":
                order = replace(order, status="SENT")
            changed = self.orders.save(
                group, order, paid=paid or order.status == "PAID"
            )
            self.orders.finish_lookup(group, deal)
            if changed:
                if refresh:
                    await self._sync(group, order.chat, order.name)
                else:
                    self.recover.set()

    async def _style_topic(self, group, slot, name, emoji, thread=None):
        if self.icons is None:
            try:
                stickers = await asyncio.wait_for(
                    self.bot.get_forum_topic_icon_stickers(), 3
                )
                self.icons = {
                    sticker.emoji.replace("\ufe0f", ""): sticker.custom_emoji_id
                    for sticker in stickers
                    if sticker.emoji and sticker.custom_emoji_id
                }
            except TelegramRetryAfter:
                raise
            except (TelegramAPIError, OSError, asyncio.TimeoutError):
                self.icons = {}
        key = emoji.replace("\ufe0f", "")
        helper = self.helpers[slot]
        while True:
            icon = self.icons.get(key)
            title = name if icon else f"{emoji} {name}"
            try:
                if thread is not None:
                    return await helper.edit_forum_topic(
                        group, thread, name=title, icon_custom_emoji_id=icon or ""
                    )
                options = (
                    {"icon_custom_emoji_id": icon}
                    if icon
                    else {"icon_color": TOPIC_COLORS[slot]}
                )
                return await helper.create_forum_topic(group, name=title, **options)
            except TelegramBadRequest as exc:
                reason = exc.message.lower().replace("_", " ")
                if thread is not None and "not modified" in reason:
                    return
                if not icon or "emoji" not in reason:
                    raise
                # A rejected custom emoji should not interrupt the conversation.
                self.icons.pop(key, None)

    async def _topic(self, group, chat, name, *, recreate=False):
        old = self.db.topic(group, chat)
        if old and not recreate:
            return old
        slot = old["slot"] if old else self.db.topic_count(group) % HELPER_COUNT
        top = self.orders.latest(group, chat)
        if top:
            order = unpack(top)
            name, emoji = order.name, order.icon
        else:
            name, emoji = clip(" ".join(name.split()), 72) or "Покупатель", "💬"
        topic = await self._style_topic(group, slot, name, emoji)
        self.db.link_topic(group, chat, topic.message_thread_id, slot)
        if recreate:
            self.orders.replace_thread(group, chat)
        return self.db.topic(group, chat)

    async def _cards(self, group, chat, topic, *, created=False):
        thread = topic["thread"]
        for row in self.orders.dirty(group, chat):
            if not self.active or group != self.group:
                return
            order = unpack(row)
            if row["current"] and not created:
                await self._style_topic(
                    group, topic["slot"], order.name, order.icon, thread
                )
                if not self.active or group != self.group:
                    return
            text, markup = order.card(self.db, row["token"], history=not row["current"])
            options = dict(
                chat_id=group,
                text=text,
                parse_mode="HTML",
                reply_markup=markup,
                link_preview_options=NO_PREVIEW,
            )
            mid = row["mid"]
            if mid:
                try:
                    await self.bot.edit_message_text(message_id=mid, **options)
                except TelegramBadRequest as exc:
                    reason = exc.message.lower()
                    if "message to edit not found" in reason:
                        mid = None
                    elif "not modified" not in reason:
                        raise
            if not mid:
                message = await self.bot.send_message(
                    message_thread_id=thread, protect_content=True, **options
                )
                mid = message.message_id
            self.orders.posted(group, order.deal, mid)

    async def _send(self, group, chat, name, body=None):
        created = not self.db.topic(group, chat)
        topic = await self._topic(group, chat, name)
        helper = self.helpers[topic["slot"]]
        for attempt in range(2):
            try:
                await self._cards(group, chat, topic, created=created)
                if body and self.active and self.group == group:
                    await helper.send_message(
                        group,
                        body,
                        message_thread_id=topic["thread"],
                        protect_content=True,
                        link_preview_options=NO_PREVIEW,
                    )
                return
            except TelegramBadRequest as exc:
                if attempt:
                    raise
                reason = exc.message.lower()
                if (
                    "message thread not found" in reason
                    or "topic_deleted" in reason
                    or "topic_id_invalid" in reason
                ):
                    topic = await self._topic(group, chat, name, recreate=True)
                    created = True
                elif "topic_closed" in reason or "topic is closed" in reason:
                    await helper.reopen_forum_topic(group, topic["thread"])
                else:
                    raise

    async def mirror(self, chat, name, message=None, *, expected_group=None):
        """An unpaid chat cannot create a topic, even from a legacy pending entry."""
        async with self.guard:
            group = self.group
            if not self.enabled or (
                expected_group is not None and expected_group != group
            ):
                return False
            if not self.db.topic(group, chat) and not self.orders.latest(group, chat):
                return False
            return await self._sync(group, chat, name, message)

    async def _sync(self, group, chat, name, message=None):
        try:
            if message and self.db.seen(group, chat, message["id"]):
                return True
            if not await self._verify(private=True):
                return False
            if not message:
                await asyncio.wait_for(self._send(group, chat, name), TIMEOUT)
            else:
                body = message.get("text") or ""
                urls = media.links(message)
                if urls:
                    body += f"\n📎 Вложений · {len(urls)}"
                if not body.strip():
                    body = "Вложение в чате покупателя"
                for start in range(0, len(body), 2000):
                    if not self.active or self.group != group:
                        return False
                    await asyncio.wait_for(
                        self._send(group, chat, name, body[start : start + 2000]),
                        TIMEOUT,
                    )
                if urls:
                    topic = self.db.topic(group, chat)

                    async def allowed():
                        return (
                            self.group == group
                            and self.active
                            and await self._verify(private=True)
                        )

                    for url in urls:
                        try:
                            await media.forward(
                                self.helpers[topic["slot"]],
                                group,
                                url,
                                thread=topic["thread"],
                                allowed=allowed,
                            )
                        except media.ERRORS:
                            if await allowed():
                                await self._notice(
                                    group,
                                    topic["thread"],
                                    "Не удалось передать вложение. Откройте переписку на Playerok.",
                                )
                            break
                self.db.mark_seen(group, chat, message["id"])
            return self.active and self.group == group
        except TelegramRetryAfter as exc:
            await self._pause(
                "Группа временно ограничила отправку. Проверю доступ позже.",
                exc.retry_after,
            )
        except Exception:  # noqa: BLE001 - fall back to private notifications
            await self._pause(
                "Не получилось обновить тему. Проверьте доступ ботов к группе."
            )
        return False

    async def update_action(self, deal, status=None, *, group=None):
        """Remove the refund button as soon as a local action blocks it."""
        async with self.guard:
            if not self.enabled or (group is not None and group != self.group):
                return
            group = self.group
            row = self.orders.get(group, deal)
            if not row:
                return
            order = unpack(row)
            if status:
                order = replace(order, status=status, problem=False)
            if self.orders.save(group, order, force=True):
                await self._sync(group, order.chat, order.name)

    async def reply(self, msg):
        """Only direct owner messages in a known private forum topic can reach a buyer."""
        if (
            not self.enabled
            or msg.chat.id != self.group
            or msg.chat.type != "supergroup"
            or not msg.is_topic_message
            or not msg.message_thread_id
            or not owner_message(msg, self.owner)
        ):
            return
        text = (msg.text or msg.caption or "").strip()
        if (
            text.startswith("/")
            or msg.forum_topic_created
            or msg.forum_topic_edited
            or msg.forum_topic_closed
            or msg.forum_topic_reopened
        ):
            return
        group = self.group
        thread = msg.message_thread_id
        chat = self.db.topic_chat(group, thread)
        if not chat:
            return
        waiting = self.db.waiting(chat)
        async with self.guard:
            if (
                self.group != group
                or self.db.topic_chat(group, thread) != chat
                or not self.enabled
            ):
                return
            if msg.date.timestamp() < self.binding.get("since", 0):
                return
            if getattr(self.api, "offline", False) is True:
                await self._notice(
                    group, thread, "Не отправлено. Сейчас нет связи с площадкой."
                )
                return
            attachment = {}
            if msg.photo or msg.document:
                try:
                    attachment = await media.telegram(self.bot, media.source(msg))
                except media.ERRORS:
                    await self._notice(
                        group, thread, "Файл не отправлен. " + media.HELP
                    )
                    return
            if (not text and not attachment) or len(text) > 1600:
                if (
                    msg.photo
                    or msg.document
                    or msg.text
                    or msg.audio
                    or msg.voice
                    or msg.video
                    or msg.sticker
                ):
                    await self._notice(
                        group,
                        thread,
                        "Не отправлено. Отправьте текст до 1600 символов.",
                    )
                return
            if not await self._verify(
                private=True
            ) or msg.date.timestamp() < self.binding.get("since", 0):
                await self._notice(
                    group, thread, "Не отправлено. Синхронизация на паузе."
                )
                return
            key = f"topic:{group}:{msg.message_id}"
            if not self.db.begin(key, "reply", chat):
                return
            try:
                with self.db.performing(key):
                    await self.api.call("send", key=chat, text=text, **attachment)
            except (Failure, OSError, asyncio.TimeoutError):
                await self._notice(
                    group,
                    thread,
                    "Отправка не подтверждена. Проверьте чат покупателя перед повтором.",
                )
                return
            if waiting:
                self.db.answered(chat, waiting["latest"])
            try:
                await self.bot.set_message_reaction(
                    group, msg.message_id, reaction=[ReactionTypeEmoji(emoji="👍")]
                )
            except (TelegramAPIError, OSError, asyncio.TimeoutError):
                pass

    async def _notice(self, group, thread, text):
        try:
            await self.bot.send_message(group, text, message_thread_id=thread)
        except (TelegramAPIError, OSError, asyncio.TimeoutError):
            self.db.set("notify_fail", int(time.time()))
