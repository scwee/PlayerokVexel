"""Rich Messages via aiogram's extensible Bot API method interface."""

import secrets
import time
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


def button(text, *action):
    return (str(text)[:58], action)


def owner_only(owner, uid, chat_id, kind):
    return owner == uid == chat_id and kind == "private"


def render(title, text):
    header = escape(str(title)[:100], quote=False)
    body = escape(str(text)[:1750], quote=False)
    rich = (
        f"<h2>{header}</h2>"
        + "".join(f"<p>{line}</p>" for line in body.splitlines() if line)
        + "<hr/><footer>Playerok Vexel</footer>"
    )
    html = f"<b>{header}</b>\n\n{body}\n\n<i>Playerok Vexel</i>"
    return {"html": rich, "skip_entity_detection": True}, html


class UI:
    def __init__(self, bot):
        self.bot = bot
        self.actions = {}
        self.fallback = set()

    def keyboard(self, rows):
        if not rows:
            return None
        now = time.monotonic()
        if len(self.actions) > 1800:
            self.actions = dict(list(self.actions.items())[-900:])
        result = []
        for row in rows:
            buttons = []
            for title, action in row:
                if action and action[0] == "url":
                    buttons.append(InlineKeyboardButton(text=title, url=action[1]))
                    continue
                key = secrets.token_urlsafe(10)
                self.actions[key] = (now + 900, action)
                buttons.append(InlineKeyboardButton(text=title, callback_data=key))
            if buttons:
                result.append(buttons)
        return InlineKeyboardMarkup(inline_keyboard=result)

    def lookup(self, key):
        expiry, action = self.actions.get(key, (0, None))
        if expiry < time.monotonic():
            return None
        if action and action[0] == "apply":
            self.actions.pop(key, None)
        return action

    async def show(self, chat, title, text, rows=None, mid=None):
        keys = self.keyboard(rows)
        rich, html = render(title, text)
        common = dict(chat_id=chat, reply_markup=keys)
        if chat not in self.fallback:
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
                    self.fallback.add(chat)
        kwargs = dict(
            text=html,
            parse_mode="HTML",
            link_preview_options=LinkPreviewOptions(is_disabled=True),
            **common,
        )
        if mid:
            try:
                return await self.bot.edit_message_text(message_id=mid, **kwargs)
            except TelegramBadRequest as exc:
                if "not modified" in exc.message.lower():
                    return
        return await self.bot.send_message(protect_content=True, **kwargs)
