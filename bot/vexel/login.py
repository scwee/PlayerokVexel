"""Owner-only, two-step replacement. A pending session never enters the UI action store."""

import asyncio
import io
import re
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from aiogram.exceptions import TelegramAPIError

from . import credentials
from .cookie_input import BAD, LIMIT, cookies, masked, parse_bytes
from .profile import offset_name
from .store import BindingError, Store
from .ui import HOME, Card
from .ui import button as b

CHANGE = b("Изменить куки", "edit_cookies")
TIMEOUT = 300


def looks_sensitive(text):
    """Stop accidentally pasted session headers from reaching a buyer or a prompt."""
    return bool(
        re.search(
            r"(?im)(?:^|[;\s])(?:token|refresh)\s*=|playerok\.com\t[^\r\n]*\t(?:token|refresh)\t|"
            r'"name"\s*:\s*"(?:token|refresh)"',
            text,
        )
    )


class Buffer(io.BytesIO):
    def write(self, data):
        if self.tell() + len(data) > LIMIT:
            raise ValueError(BAD)
        return super().write(data)


class Login:
    def __init__(self, root, owner, api, ui):
        self.root = root
        self.owner = owner
        self.api = api
        self.ui = ui
        self.pending = None
        self.timer = None
        self.committed = False

    def clear(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        self.pending = None

    def timing(self):
        path = self.root / "session.cookies"
        expiry = {}
        try:
            with path.open(encoding="utf-8-sig") as file:
                for line in file:
                    row = line.split("\t", 6)
                    if len(row) == 7 and row[5] in ("token", "refresh"):
                        stamp = int(row[4])
                        if 0 <= stamp < 253402214400:
                            expiry[row[5]] = stamp
            return path.stat().st_mtime, expiry
        except (ValueError, OSError):
            return None, {}

    async def monitor(self, engine):
        saved, expiry = self.timing()
        if not saved or engine.problem or not engine.ready:
            return
        if engine.db.get("renewal_failed_at", saved) < saved:
            await engine.recover(
                "renewal", "Обновление сессии сохранено.", ("cookies",)
            )
        # A short-lived token is normal while refresh is available.
        key = "refresh" if "refresh" in expiry else "token"
        due = expiry.get(key)
        if due and due < time.time() + 86400:
            when = "истёк" if due <= time.time() else "истекает в течение суток"
            await engine.warn(
                "expiry",
                "🔐  Проверьте сессию",
                f"Срок {key} {when}. Если Playerok не продлит вход, обновите куки.",
                ("cookies",),
            )
        elif due:
            await engine.recover(
                "expiry", "Срок действия сессии продлён.", ("cookies",)
            )

    def menu(self, offset):
        saved, expiry = self.timing()
        zone = timezone(timedelta(minutes=offset))

        def local(stamp):
            if not stamp:
                return "Нет данных"
            return datetime.fromtimestamp(stamp, zone).strftime("%d.%m.%Y %H:%M")

        fields = [("Последнее сохранение", local(saved))]
        for key in ("token", "refresh"):
            due = expiry.get(key)
            fields.append(
                (
                    f"Срок {key}",
                    local(due) + (" · истёк" if due and due <= time.time() else ""),
                )
            )

        return (
            "🔐  Вход в Playerok",
            Card(
                "Время  ·  " + offset_name(offset),
                fields=tuple(fields),
                note="Бот сохраняет обновления от Playerok после сверки продавца. При смене аккаунта склад, история и настройки хранятся отдельно.",
            ),
            [[CHANGE], HOME],
        )

    @staticmethod
    def prompt():
        return (
            "🔐  Новая сессия",
            Card(
                "В течение 5 минут пришлите строку Cookie или файл TXT, JSON либо RTF до 128 КиБ.",
                code="token=…; refresh=…",
                note="Данные пройдут через Telegram. Бот удалит сообщение и скроет значения. Для локального ввода используйте терминал. Отмена — /cancel.",
            ),
            [[b("Отмена", "cookies")]],
        )

    @staticmethod
    def failed(text):
        return "Вход не изменён", text, [[CHANGE], HOME]

    async def remove_source(self, msg):
        """Complete deletion before the cancellable account preview starts."""
        self.clear()
        self.ui.cancel_confirmations()
        try:
            if not await self.ui.bot.delete_message(
                chat_id=self.owner, message_id=msg.message_id
            ):
                raise ValueError()
        except (TelegramAPIError, OSError, asyncio.TimeoutError, ValueError):
            return self.failed(
                "Не удалось удалить сообщение. Удалите его вручную. Проверка не запускалась."
            )

    async def receive(self, msg, mid, deadline):
        self.preview_mid = mid
        if time.monotonic() >= deadline:
            return self.failed("Время ввода истекло. Начните заново.")
        if msg.reply_to_message and msg.reply_to_message.message_id != mid:
            return self.failed("Вы ответили на другое сообщение. Начните заново.")
        try:
            if msg.document:
                doc = msg.document
                if doc.file_size is not None and not 0 < doc.file_size <= LIMIT:
                    return self.failed("Нужен файл до 128 КиБ.")
                with Buffer() as buf:
                    await asyncio.wait_for(
                        self.ui.bot.download(doc, destination=buf), timeout=20
                    )
                    data = parse_bytes(buf.getvalue())
            else:
                data = cookies(msg.text or "")
        except ValueError:
            return self.failed(BAD)
        except (TelegramAPIError, OSError, asyncio.TimeoutError):
            return self.failed("Не удалось загрузить файл из Telegram. Повторите ввод.")
        loading = await self.ui.show(
            self.owner,
            "🔐  Проверяю вход",
            Card("Куки распознаны", code=masked(data)),
            [],
            mid=mid,
        )
        self.preview_mid = getattr(loading, "message_id", mid)
        try:
            candidate = await credentials.preview(data)
            directory = credentials.seller_dir(self.root, self.owner, candidate.account)
        except credentials.LoginError as exc:
            return self.failed(str(exc))
        except (ValueError, sqlite3.Error, OSError):
            return self.failed("Не удалось проверить хранилище продавца.")
        if candidate.account == self.api.account:
            note = "Текущий продавец. Настройки и склад сохранятся."
        elif (directory / "panel.sqlite").exists():
            note = "Другой продавец. Загрузятся его прежние настройки и склад."
        else:
            note = "Новый продавец. Склад будет пустым, автоматизация выключена. Данные прежнего продавца сохранятся."
        code = secrets.token_urlsafe(12)
        self.pending = (code, time.monotonic() + TIMEOUT, candidate)
        self.timer = asyncio.get_running_loop().call_later(TIMEOUT, self.clear)
        return (
            "🔐  Проверьте аккаунт",
            Card(
                fields=candidate.fields(),
                code=candidate.mask,
                note=note + " Подтвердите вход в течение 5 минут. Бот перезапустится.",
            ),
            [[b("Подтвердить вход", "apply", "login", code), CHANGE]],
        )

    async def confirm(self, code, engine):
        pending = self.pending
        self.clear()
        if not pending or pending[0] != code or pending[1] <= time.monotonic():
            return self.failed("Подтверждение устарело. Введите куки заново.")
        prior = pending[2]
        try:
            candidate = await credentials.preview(prior.data, expected=prior.account)
            if candidate.account != prior.account:
                raise credentials.LoginError("binding")
            if candidate.account != self.api.account:
                directory = credentials.seller_dir(
                    self.root, self.owner, candidate.account
                )
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                Store(
                    directory / "panel.sqlite", self.owner, candidate.account
                ).db.close()
            await engine.drain(lambda: candidate.save(self.root, self.owner))
        except credentials.LoginError as exc:
            return self.failed(str(exc))
        except (BindingError, sqlite3.Error, ValueError, OSError):
            return self.failed(
                "Проверьте доступ к хранилищу продавца. Сессия не заменена."
            )
        self.committed = True
        return (
            "✅  Вход подтверждён",
            Card(
                candidate.username,
                note="Перезапускаю бота. После подключения откроется главное меню.",
            ),
            [],
        )
