"""One Telegram view model for native rich messages and the HTML fallback."""

import secrets
import time
from dataclasses import dataclass
from html import escape
from typing import Any

from aiogram.exceptions import TelegramBadRequest, TelegramNotFound
from aiogram.methods import TelegramMethod
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)


class RichSend(TelegramMethod[Message]):
    __returning__ = Message
    __api_method__ = "sendRichMessage"
    chat_id: int
    rich_message: dict[str, Any]
    reply_markup: InlineKeyboardMarkup | None = None
    protect_content: bool = True


class RichEdit(TelegramMethod[Message | bool]):
    __returning__ = Message | bool
    __api_method__ = "editMessageText"
    chat_id: int
    message_id: int
    rich_message: dict[str, Any]
    reply_markup: InlineKeyboardMarkup | None = None


def clip(value, limit):
    value = str(value)
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


def button(text, *action):
    return (clip(" ".join(str(text).split()), 58) or "Открыть", action)


def confirm(title, text, *action, back=("home",), submit="Подтвердить"):
    return title, text, [[button(submit, "apply", *action)], [button("Отмена", *back)]]


def button_style(action):
    if not action:
        return None
    if action[0] == "apply":
        return (
            "danger"
            if action[1]
            in (
                "delete",
                "restart",
                "disconnect",
                "reject_plugin",
                "plugin_delete",
                "cleanup_run",
                "delete_shortcut",
                "refund",
                "reconcile_delivery",
            )
            else "success"
        )
    if action[0] in ("stop",):
        return "danger"
    if action[0] in (
        "upload",
        "choose_forum",
        "check_updates",
        "update_source",
        "sync_resume",
        "sync_check",
        "reconnect",
    ) or action[:2] in (("ask", "reply"), ("ask", "shortcut")):
        return "primary"
    return None


def owner_only(owner, uid, chat_id, kind):
    return owner == uid == chat_id and kind == "private"


@dataclass(frozen=True)
class Card:
    """Plain data only. No user-supplied strings are treated as markup."""

    lead: str = ""
    fields: tuple[tuple[str, object], ...] = ()
    quote: str = ""
    note: str = ""
    code: str = ""
    entries: tuple[tuple[str, str], ...] = ()


def render(title, text):
    # Bound visible text even when the input contains astral Unicode characters.
    header = escape(clip(title, 90), quote=False)
    card = text if isinstance(text, Card) else Card(lead=str(text))
    rich = [f"<h3>{header}</h3>"]
    html = [f"<b>{header}</b>"]
    budget = 1790

    def safe(value):
        nonlocal budget
        if budget <= 0:
            return ""
        part = clip(value, budget)
        budget -= len(part) + 4
        return escape(part, quote=False)

    def block(content, tag="p"):
        if not content:
            return
        formatted = content.replace("\n", "<br>") if tag != "pre" else content
        rich.append(f"<{tag}>{formatted}</{tag}>")
        html.append(content if tag == "p" else f"<{tag}>{content}</{tag}>")

    if card.lead:
        block(safe(card.lead))
    facts = []
    for label, value in card.fields:
        if budget < 16:
            break
        facts.append(f"{safe(label)}  ·  <b>{safe(value)}</b>")
    block("\n".join(facts))
    for label, content in card.entries:
        if budget < 16:
            break
        block(f"<b>{safe(label)}</b>\n{safe(content)}")
    if card.quote:
        block(safe(card.quote), "blockquote")
    if card.code:
        block(safe(card.code), "pre")
    if card.note and budget > 0:
        block(f"<i>{safe(card.note)}</i>")
    return {"html": "".join(rich), "skip_entity_detection": True}, "\n\n".join(html)


def durable(action):
    # Positive list only. No forms with user text, media URLs or confirmation arguments.
    if (
        not action
        or len(action) > 4
        or not all(
            v is None or type(v) in (bool, int) or isinstance(v, str) and len(v) <= 128
            for v in action
        )
    ):
        return False
    return action[0] in {
        "home",
        "health",
        "cleanup",
        "profile",
        "inbox",
        "chats",
        "items",
        "lot",
        "chat",
        "deal",
        "deals",
        "reviews",
        "inventory",
        "audit",
        "history",
        "operation",
        "check",
        "cookies",
        "plugins",
        "auto",
        "alerts",
        "pins",
        "quick",
        "sync",
        "help",
        "updates",
        "messages",
    } or action[:2] == ("ask", "reply")


class UI:
    def __init__(self, bot, db=None, owner=None):
        self.db = db
        self.owner = owner
        self.bot = bot
        self.actions = {}
        self.fallback = {}
        self.by_message = {}

    def keyboard(self, rows, *, notification=False):
        if not rows:
            return None
        now = time.monotonic()
        # Bound in-memory actions. lookup also enforces each individual deadline.
        while self.actions:
            oldest = next(iter(self.actions))
            if self.actions[oldest][0] > now and len(self.actions) <= 1800:
                break
            self.actions.pop(oldest)
        result = []
        for row in rows:
            buttons = []
            for title, action in row:
                if action and action[0] == "url":
                    buttons.append(InlineKeyboardButton(text=title, url=action[1]))
                    continue
                # The prefix is part of the stored random key. lookup still checks
                # the complete key and source before opening a fresh message.
                key = ("n." if notification else "") + secrets.token_urlsafe(10)
                self.actions[key] = (
                    now + (300 if action[0] == "apply" else 900),
                    action,
                )
                style = button_style(action)
                options = {"style": style} if style else {}
                buttons.append(
                    InlineKeyboardButton(text=title, callback_data=key, **options)
                )
            if buttons:
                result.append(buttons)
        return InlineKeyboardMarkup(inline_keyboard=result) if result else None

    def lookup(self, key, *, source=None):
        valid_source = source is None or key in self.by_message.get(source, ())
        expiry, action = self.actions.get(key, (0, None))
        if valid_source and action and expiry > time.monotonic():
            if action[0] == "apply":
                self.actions.pop(key, None)
            return action
        if expiry <= time.monotonic():
            self.actions.pop(key, None)
        if source and self.db and source[0] == self.owner:
            saved = self.db.navigation(self.bot.id, *source).get(key)
            if saved and durable(tuple(saved)):
                return tuple(saved)
        return None

    def invalidate(self, chat, mid):
        for key in self.by_message.pop((chat, mid), ()):
            self.actions.pop(key, None)

    def cancel_confirmations(self):
        # Only the owner ever receives callback actions. /cancel also revokes
        # any older confirmation still visible in the conversation.
        for key, (_, action) in tuple(self.actions.items()):
            if action and action[0] == "apply":
                self.actions.pop(key, None)

    async def show(self, chat, title, text, rows=None, mid=None, *, notification=False):
        if rows and any(
            action and action[0] == "apply" for row in rows for _, action in row
        ):
            self.cancel_confirmations()
        keys = self.keyboard(rows, notification=notification)
        callbacks = (
            tuple(
                key.callback_data
                for row in keys.inline_keyboard
                for key in row
                if key.callback_data
            )
            if keys
            else ()
        )
        rich, html = render(title, text)
        try:
            result = await self._send(chat, mid, keys, rich, html)
        except BaseException:
            for key in callbacks:
                self.actions.pop(key, None)
            raise
        if mid:
            self.invalidate(chat, mid)
            if self.db and chat == self.owner:
                self.db.set_navigation(self.bot.id, chat, mid, {})
        message_id = getattr(result, "message_id", None)
        if not isinstance(message_id, int):
            message_id = mid
        if callbacks and message_id:
            if len(self.by_message) >= 500:
                self.invalidate(*next(iter(self.by_message)))
            self.by_message[(chat, message_id)] = callbacks
            if self.db and chat == self.owner:
                saved = {
                    key: self.actions[key][1]
                    for key in callbacks
                    if key in self.actions and durable(self.actions[key][1])
                }
                if saved:
                    self.db.set_navigation(self.bot.id, chat, message_id, saved)
        return result

    async def _send(self, chat, mid, keys, rich, html):
        common = {"chat_id": chat, "reply_markup": keys}
        if self.fallback.get(chat, 0) <= time.monotonic():
            self.fallback.pop(chat, None)
            method = (
                RichEdit(message_id=mid, rich_message=rich, **common)
                if mid
                else RichSend(rich_message=rich, **common)
            )
            try:
                return await self.bot(method)
            except (TelegramBadRequest, TelegramNotFound) as exc:
                reason = exc.message.lower()
                if "not modified" in reason:
                    return
                if "chat not found" in reason or "not enough rights" in reason:
                    raise
                if not mid:
                    self.fallback[chat] = time.monotonic() + 900
        kwargs = dict(
            text=html,
            parse_mode="HTML",
            link_preview_options=LinkPreviewOptions(is_disabled=True),
            **common,
        )
        if mid:
            try:
                return await self.bot.edit_message_text(message_id=mid, **kwargs)
            except (TelegramBadRequest, TelegramNotFound) as exc:
                if "not modified" in exc.message.lower():
                    return
        return await self.bot.send_message(protect_content=True, **kwargs)


HOME = [button("‹ Главное меню", "home")]
