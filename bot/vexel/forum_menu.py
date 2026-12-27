"""Owner-only setup and controls for the built-in forum integration."""

import asyncio
import re
import secrets
import time

from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    KeyboardButton,
    KeyboardButtonRequestChat,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from .config import HELPER_COUNT, launch_command
from .forum import BACK, TIMEOUT, ForumError
from .ui import Card, confirm
from .ui import button as b

ACTIONS = {
    "sync",
    "sync_helpers",
    "sync_pause",
    "sync_resume",
    "sync_check",
    "sync_copy",
    "sync_disconnect",
    "choose_forum",
    "forum_candidate",
}


class ForumMenu:
    def __init__(self, forum):
        self.forum = forum
        self.bot = forum.bot
        self.owner = forum.owner
        self.picker = None

    async def choose(self):
        if self.forum.group:
            raise ForumError("Сначала отключите прежнюю группу.")
        if len(self.forum.helpers) != HELPER_COUNT:
            raise ForumError("Завершите настройку помощников в терминале.")
        request_id = secrets.randbelow(2**31)
        request = KeyboardButtonRequestChat(
            request_id=request_id,
            chat_is_channel=False,
            chat_is_forum=True,
            chat_has_username=False,
            bot_is_member=True,
            request_title=True,
        )
        keyboard = ReplyKeyboardMarkup(
            keyboard=[
                [KeyboardButton(text="Выбрать закрытую группу", request_chat=request)],
                [KeyboardButton(text="/cancel")],
            ],
            resize_keyboard=True,
            one_time_keyboard=True,
        )
        await self.bot.send_message(
            self.owner,
            "Нажмите «Выбрать закрытую группу» под полем ввода. Выбор действует 5 минут.",
            reply_markup=keyboard,
        )
        self.picker = (request_id, time.monotonic() + 300)

    def matches(self, shared):
        return bool(
            self.picker
            and shared.request_id == self.picker[0]
            and time.monotonic() < self.picker[1]
        )

    async def dismiss(self, checking=False):
        if not self.picker:
            return None
        self.picker = None
        try:
            status = await self.bot.send_message(
                self.owner,
                "Проверяю доступ к группе…" if checking else "Выбор группы отменён.",
                reply_markup=ReplyKeyboardRemove(),
            )
            return status.message_id
        except (TelegramAPIError, OSError, asyncio.TimeoutError):
            return None

    def summary(self):
        forum = self.forum
        db = forum.db
        binding = forum.binding
        fields = [("Синхронизация", forum.status)]
        rows = []
        code = ""
        if forum.group:
            fields.extend(
                [("Группа", binding["title"]), ("Темы", db.topic_count(forum.group))]
            )
            pending = forum.pending
            if pending:
                fields.append(("Ждут обновления", pending))
            if forum.enabled:
                if binding.get("problem"):
                    lead = binding["problem"]
                    note = "После успешной проверки работа продолжится автоматически."
                else:
                    lead = "После оплаты бот создаёт одну тему на чат. Команда /order в теме откроет последний заказ в личке."
                    note = "Ваш текст, фото, PDF и TXT до 5 МиБ сразу уходят покупателю. Команды и пересылки остаются в группе."
                rows.append(
                    [b("Проверить доступ", "sync_check"), b("⏸ Пауза", "sync_pause")]
                )
                rows.append(
                    [
                        b(
                            ("🟢" if db.get("forum_copy") else "⚪")
                            + " Копии в личный чат",
                            "sync_copy",
                        )
                    ]
                )
            else:
                lead = "Переписка остаётся в личной панели."
                note = "После возобновления новые сообщения снова появятся в темах."
                rows.append([b("▶ Возобновить", "sync_resume")])
            rows.append(
                [b("Помощники", "sync_helpers"), b("Отключить", "sync_disconnect")]
            )
        else:
            fields.append(("Помощники", f"{len(forum.helpers)} из {HELPER_COUNT}"))
            lead = "После оплаты бот откроет тему с карточкой заказа. Ваш ответ из темы сразу уйдёт покупателю."
            if len(forum.helpers) == HELPER_COUNT:
                note = (
                    "Включите темы в закрытой группе. Добавьте основного бота и четырёх помощников "
                    "в администраторы. Помощникам разрешите управлять темами."
                )
                rows.extend(
                    [
                        [b("Выбрать группу", "choose_forum")],
                        [b("Мои помощники", "sync_helpers")],
                    ]
                )
            else:
                note = "Остановите бота, добавьте четырёх помощников в терминале и запустите снова. Токены в чат не отправляйте."
                code = launch_command("helpers")
        rows.extend([[b("‹ Плагины", "plugins"), b("Главное меню", "home")]])
        return (
            "💬  Чаты в группе",
            Card(lead, tuple(fields), note=note, code=code),
            rows,
        )

    async def view(self, action, *args):
        forum = self.forum
        if action == "sync_helpers":
            try:
                primary, names = await asyncio.wait_for(
                    asyncio.gather(self.bot.me(), forum.identities()), TIMEOUT
                )
            except asyncio.TimeoutError as exc:
                raise ForumError(
                    "Помощники не ответили. Повторите проверку позже."
                ) from exc
            username = primary.username
            main = (
                "@" + username if isinstance(username, str) and username else "Этот бот"
            )
            fields = [
                ("Основной", main),
                *((f"Помощник {i}", name) for i, name in enumerate(names, 1)),
            ]
            rows = []
            for index, (label, name) in enumerate(fields):
                if not re.fullmatch(r"@[a-zA-Z0-9_]{5,32}", name):
                    continue
                rights = "manage_topics" if index else "manage_chat"
                rows.append(
                    [
                        b(
                            "＋ " + label + "  ·  " + name,
                            "url",
                            f"https://t.me/{name[1:]}?startgroup&admin={rights}",
                        )
                    ]
                )
            if not forum.group:
                rows.append([b("Выбрать группу", "choose_forum")])
            rows.append(BACK)
            return (
                "🤝  Помощники",
                Card(
                    "Добавьте всех пятерых в одну закрытую группу с темами.",
                    tuple(fields),
                    note="Подтвердите права администратора. Помощникам разрешите управлять темами.",
                ),
                rows,
            )
        if action == "choose_forum":
            await self.choose()
            return (
                "Выбор группы",
                Card(
                    "Выберите группу с помощью клавиатуры под полем ввода.",
                    note="Нет кнопки выбора? Отправьте /connect от своего имени в нужной группе.",
                ),
                [[b("Отмена", "sync")]],
            )
        if action in ("forum_candidate", "sync_resume"):
            group = args[0] if action == "forum_candidate" else forum.group
            if (forum.group and group != forum.group) or (
                action == "forum_candidate" and forum.group
            ):
                raise ForumError("Сначала отключите прежнюю группу.")
            if str(group) in forum.db.get("chats", {}):
                raise ForumError(
                    "Для переписки нужна отдельная группа. Уберите её из обычных уведомлений."
                )
            title = await forum.inspect(group)
            return confirm(
                "Подключить переписку?",
                Card(
                    "Участники группы увидят сообщения покупателей, товары и суммы заказов.",
                    (("Группа", title), ("Номер", group), ("Помощники", "4 из 4")),
                    note="Ваши сообщения из тем сразу отправятся покупателям без подтверждения.",
                ),
                "connect",
                group,
                back=("sync",),
                submit="Подключить",
            )
        if action == "sync_check" and forum.enabled:
            if await forum.verify(force=True) and forum.pending:
                forum.recover.set()
        if action == "sync_pause":
            forum.disable()
        if action == "sync_copy":
            forum.db.set("forum_copy", not forum.db.get("forum_copy"))
        if action == "sync_disconnect" and forum.group:
            return confirm(
                "Отключить группу?",
                Card(
                    forum.binding["title"],
                    note="Темы и сообщения останутся в группе. Новые ответы передаваться не будут.",
                ),
                "disconnect",
                forum.group,
                back=("sync",),
                submit="Отключить",
            )
        return self.summary()
