import asyncio
import time
from decimal import InvalidOperation

from aiogram import Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, Message

from . import __version__, lots, media
from .automation import Engine, local_plugins
from .bridge import Failure
from .catalog import Catalog
from .config import STATE, launch_command
from .forum import Forum, ForumError, owner_message
from .forum_menu import ACTIONS as FORUM_ACTIONS
from .forum_menu import ForumMenu
from .journal import Journal
from .labels import duration, flag, money
from .login import Login, looks_sensitive
from .plugins import PluginError, discard, inbox_files, queued, receive
from .refunds import Refunds
from .replies import Replies
from .store import cents, rub
from .ui import HOME, UI, Card, clip, confirm, owner_only
from .ui import button as b
from .updates import PROJECT_REPO, Updates, repository

BACK = [b("‹ Автоматизация", "auto")]
FEATURES = {
    "reply": "Автоответы",
    "delivery": "Автовыдача",
    "restore": "Восстановление",
    "raise": "Автоподнятие",
    "plugins_on": "Внешние плагины",
}
TOPICS = {
    "messages": "Сообщения",
    "deals": "Сделки",
    "stock": "Склад",
    "lots": "Лоты",
    "reviews": "Отзывы",
    "error": "Ошибки",
}
ERRORS = {
    "offline": "Нет связи с площадкой. Переписка и сделки временно недоступны.",
    "bridge": "Связь прервалась. Перед повтором проверьте журнал.",
    "auth": "Сессия истекла. Откройте /cookies и нажмите «Изменить куки».",
    "binding": "Аккаунт изменился. Проверьте вход через /cookies.",
    "denied": "Действие недоступно. Проверьте актуальный статус.",
    "limit": "Слишком много запросов. Повторите чуть позже.",
    "unknown": "Результат не подтверждён. Сначала проверьте журнал и состояние операции.",
    "invalid": "Проверьте введённые данные.",
    "network": "Соединение прервалось. Проверьте результат перед повтором.",
}


class Panel:
    def __init__(self, bot, owner, db, api, helpers=(), *, root=STATE):
        self.ui = UI(bot)
        self.editor = lots.Editor(api, db, bot)
        self.login = Login(root, owner, api, self.ui)
        self.owner = owner
        self.db = db
        self.api = api
        self.updates = Updates(db, self.ui, owner)
        self.forum = Forum(bot, helpers, db, api, owner, self.ui)
        self.forum_menu = ForumMenu(self.forum)
        self.refunds = Refunds(self.forum)
        self.replies = Replies(db)
        self.journal = Journal(db, api)
        self.engine = Engine(db, api, self.notify, self.forum, self.replies, self.login)
        self.started = time.monotonic()
        self.catalog = Catalog(db, api, self.replies, self.forum)
        self.restart = asyncio.Event()
        self.profile_job = None
        self.prompt = None
        self.prompt_mid = None
        self.router = Router()
        self.router.message.register(self.message)
        self.router.callback_query.register(self.callback)
        self.router.my_chat_member.register(self.forum.membership)
        self.router.chat_member.register(self.forum.membership)

    async def notify(
        self, topic, title, text, action=None, *, skip_owner=False, attachments=()
    ):
        if topic == "deals":
            self.catalog.profile.cached = None
        chats = self.db.get("chats", {})
        for chat in [self.owner, *map(int, chats)]:
            if chat != self.owner and (topic == "error" or action == ("cookies",)):
                continue
            if chat == self.owner and skip_owner:
                continue
            if topic in self.db.get(f"mute:{chat}", []):
                continue
            if chat != self.owner and str(chat) not in self.db.get("chats", {}):
                continue
            rows = None
            if chat == self.owner:
                captions = {
                    "chat": "Ответить в чате",
                    "lot": "К лоту",
                    "deal": "К сделке",
                    "reviews": "Все отзывы",
                    "audit": "К журналу",
                    "health": "Проверить",
                    "cookies": "Проверить вход",
                    "plugins": "К плагинам",
                }
                rows = (
                    [[b(captions.get(action[0], "Открыть"), *action)]]
                    if action
                    else [HOME]
                )
                if topic == "messages" and action and action[0] == "chat":
                    rows = [
                        [
                            b("Ответить", "ask", "reply", *action[1:]),
                            b("К переписке", "chat", action[1]),
                        ]
                    ]
            try:
                if chat != self.owner and topic == "messages":
                    await self.ui.show(
                        chat, "Новое сообщение", "Откройте личный чат с ботом."
                    )
                else:
                    if chat == self.owner and attachments:
                        for url in attachments:
                            try:
                                await media.forward(
                                    self.ui.bot, chat, url, caption=clip(title, 90)
                                )
                            except media.ERRORS:
                                text = Card(
                                    quote=text.quote,
                                    lead="📎 Вложение доступно в чате Playerok.",
                                )
                                break
                    result = await self.ui.show(chat, title, text, rows)
                    if (
                        chat == self.owner
                        and topic == "messages"
                        and action
                        and len(action) == 3
                        and action[0] == "chat"
                    ):
                        self.db.bind_alert(
                            action[1],
                            action[2],
                            self.ui.bot.id,
                            getattr(result, "message_id", None),
                        )
            except (TelegramAPIError, OSError, asyncio.TimeoutError):
                self.db.set("notify_fail", int(time.time()))

    async def message(self, msg: Message):
        if not owner_message(msg, self.owner):
            return
        text = (msg.text or "").strip()
        if msg.chat.type == "supergroup":
            if looks_sensitive(text) or looks_sensitive(msg.caption or ""):
                return
            command, _, address = text.partition("@")
            if command in ("/connect", "/quick", "/chat", "/order"):
                if (
                    address
                    and address.casefold()
                    != (await self.ui.bot.me()).username.casefold()
                ):
                    return
                if command == "/connect":
                    action = ("forum_candidate", msg.chat.id)
                else:
                    if (
                        not msg.is_topic_message
                        or msg.chat.id != self.forum.group
                        or not self.forum.enabled
                    ):
                        return
                    key = self.db.topic_chat(msg.chat.id, msg.message_thread_id)
                    if not key:
                        return
                    if command == "/order":
                        order = self.forum.orders.latest(msg.chat.id, key)
                        action = (
                            ("deal", order["deal"], msg.chat.id)
                            if order
                            else ("no_order", key)
                        )
                    else:
                        action = (command[1:], key)
                self.prompt = None
                mid = await self.forum_menu.dismiss(checking=True)
                return await self.open(action, mid)
            return await self.forum.reply(msg)
        if not owner_only(self.owner, msg.from_user.id, msg.chat.id, msg.chat.type):
            return
        if msg.chat_shared:
            if not self.forum_menu.matches(msg.chat_shared):
                return
            mid = await self.forum_menu.dismiss(checking=True)
            return await self.open(("forum_candidate", msg.chat_shared.chat_id), mid)
        mid = await self.forum_menu.dismiss()
        routes = {
            "/quick": "quick",
            "/pins": "pins",
            "/inbox": "inbox",
            "/audit": "audit",
            "/sync": "sync",
            "/reviews": "reviews",
            "/notifications": "alerts",
            "/health": "health",
            "/restart": "restart",
            "/updates": "updates",
            "/start": "home",
            "/menu": "home",
            "/cancel": "home",
            "/lots": "items",
            "/stock": "inventory",
            "/chats": "chats",
            "/deals": "deals",
            "/settings": "auto",
            "/help": "help",
            "/status": "profile",
            "/profile": "profile",
            "/cookies": "cookies",
            "/plugins": "plugins",
        }
        if text in routes:
            self.ui.cancel_confirmations()
            self.prompt = None
            return await self.open((routes[text],), mid)
        if self.prompt and self.prompt[1] == ("cookies",):
            deadline, _ = self.prompt
            self.prompt = None
            view = await self.login.receive(msg, self.prompt_mid, deadline)
            return await self.ui.show(self.owner, *view, mid=self.login.preview_mid)
        if looks_sensitive(text) or looks_sensitive(msg.caption or ""):
            self.prompt = None
            return await self.ui.show(
                self.owner,
                "Куки не приняты",
                "Удалите сообщение. Для смены сессии сначала нажмите «Изменить куки».",
                [[b("Изменить куки", "edit_cookies")], HOME],
            )
        if (
            msg.reply_to_message
            and self.prompt
            and msg.reply_to_message.message_id != self.prompt_mid
        ):
            self.prompt = None
            return await self.ui.show(
                self.owner,
                "Ввод отменён",
                "Вы ответили на другое сообщение. Данные не сохранены. Выберите чат заново.",
                [[b("Ждут ответа", "inbox")], HOME],
            )
        if msg.reply_to_message and not self.prompt:
            original = msg.reply_to_message
            sender = original.from_user
            target = None
            if (
                original.chat.id == self.owner
                and sender
                and sender.is_bot
                and sender.id == self.ui.bot.id
            ):
                target = self.db.alert_chat(sender.id, original.message_id)
            if not target:
                return await self.ui.show(
                    self.owner,
                    "Ответ не отправлен",
                    "Выберите последнее уведомление покупателя или откройте переписку.",
                    [[b("Ждут ответа", "inbox"), b("Все чаты", "chats")], HOME],
                )
            if msg.photo or msg.document:
                return await self.open(
                    ("media_reply", target, self.db.latest_incoming(target), msg)
                )
            if not text or len(text) > 1600 or text.startswith("/"):
                return await self.ui.show(
                    self.owner,
                    "Нужен текст ответа",
                    "Ответьте на уведомление текстом до 1600 символов.",
                    [[b("Открыть чат", "chat", target)], HOME],
                )
            return await self.open(("input", ("reply", target), text))
        if self.prompt:
            expires, action = self.prompt
            self.prompt = None
            if action[0] == "editor":
                return await self.open(("lot_input", *action[1:], msg))
            if time.monotonic() > expires:
                again = action if action[0] == "upload" else ("ask", *action)
                return await self.ui.show(
                    self.owner,
                    "Время ввода истекло",
                    Card(
                        "Данные не сохранены. Повторите ввод в течение пяти минут после нажатия кнопки.",
                        note="Удалите исходное сообщение с товаром вручную."
                        if action[0] == "stock"
                        else "",
                    ),
                    [[b("Начать заново", *again)], HOME],
                )
            if action[0] == "reply" and (msg.photo or msg.document):
                return await self.open(("media_reply", *action[1:], msg))
            if action[0] == "upload":
                return await self.upload(msg.document)
            if text:
                if action[0] == "stock":
                    try:
                        await msg.delete()
                    except (TelegramAPIError, OSError, asyncio.TimeoutError):
                        action = (*action, "delete_failed")
                return await self.open(("input", action, text))
            return await self.open(("ask", *action))
        await self.open(("home",), mid)

    async def upload(self, document):
        back = [[b("‹ Плагины", "plugins")], HOME]
        try:
            digest = await receive(self.ui.bot, document)
        except PluginError as exc:
            return await self.ui.show(
                self.owner,
                "Файл отклонён",
                str(exc),
                [[b("Попробовать снова", "upload")], *back],
            )
        except (OSError, TelegramAPIError, asyncio.TimeoutError):
            return await self.ui.show(
                self.owner,
                "Ошибка загрузки",
                "Проверьте соединение и права на папку данных.",
                back,
            )
        name = document.file_name
        self.db.update("plugins", name[:-3], None)
        self.engine.plugins.pop(name[:-3], None)
        await self.ui.show(self.owner, *self.pending_plugin(name, digest))

    @staticmethod
    def pending_plugin(name, digest):
        return (
            "📥  На проверке",
            Card(
                f"{name} пока выключен.",
                quote="Прочитайте код в папке plugin-inbox на сервере. Плагин получит права бота.",
                code=f"{launch_command('approve')} {name} {digest}",
                note="Выполните команду только для доверенного файла. Затем включите его в «Плагинах».",
            ),
            [
                [b("Удалить из очереди", "reject_plugin", name, digest)],
                [b("‹ Плагины", "plugins")],
                HOME,
            ],
        )

    async def callback(self, query: CallbackQuery):
        m = query.message
        if isinstance(m, Message) and m.chat.type == "supergroup":
            source = (
                self.refunds.source(m, query.data)
                if query.from_user.id == self.owner
                else None
            )
            if not source:
                await query.answer(
                    "Нет доступа или карточка устарела.", show_alert=True
                )
                return
            await query.answer("Проверьте заказ в личном чате бота.")
            self.prompt = None
            await self.forum_menu.dismiss()
            return await self.open(("preview_refund", source))
        if not isinstance(m, Message) or not owner_only(
            self.owner, query.from_user.id, m.chat.id, m.chat.type
        ):
            await query.answer("Нет доступа", show_alert=True)
            return
        action = self.ui.lookup(query.data, source=(m.chat.id, m.message_id))
        if not action:
            await query.answer("Кнопка устарела. Откройте /menu", show_alert=True)
            return
        await query.answer()
        self.prompt = None
        await self.forum_menu.dismiss()
        try:
            await self.open(action, m.message_id)
        finally:
            if self.login.committed:
                self.restart.set()
        if action == ("apply", "restart", "bot"):
            await self.engine.drain()
            self.restart.set()

    async def cancel_profile(self):
        if self.profile_job:
            task, _ = self.profile_job
            self.profile_job = None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def open(self, action, mid=None):
        if action[0] not in ("editor", "lot_input", "new_lot") and action[:2] != (
            "apply",
            "draft",
        ):
            self.editor.clear()
        if action[:2] != ("apply", "login"):
            self.login.clear()
        if self.profile_job and action[0] == "profile" and mid is None:
            return
        if self.profile_job and (action[0] == "profile" or self.profile_job[1] == mid):
            await self.cancel_profile()
        if action[0] == "profile" and (
            len(action) > 1 or not self.catalog.profile.fresh
        ):
            if mid:
                self.db.unbind_alert(self.ui.bot.id, mid)
            loading = await self.ui.show(
                self.owner,
                "👤  Профиль",
                "Загружаю историю сделок и баланс…",
                [HOME],
                mid=mid,
            )
            mid = getattr(loading, "message_id", mid)
            # Polling is sequential. Let the owner leave a large history load.
            task = asyncio.create_task(self._load_profile(action, mid))
            self.profile_job = task, mid
            await asyncio.wait([task], timeout=0.5)
            return
        await self._open(action, mid)

    async def _load_profile(self, action, mid):
        try:
            await self._open(action, mid)
        except (TelegramAPIError, OSError, asyncio.TimeoutError):
            self.db.set("notify_fail", int(time.time()))
        finally:
            self.profile_job = None

    async def _open(self, action, mid=None):
        if mid:
            self.db.unbind_alert(self.ui.bot.id, mid)
        try:
            view = await self.route(*action)
        except PluginError as exc:
            view = ("Файл недоступен", str(exc), [[b("‹ Плагины", "plugins")], HOME])
        except ForumError as exc:
            view = (
                "Проверьте подключение",
                str(exc),
                [[b("‹ Чаты в группе", "sync")], HOME],
            )
        except Failure as e:
            rows = []
            if str(e) in ("auth", "binding", "offline"):
                rows.append([b("Вход в Playerok", "cookies")])
            if action[0] in Catalog.ACTIONS and str(e) not in (
                "auth",
                "denied",
                "invalid",
            ):
                rows.append([b("↻ Обновить", *action)])
            if action[0] == "apply" or self.journal.waiting:
                rows.append([b("Проверить журнал", "audit")])
            if action[0] in ("chat", "messages") or self.db.inbox_count():
                rows.append([b("Ждут ответа", "inbox")])
            view = (
                "Не удалось выполнить",
                ERRORS.get(str(e), "Нет подтверждения операции. Проверьте журнал."),
                [*rows, [b("Состояние", "health"), *HOME]],
            )
        except TelegramAPIError:
            view = (
                "Нет доступа",
                "Проверьте номер группы и права ботов и владельца.",
                [HOME],
            )
        except (ValueError, InvalidOperation, KeyError, IndexError, TypeError):
            view = (
                "Проверьте ввод",
                "Данные не сохранены. Повторите действие из меню.",
                [HOME],
            )
        try:
            result = await self.ui.show(self.owner, *view, mid=mid)
        except (TelegramAPIError, OSError, asyncio.TimeoutError):
            if action[0] != "profile":
                self.prompt = None
            raise
        if self.prompt and action[0] != "profile":
            self.prompt_mid = getattr(result, "message_id", mid)

    @property
    def status(self):
        if self.engine.problem:
            return "🔴 Нет связи с площадкой"
        if not self.engine.ready:
            return "🟡 Загружаю данные"
        return "🟢 На связи" if self.engine.connected else "🟢 Проверяю по расписанию"

    def home(self):
        db = self.db
        pending = self.journal.waiting
        enabled = sum(bool(db.get(k)) for k in FEATURES)
        fields = [
            ("На складе", f"{db.stock_total()} шт."),
            (
                "Автоматизация",
                f"{enabled} из {len(FEATURES)}" if enabled else "Выключена",
            ),
        ]
        if self.forum.group:
            fields.append(("Синхронизация", self.forum.status))
        rows = []
        if self.engine.problem:
            rows.append(
                [b("Проверить подключение", "health"), b("Вход в Playerok", "cookies")]
            )
        elif db.get("outage:expiry") or db.get("outage:renewal"):
            rows.append([b("🔐 Проверить сессию", "cookies")])
        waiting = db.inbox_count()
        if waiting:
            rows.append([b(f"📥 Ждут ответа  ·  {waiting}", "inbox")])
        empty = sum(count == 0 for _, count in db.inventory())
        if empty:
            rows.append([b(f"📚 Пополнить склад  ·  {empty}", "inventory")])
        if pending:
            rows.append([b(f"Требуют проверки  ·  {pending}", "audit")])
        if self.forum.binding.get("problem"):
            rows.append([b("⏸ Проверить доступ к группе", "sync")])
        elif waiting_cards := self.forum.pending:
            rows.append([b(f"Карточки ждут обновления  ·  {waiting_cards}", "sync")])
        rows.extend(
            [
                [b("💬 Чаты", "chats"), b("📦 Сделки", "deals")],
                [b("🏷 Лоты", "items"), b("⭐ Отзывы", "reviews")],
                [
                    b("👤 Профиль", "profile"),
                    b("📚 Склад", "inventory")
                    if not empty
                    else b("＋ Создать лот", "new_lot"),
                ],
                [b("⚙️ Настройки", "auto"), b("🔔 Уведомления", "alerts")],
                [b("🧩 Плагины", "plugins"), b("👥 Чаты в группе", "sync")],
                [b("🗂 Журнал", "audit"), b("📊 Состояние", "health")],
                [
                    b(
                        "🔵 Есть обновление"
                        if self.updates.available
                        else "🔄 Обновления",
                        "updates",
                    ),
                    b("❔ Помощь", "help"),
                ],
                [b("🔁 Перезапустить бота", "restart")],
            ]
        )
        return "🦉  Мой магазин", Card(self.status, tuple(fields)), rows

    def health(self):
        db = self.db
        last = self.engine.last_event
        age = (
            duration(time.monotonic() - last) + " назад"
            if last
            else "Жду первое событие"
        )
        enabled = sum(
            bool(db.get("plugins_on") and db.get("plugins", {}).get(n))
            for n in local_plugins()
        )
        rows = []
        notes = []
        if self.engine.problem:
            notes.append(self.engine.problem)
            if self.engine.retry_at:
                wait = max(0, int(self.engine.retry_at - time.monotonic()))
                notes.append(f"Следующая попытка через {wait} с.")
            rows.append([b("Подключиться сейчас", "reconnect")])
            rows.append([b("🔐 Вход в Playerok", "cookies")])
        if db.get("reviews_error"):
            notes.append("Не удалось обновить отзывы в фоне.")
            rows.append([b("Обновить отзывы", "reviews")])
        if db.get("notify_fail"):
            stamp = time.strftime("%d.%m в %H:%M", time.gmtime(db.get("notify_fail")))
            notes.append(f"Последний сбой уведомлений — {stamp} UTC.")
            rows.append([b("Проверить уведомления", "alerts")])
        pending = self.forum.pending
        if pending:
            notes.append(f"Карточки заказов ждут обновления · {pending}")
        if self.forum.binding.get("problem") or pending:
            if self.forum.binding.get("problem"):
                notes.append(self.forum.binding["problem"])
            rows.append([b("Чаты в группе", "sync")])
        rows.extend(
            [
                [b("↻ Обновить", "health"), b("Журнал", "audit")],
                [b("Перезапустить бота", "restart")],
                HOME,
            ]
        )
        return (
            "📊  Состояние",
            Card(
                self.status,
                (
                    ("В работе", duration(time.monotonic() - self.started)),
                    ("Последнее событие", age),
                    ("Синхронизация", self.forum.status),
                    ("Внешние плагины", enabled),
                    ("Требуют проверки", self.journal.waiting),
                    ("Версия", __version__),
                ),
                note="\n".join(notes),
            ),
            rows,
        )

    def group_label(self, key):
        name = self.db.get("chats", {}).get(key)
        return name if isinstance(name, str) else "Группа " + key

    async def route(self, action, *args):
        db = self.db
        if action in ("new_lot", "editor", "lot_input") or (
            action == "apply" and args[0] == "draft"
        ):
            if action == "new_lot":
                self.ui.cancel_confirmations()
                view = await self.editor.start(*args)
            elif action == "editor":
                view = await self.editor.step(*args)
            elif action == "lot_input":
                view = await self.editor.receive(*args)
            else:
                view = await self.editor.save(args[1])
            if self.editor.prompt:
                self.prompt = (time.monotonic() + 300, self.editor.prompt)
            return view
        if action == "tariffs":
            return await lots.tariffs(self.api, *args)
        if action == "publish_preview":
            return lots.publish_preview(*args)
        if action == "attachment":
            chat, url = args
            try:
                await media.forward(
                    self.ui.bot, self.owner, url, caption=self.replies.recipient(chat)
                )
            except media.ERRORS:
                return (
                    "Вложение недоступно",
                    "Откройте оригинал в переписке Playerok.",
                    [[b("К переписке", "chat", chat)], HOME],
                )
            return (
                "📎  Вложение отправлено",
                self.replies.recipient(chat),
                [[b("К переписке", "chat", chat)], HOME],
            )
        if action == "media_reply":
            chat, latest, msg = args
            if latest != db.latest_incoming(chat):
                return self.replies.changed(chat)
            caption = (msg.caption or "").strip()
            try:
                ref = media.source(msg)
                if len(caption) > 1600 or caption.startswith("/"):
                    raise ValueError()
            except ValueError:
                return (
                    "Файл не отправлен",
                    media.HELP,
                    [[b("Повторить", "ask", "reply", chat, latest)], HOME],
                )
            return confirm(
                "Отправить вложение?",
                Card(
                    fields=(
                        ("Получатель", self.replies.recipient(chat)),
                        ("Файл", media.FORMATS[ref[1]]),
                    ),
                    quote=caption,
                ),
                "reply",
                chat,
                caption,
                latest,
                ref,
                back=("chat", chat),
                submit="Отправить",
            )
        if action == "cookies":
            return self.login.menu(self.catalog.profile.offset)
        if action == "edit_cookies":
            self.login.clear()
            self.ui.cancel_confirmations()
            self.prompt = (time.monotonic() + 300, ("cookies",))
            return self.login.prompt()
        if action == "no_order":
            return (
                "В теме пока нет заказа",
                "Карточка появится при следующей оплате или обновлении сделки.",
                [[b("Чат", "chat", args[0]), b("Все сделки", "deals")], HOME],
            )
        if action == "preview_refund":
            return await self.refunds.preview(*args)
        if action in Journal.ACTIONS:
            return await self.journal.view(action, *args)
        if action == "inbox":
            return self.replies.inbox(*args)
        if action == "dismiss_chat":
            return self.replies.dismiss(*args)
        if action == "pins":
            return self.replies.pins()
        if action == "pin":
            chat, enabled = args
            return self.replies.pin(chat, enabled)
        if action == "quick":
            return self.replies.view(*args)
        if action == "quick_open":
            return self.replies.open(*args)
        if action == "quick_delete":
            name = args[0]
            text = db.get("shortcuts", {})[name]
            return confirm(
                "Удалить ответ?",
                Card(name, quote=text),
                "delete_shortcut",
                name,
                text,
                back=("quick",),
                submit="Удалить",
            )
        if action in Catalog.ACTIONS:
            return await self.catalog.view(action, *args)
        if action in FORUM_ACTIONS:
            return await self.forum_menu.view(action, *args)
        if action == "home":
            return self.home()
        if action == "restart":
            return confirm(
                "Перезапустить бота?",
                Card(
                    "Завершу текущие операции и подключусь заново.",
                    note="Настройки и склад сохранятся. После запуска пришлю меню с новыми кнопками.",
                ),
                "restart",
                "bot",
                submit="Перезапустить",
            )
        if action == "health":
            return self.health()
        if action == "reconnect":
            if self.engine.problem:
                self.engine.retry.set()
                return (
                    "Проверяю подключение",
                    "Состояние можно обновить через несколько секунд.",
                    [[b("↻ Обновить", "health")], HOME],
                )
            return self.health()
        if action == "upload":
            self.prompt = (time.monotonic() + 300, ("upload",))
            return (
                "📥  Загрузить плагин",
                Card(
                    "Пришлите один файл .py как документ.",
                    (("Размер", "до 128 КБ"), ("Время на отправку", "5 минут")),
                    note="Файл останется выключенным до проверки на сервере. Не присылайте пароли или ключи.",
                ),
                [[b("Отмена", "plugins")]],
            )
        if action == "update_source":
            return await self.input(("repository",), PROJECT_REPO)
        if action in ("updates", "check_updates", "update_auto"):
            if action == "check_updates":
                await self.updates.check()
            elif action == "update_auto" and self.updates.repo == args[0]:
                self.updates.configure(*args)
            return self.updates.view()
        if action == "help":
            return (
                "✨  С чего начать",
                Card(
                    entries=(
                        (
                            "01   Переписка",
                            "Откройте /inbox, чтобы ответить покупателям. Подключите группу через /sync. После оплаты появится тема, а команда /order в ней откроет заказ в личке.",
                        ),
                        (
                            "02   Продажи",
                            "В /lots создайте черновик или копию. Проверьте цену и тариф перед публикацией. Пополните склад через /stock.",
                        ),
                        (
                            "03   Автоматизация",
                            "Включите нужные функции. Для платных поднятий укажите дневной бюджет.",
                        ),
                    ),
                    note="Статистика — /profile. Смена сессии — /cookies. Отмена — /cancel. Токены Telegram вводите только в терминале.",
                ),
                [
                    [b("Чаты", "chats"), b("Чаты в группе", "sync")],
                    [b("Мои лоты", "items"), b("Автоматизация", "auto")],
                    HOME,
                ],
            )
        if action == "auto":
            rows = [
                [b(f"{flag(db.get(k))} {v}", "toggle", k)] for k, v in FEATURES.items()
            ]
            rows += [
                [b("Команды", "commands"), b("Дневной бюджет", "ask", "budget")],
                [b("🕓 Часовой пояс", "timezone")],
                [b("🔐 Вход в Playerok", "cookies")],
                [b("Остановить всё", "stop")],
                HOME,
            ]
            return (
                "⚙️  Настройки и автоматизация",
                Card(
                    "Поднятия за сегодня",
                    (
                        ("Потрачено", rub(db.spent())),
                        ("Лимит", rub(db.get("budget", 0))),
                    ),
                    note="Бюджет обновляется в полночь по UTC. Склад, шаблон выдачи и расписание находятся в карточке лота.",
                ),
                rows,
            )
        if action == "stop":
            self.ui.cancel_confirmations()
            for k in FEATURES:
                db.set(k, False)
            self.forum.disable()
            return await self.route("auto")
        if action == "commands":
            return (
                "Автоответы",
                "Точное совпадение без учёта регистра. Нажмите команду для удаления.",
                [[b("× " + k, "delete", "commands", k)] for k in db.get("commands", {})]
                + [[b("Новая команда", "ask", "command")], BACK],
            )
        if action == "pending_plugins":
            names = inbox_files()
            return (
                "📥  На проверке",
                "Выберите файл." if names else "Очередь пуста.",
                [
                    *[[b(n, "pending_plugin", n)] for n in names[:20]],
                    [b("‹ Плагины", "plugins")],
                    HOME,
                ],
            )
        if action == "pending_plugin":
            _, _, digest = queued(args[0])
            return self.pending_plugin(args[0], digest)
        if action == "reject_plugin":
            return confirm(
                "Удалить файл из очереди?",
                args[0],
                "reject_plugin",
                *args,
                back=("pending_plugins",),
                submit="Удалить",
            )
        if action == "plugins":
            names = sorted(local_plugins())
            selected = db.get("plugins", {})
            running = (
                sum(bool(selected.get(n)) for n in names) if db.get("plugins_on") else 0
            )
            rows = [
                [b("💬 Чаты в группе", "sync")],
                [b("📥 Загрузить плагин", "upload")],
                [
                    b(
                        flag(db.get("plugins_on")) + " Внешние плагины",
                        "toggle",
                        "plugins_on",
                    )
                ],
            ]
            waiting = inbox_files()
            if waiting:
                rows.insert(
                    2, [b(f"На проверке  ·  {len(waiting)}", "pending_plugins")]
                )
            rows.extend(
                [
                    [b(flag(selected.get(n)) + " " + n, "switch", "plugins", n)]
                    for n in names
                ]
            )
            rows.append(HOME)
            return (
                "🧩  Плагины",
                Card(
                    fields=(
                        ("Синхронизация", self.forum.status),
                        (
                            "Внешние",
                            f"Включено {running} из {len(names)}"
                            if names
                            else "Нет установленных",
                        ),
                    ),
                    note="Чаты в группе работают отдельно. Проверяйте код внешних плагинов перед включением.",
                ),
                rows,
            )
        if action == "alerts":
            chats = [str(self.owner), *db.get("chats", {})]
            info = "Выберите получателя и настройте события. В обычных группах текст переписки скрыт."
            if db.get("notify_fail"):
                info += "\nБыли ошибки доставки. Проверьте доступ бота к чатам."
            return (
                "🔔  Уведомления",
                info,
                [
                    [
                        b(
                            "Личный чат"
                            if k == str(self.owner)
                            else self.group_label(k),
                            "topics",
                            k,
                        )
                    ]
                    for k in chats
                ]
                + [[b("Добавить группу", "ask", "group")], HOME],
            )
        if action == "topics":
            k = args[0]
            rows = [
                [b(flag(t not in db.get("mute:" + k, [])) + " " + v, "mute", k, t)]
                for t, v in TOPICS.items()
                if k == str(self.owner) or t != "error"
            ]
            if k != str(self.owner):
                rows.append([b("Удалить группу", "delete", "chats", k)])
            return (
                "🔔  "
                + ("Личный чат" if k == str(self.owner) else self.group_label(k)),
                "Выберите типы событий",
                rows + [[b("‹ Назад", "alerts")]],
            )
        if action == "mute":
            k, t = args
            muted = set(db.get("mute:" + k, []))
            db.set("mute:" + k, list(muted ^ {t}))
            return await self.route("topics", k)
        if action == "toggle":
            k = args[0]
            target = "plugins" if k == "plugins_on" else "auto"
            if not db.get(k):
                tips = {
                    "plugins_on": "Выбранные плагины будут получать события и работать с правами бота.",
                    "reply": "Покупатель получит автоматический ответ при совпадении с командой.",
                    "delivery": "После оплаты бот отправит товар со склада и отметит сделку отправленной.",
                    "restore": "Выбранные лоты будут публиковаться повторно. Публикация может быть платной.",
                    "raise": "Платные поднятия будут выполняться по расписанию с учётом лимита и дневного бюджета.",
                }
                return confirm(
                    "Включить " + FEATURES[k].lower() + "?",
                    tips[k],
                    "enable",
                    k,
                    back=(target,),
                    submit="Включить",
                )
            db.set(k, False)
            return await self.route(target)
        if action == "switch":
            table, k = args
            back = ("plugins",) if table == "plugins" else ("lot", k)
            if not db.get(table, {}).get(k):
                if table == "plugins":
                    return confirm(
                        "Включить плагин?",
                        Card(
                            k,
                            note="Плагин получит права бота при включении внешних плагинов.",
                        ),
                        "switch",
                        table,
                        k,
                        back=back,
                        submit="Включить",
                    )
                return confirm(
                    "Восстанавливать лот?",
                    "При включённом восстановлении лот появится в продаже повторно. Публикация может быть платной.",
                    "switch",
                    table,
                    k,
                    back=back,
                )
            db.update(table, k, None)
            return await self.route(*back)
        if action == "delete":
            table, k = args
            destinations = {"commands": ("commands",), "chats": ("alerts",)}
            title = {
                "commands": "Удалить команду?",
                "chats": "Убрать группу?",
                "products": "Удалить шаблон?",
                "priorities": "Удалить расписание?",
            }
            return confirm(
                title[table],
                self.group_label(k) if table == "chats" else k,
                "delete",
                table,
                k,
                back=destinations.get(table, ("lot", k)),
                submit="Удалить",
            )
        if action == "ask":
            if args[0] == "reply":
                latest = db.latest_incoming(args[1])
                if len(args) > 2 and latest != args[2]:
                    return self.replies.changed(args[1])
                args = ("reply", args[1], latest)
            self.prompt = (time.monotonic() + 300, args)
            if args[0] in ("shortcut", "shortcut_edit"):
                editing = args[0] == "shortcut_edit"
                return (
                    "⚡  Изменить ответ" if editing else "⚡  Новый ответ",
                    Card(
                        "Отправьте новый текст ответа."
                        if editing
                        else "В первой строке укажите название, ниже напишите ответ.",
                        quote=db.get("shortcuts", {})[args[1]]
                        if editing
                        else "Приветствие\nДобрый день! Чем могу помочь?",
                        note="До 1600 символов. {username} заменится именем покупателя. Отмена — /cancel",
                    ),
                    [[b("Отмена", "quick", "" if editing else args[1], *args[2:])]],
                )
            tips = {
                "repository": "Введите адрес публичного репозитория GitHub или OWNER/REPO. Не присылайте токены.",
                "name": "Введите новое название лота.",
                "description": "Пришлите новое описание лота.",
                "price": "Введите новую цену в рублях.",
                "reply": "Введите ответ до 1600 символов или отправьте вложение с подписью. "
                + media.HELP,
                "stock": "Лот · "
                + db.get("lot_names", {}).get(args[1] if len(args) > 1 else "", "")
                + "\nОдна строка — один товар. Для конфиденциальных данных используйте локальный импорт. Бот попробует удалить сообщение.",
                "product": "Введите шаблон с {product}. Также доступны {buyer}, {item}, {deal}.",
                "priority": "Интервал в минутах и максимальная цена поднятия в рублях через пробел. Например, 120 15.",
                "budget": "Дневной бюджет поднятий в рублях. 0 останавливает покупки.",
                "command": "Введите команду и ответ через пробел. Например, !help Здравствуйте, {username}!",
                "group": "Введите отрицательный ID группы, в которую добавлен бот.",
            }
            names = {
                "reply": "Ответ покупателю",
                "name": "Новое название",
                "description": "Новое описание",
                "price": "Новая цена",
                "stock": "Пополнение склада",
                "product": "Шаблон выдачи",
                "priority": "Расписание",
                "budget": "Дневной бюджет",
                "command": "Новый автоответ",
                "group": "Группа уведомлений",
                "repository": "Источник обновлений",
            }
            back = {
                "reply": ("chat", args[1] if len(args) > 1 else ""),
                "group": ("alerts",),
                "command": ("commands",),
                "repository": ("updates",),
                "budget": ("auto",),
            }
            target = back.get(args[0], ("lot", args[1]) if len(args) > 1 else ("home",))
            return (
                names[args[0]],
                Card(
                    tips[args[0]],
                    fields=(("Получатель", self.replies.recipient(args[1])),)
                    if args[0] == "reply"
                    else (),
                    note="Отменить ввод — /cancel",
                ),
                [[b("Отмена", *target)]],
            )
        if action == "input":
            return await self.input(*args)
        if action == "confirm":
            op, key = args
            titles = {
                "read": "Отметить чат прочитанным?",
                "sent": "Отметить заказ отправленным?",
                "deliver": "Отправить товар со склада?",
            }
            dest = {
                "read": "chat",
                "sent": "deal",
                "deliver": "deal",
            }[op]
            return confirm(
                titles[op],
                Card(
                    note="Действие выполнится для выбранного заказа."
                    if dest == "deal"
                    else "",
                    code=key,
                ),
                op,
                key,
                back=(dest, key),
            )
        if action == "apply":
            return await self.apply(*args)
        raise ValueError()

    async def input(self, action, text):
        kind, *args = action
        key = args[0] if args else ""
        if kind == "repository":
            repo = repository(text)
            return confirm(
                "Включить проверку релизов?",
                f"github.com/{repo}\nПроверяйте источник. Установка только вручную.",
                "repository",
                repo,
                back=("updates",),
                submit="Включить проверку",
            )
        if kind == "stock":
            n = self.db.put(key, text.splitlines())
            return (
                "Склад",
                Card(
                    fields=(("Добавлено", n), ("В наличии", self.db.count(key))),
                    note="Удалите исходное сообщение из чата вручную. Бот не смог его удалить."
                    if args[-1] == "delete_failed"
                    else "",
                ),
                [[b("К лоту", "lot", key), b("Весь склад", "inventory")], HOME],
            )
        if kind in ("price", "name", "description"):
            lot = await self.api.call("item", key=key)
            if kind == "price":
                try:
                    value = lots.price_text(text)
                except (InvalidOperation, ValueError):
                    return (
                        "Проверьте цену",
                        "Введите положительную цену, например 199,90.",
                        [
                            [b("Ввести цену", "ask", "price", key)],
                            [b("‹ К лоту", "lot", key)],
                        ],
                    )
                return confirm(
                    "Изменить цену?",
                    Card(
                        lot.get("name") or key,
                        fields=(
                            ("Сейчас", money(lot)),
                            ("Новая цена", money({"price": value})),
                        ),
                    ),
                    "price",
                    key,
                    value,
                    back=("lot", key),
                )
            if len(text) > 1500:
                return (
                    "Слишком длинный текст",
                    "Введите до 1500 символов.",
                    [[b("Повторить", "ask", kind, key)], [b("‹ К лоту", "lot", key)]],
                )
            return confirm(
                "Изменить название?" if kind == "name" else "Изменить описание?",
                Card(clip(lot.get("name") or key, 80), quote=text),
                "edit",
                key,
                kind,
                text,
                back=("lot", key),
            )
        if kind == "reply":
            if len(args) > 1 and self.db.latest_incoming(key) != args[1]:
                return self.replies.changed(key, text)
            return self.replies.preview(key, text)
        if kind in ("shortcut", "shortcut_edit"):
            return self.replies.prepare(action, text)
        if kind == "group":
            group = int(text)
            if group == self.forum.group:
                raise ForumError(
                    "Группа переписки уже подключена. Выберите другую группу для уведомлений."
                )
            if group >= 0:
                raise ValueError()
            return confirm(
                "Подключить группу?",
                f"{group}\nУчастники смогут видеть уведомления о продажах и отзывах.",
                "group",
                str(group),
            )
        if kind == "budget":
            budget = cents(text)
            return confirm("Лимит на сутки", rub(budget), "budget", budget)
        if kind == "product":
            if text.count("{product}") != 1 or len(text) > 500:
                raise ValueError()
            return confirm("Шаблон выдачи", text, "rule", "products", key, text)
        if kind == "command":
            command, reply = text.split(maxsplit=1)
            if len(command) > 50 or len(reply) > 1500:
                raise ValueError()
            return confirm(
                "Автоответ", text, "rule", "commands", command.casefold(), reply
            )
        if kind == "priority":
            interval, limit = text.split()
            minutes = int(interval)
            if not 5 <= minutes <= 525600:
                raise ValueError()
            maximum = cents(limit)
            rule = {"minutes": minutes, "max": maximum, "id": args[1]}
            return confirm(
                "Сохранить расписание?",
                f"{key}\nКаждые {minutes} мин · до {rub(maximum)} за поднятие",
                "rule",
                "priorities",
                key,
                rule,
            )
        raise ValueError()

    async def apply(self, op, key, *args):
        db = self.db
        if op == "login":
            await self.cancel_profile()
            return await self.login.confirm(key, self.engine)
        if op == "refund":
            return await self.refunds.apply(key, *args)
        if op in ("save_shortcut", "delete_shortcut"):
            return self.replies.change(op, key, *args)
        if op == "restart":
            return (
                "🔁  Перезапускаюсь",
                "Завершаю текущие операции. После подключения пришлю новое меню.",
                [],
            )
        if op == "reject_plugin":
            discard(key, args[0])
            return await self.route("plugins")
        if op == "connect":
            await self.forum.connect(key)
            return self.forum_menu.summary()
        if op == "disconnect":
            if self.forum.group == key:
                self.forum.disable(unlink=True)
            return self.forum_menu.summary()
        if op == "repository":
            self.updates.configure(key, True)
            return self.updates.view()
        if op == "enable":
            db.set(key, True)
        elif op == "switch":
            if key == "plugins" and args[0] not in local_plugins():
                raise ValueError()
            db.update(key, args[0], True)
        elif op == "delete":
            db.update(key, args[0], None)
        elif op == "budget":
            db.set("budget", key)
        elif op == "group":
            if int(key) == self.forum.group:
                raise ForumError("Для обычных уведомлений выберите другую группу.")
            chat = await self.ui.bot.get_chat(int(key))
            if chat.type not in ("group", "supergroup"):
                raise ValueError()
            member = await self.ui.bot.get_chat_member(int(key), self.owner)
            if member.status not in ("creator", "administrator"):
                raise ValueError()
            db.update("chats", key, clip(chat.title or key, 48))
        elif op == "rule":
            name, value = args
            if key == "priorities":
                value["next"] = int(time.time()) + value["minutes"] * 60
            db.update(key, name, value)
        elif op == "check":
            db.checked(key)
            if key.startswith("refund:"):
                await self.forum.update_action(key.removeprefix("refund:"))
        elif op == "resolve":
            await self.api.call("resolve", key=key)
            if not self.api.claims:
                await self.engine.recover(
                    "defer", "Все отложенные события сверены.", ("audit",)
                )
        elif op == "deliver":
            if not db.get("delivery"):
                return (
                    "Выдача выключена",
                    "Сначала проверьте настройки автовыдачи.",
                    [BACK, HOME],
                )
            try:
                await self.engine.deliver(key)
            finally:
                record = db.action("delivery:" + key)
                if record:
                    await self.forum.update_action(
                        key, "SENT" if record["state"] == "done" else None
                    )
            if not record or record["state"] != "done":
                return "Нет новой выдачи", "Проверьте склад, шаблон и журнал.", [HOME]
        elif op in ("reply", "sent", "price", "edit", "read", "publish"):
            if op == "publish" and (
                db.blocked("publish", key) or db.blocked("restore", key)
            ):
                return (
                    "Проверьте публикацию",
                    "В журнале осталась неподтверждённая операция с этим лотом. Сверьте её с Playerok.",
                    [[b("К журналу", "audit")], [b("К лоту", "lot", key)]],
                )
            params = {"key": key}
            if op == "reply":
                params["text"] = args[0]
                if len(args) > 2:
                    try:
                        params.update(await media.telegram(self.ui.bot, args[2]))
                    except media.ERRORS:
                        return (
                            "Файл не отправлен",
                            media.HELP,
                            [[b("Повторить", "ask", "reply", key, args[1])], HOME],
                        )
                latest = args[1] if len(args) > 1 else None
                if db.latest_incoming(key) != latest:
                    return self.replies.changed(key, args[0])
            if op == "price":
                params["price"] = args[0]
            elif op == "edit":
                params.update(field=args[0], value=args[1])
            elif op == "publish":
                params.update(args[0])
            completed = False
            try:
                completed = await self.engine.once(
                    f"manual:{time.time_ns()}",
                    op,
                    key,
                    "send" if op == "reply" else op,
                    params,
                    cost=cents(params["cost"]) if op == "publish" else 0,
                )
                if not completed:
                    raise Failure("denied")
            finally:
                if op == "sent":
                    await self.forum.update_action(key, "SENT" if completed else None)
        else:
            raise ValueError()
        if op == "reply":
            if latest:
                db.answered(key, latest)
            rows = [[b("Открыть чат", "chat", key)]]
            remaining = db.inbox_count()
            if remaining:
                rows.append([b(f"📥 Ждут ответа  ·  {remaining}", "inbox")])
            return (
                "Ответ отправлен",
                "Пока вы отвечали, пришло новое сообщение."
                if db.waiting(key)
                else "Покупатель увидит сообщение в чате.",
                [*rows, HOME],
            )
        if op in ("check", "resolve"):
            return await self.route("audit")
        if op == "group" or (op == "delete" and key == "chats"):
            return await self.route("alerts")
        if op in ("enable", "budget"):
            return await self.route("plugins" if key == "plugins_on" else "auto")
        if op in ("switch", "rule", "delete"):
            if key in ("commands", "plugins"):
                return await self.route(key)
            return (
                "✓  Настройки сохранены",
                "Изменения вступили в силу.",
                [[b("К лоту", "lot", args[0])], HOME],
            )
        if op in ("read", "sent", "deliver", "price", "edit", "publish"):
            target = {
                "read": "chat",
                "sent": "deal",
                "deliver": "deal",
                "price": "lot",
                "edit": "lot",
                "publish": "lot",
            }[op]
            return (
                "✓  Готово",
                "Изменения сохранены.",
                [[b("Открыть", target, key)], HOME],
            )
        return "Готово", "Запрос обработан.", [HOME]
