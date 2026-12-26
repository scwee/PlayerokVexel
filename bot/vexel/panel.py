import time
from decimal import InvalidOperation

from aiogram import Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, Message

from .updates import Updates, repository
from .automation import Engine, local_plugins
from .bridge import Failure
from .store import cents, rub
from .ui import UI, owner_only
from .ui import button as b

HOME = [b("‹ Главное меню", "home")]
BACK = [b("‹ Автоматизация", "auto")]
FEATURES = {
    "reply": "Автоответы",
    "delivery": "Автовыдача + SENT",
    "restore": "Восстановление",
    "raise": "Автоподнятие",
    "plugins_on": "Плагины",
}
TOPICS = {
    "messages": "Сообщения",
    "deals": "Сделки",
    "stock": "Склад",
    "lots": "Лоты",
    "reviews": "Отзывы",
    "error": "Ошибки",
}
TITLES = {
    "items": "Лоты",
    "chats": "Чаты",
    "deals": "Сделки",
    "reviews": "Отзывы",
    "messages": "История",
}
ERRORS = {
    "auth": "Сессия истекла. Обновите cookies в терминале.",
    "denied": "Действие недоступно. Обновите данные объекта.",
    "limit": "Сработал лимит Playerok.",
    "unknown": "Результат не подтверждён. Сначала проверьте состояние на Playerok.",
    "invalid": "Проверьте параметры.",
    "network": "Ошибка сети. Проверьте состояние на Playerok.",
}


def flag(value):
    return "🟢" if value else "⚪"


def label(item):
    return item.get("name") or item.get("id", "—")


def person(user):
    return (user or {}).get("username") or "Система"


def money(item):
    return str(item.get("price", "—")) + " ₽"


def confirm(title, text, *action):
    return title, text, [[b("Подтвердить", "apply", *action)], [b("Отмена", "home")]]


class Panel:
    def __init__(self, bot, owner, db, api):
        self.ui = UI(bot)
        self.owner = owner
        self.db = db
        self.api = api
        self.updates = Updates(db, self.ui, owner)
        self.engine = Engine(db, api, self.notify)
        self.prompt = None
        self.router = Router()
        self.router.message.register(self.message)
        self.router.callback_query.register(self.callback)

    async def notify(self, topic, title, text, action=None):
        chats = self.db.get("chats", {})
        for chat in [self.owner, *map(int, chats)]:
            if topic in self.db.get(f"mute:{chat}", []):
                continue
            if chat != self.owner and str(chat) not in self.db.get("chats", {}):
                continue
            rows = None
            if chat == self.owner:
                rows = [[b("Открыть", *action)]] if action else [HOME]
            try:
                if chat != self.owner and topic == "messages":
                    await self.ui.show(
                        chat, "Новое сообщение", "Откройте личный чат с ботом."
                    )
                else:
                    await self.ui.show(chat, title, text, rows)
            except Exception:
                self.db.set("notify_fail", int(time.time()))

    async def message(self, msg: Message):
        if not msg.from_user or not owner_only(
            self.owner, msg.from_user.id, msg.chat.id, msg.chat.type
        ):
            return
        text = (msg.text or "").strip()
        routes = {
            "/updates": "updates",
            "/start": "home",
            "/menu": "home",
            "/cancel": "home",
            "/lots": "items",
            "/chats": "chats",
            "/deals": "deals",
            "/settings": "auto",
            "/help": "help",
            "/status": "profile",
            "/plugins": "plugins",
        }
        if text in routes:
            self.prompt = None
            return await self.open((routes[text],))
        if self.prompt:
            expires, action = self.prompt
            self.prompt = None
            if time.monotonic() <= expires and text:
                if action[0] == "stock":
                    try:
                        await msg.delete()
                    except Exception:
                        pass
                return await self.open(("input", action, text))
        await self.open(("home",))

    async def callback(self, query: CallbackQuery):
        m = query.message
        if not isinstance(m, Message) or not owner_only(
            self.owner, query.from_user.id, m.chat.id, m.chat.type
        ):
            await query.answer("Нет доступа", show_alert=True)
            return
        action = self.ui.lookup(query.data)
        if not action:
            await query.answer("Кнопка устарела. Откройте /menu", show_alert=True)
            return
        await query.answer()
        self.prompt = None
        await self.open(action, m.message_id)

    async def open(self, action, mid=None):
        try:
            view = await self.route(*action)
        except Failure as e:
            view = (
                "Playerok",
                ERRORS.get(str(e), "Нет подтверждения операции. Проверьте журнал."),
                [HOME],
            )
        except TelegramAPIError:
            view = ("Telegram", "Проверьте ID группы и права бота и владельца.", [HOME])
        except (ValueError, InvalidOperation, KeyError, IndexError, TypeError):
            view = (
                "Проверьте ввод",
                "Данные не сохранены. Повторите действие из меню.",
                [HOME],
            )
        await self.ui.show(self.owner, *view, mid=mid)

    async def listing(self, kind, key="", after=None):
        data = await self.api.call(kind, key=key, after=after)
        rows = []
        lines = []
        for obj in data["items"]:
            ident = obj["id"]
            if kind == "items":
                rows.append([b(f"{label(obj)} · {money(obj)}", "lot", ident)])
            elif kind == "chats":
                users = ", ".join(
                    person(u)
                    for u in obj.get("participants") or []
                    if u["id"] != self.api.account
                )
                rows.append(
                    [
                        b(
                            f"{obj.get('unreadMessagesCounter') or 0} • {users or ident}",
                            "chat",
                            ident,
                        )
                    ]
                )
            elif kind == "deals":
                rows.append(
                    [
                        b(
                            f"{obj.get('status')} • {label(obj.get('item') or {})}",
                            "deal",
                            ident,
                        )
                    ]
                )
            elif kind == "reviews":
                lines.append(
                    f"★ {obj.get('rating', '—')} · {person(obj.get('creator'))}\n{obj.get('text') or 'Без текста'}"
                )
            else:
                lines.append(
                    f"{person(obj.get('user'))} · {str(obj.get('text') or 'Вложение')[:240]}"
                )
        if kind == "messages":
            lines.reverse()
            rows.append(
                [
                    b("Ответить", "ask", "reply", key),
                    b("Прочитано", "confirm", "read", key),
                ]
            )
        if data.get("next"):
            rows.append([b("Дальше ›", "page", kind, key, data["next"])])
        if after:
            rows.append([b("К началу", "page", kind, key)])
        if kind == "messages":
            rows.append([b("‹ Чаты", "chats")])
        rows.append(HOME)
        return (
            TITLES[kind],
            "\n\n".join(lines)
            or ("Выберите запись" if data["items"] else "Здесь пока пусто"),
            rows,
        )

    async def route(self, action, *args):
        db = self.db
        call = self.api.call
        if action == "home":
            status = (
                "Синхронизация"
                if not self.engine.ready
                else ("WebSocket + HTTP" if self.engine.connected else "HTTP")
            )
            enabled = sum(bool(db.get(k)) for k in FEATURES)
            return (
                "Playerok Vexel",
                f"Панель продавца  /  {status}\nАвтоматизация · {enabled} из {len(FEATURES)}\nТребуют сверки · {len(db.pending())}",
                [
                    [b("💬 Чаты", "chats"), b("📦 Сделки", "deals")],
                    [b("🏷 Лоты", "items"), b("★ Отзывы", "reviews")],
                    [b("⚡ Автоматизация", "auto"), b("🔔 Уведомления", "alerts")],
                    [b("🧩 Плагины", "plugins"), b("Журнал", "audit")],
                    [b("🔄 Обновления", "updates")],
                    [b("Профиль", "profile"), b("Помощь", "help")],
                ],
            )
        if action in ("updates", "check_updates", "update_auto"):
            if action == "check_updates":
                await self.updates.check()
            elif action == "update_auto" and self.updates.repo == args[0]:
                self.updates.configure(*args)
            return self.updates.view()
        if action == "help":
            return (
                "Быстрый старт",
                "1. Откройте лот и задайте шаблон выдачи.\n2. Пополните склад и настройте лимиты поднятия.\n3. Включите нужные функции в разделе «Автоматизация».\n\n/menu — панель · /cancel — отмена ввода\nСекреты сессии вводятся только в терминале.",
                [HOME],
            )
        if action == "profile":
            profile = await call("profile")
            balance = await call("balance") or {}
            return (
                "Профиль",
                f"{person(profile)}\nДоступно · {balance.get('available', '—')} ₽\nЗаморожено · {balance.get('frozen', '—')} ₽",
                [HOME],
            )
        if action in TITLES:
            return await self.listing(action)
        if action == "page":
            return await self.listing(*args)
        if action == "chat":
            return await self.listing("messages", args[0])
        if action == "deal":
            d = await call("deal", key=args[0])
            if not d:
                raise ValueError()
            rows = []
            if d.get("chat"):
                rows.append([b("Чат", "chat", d["chat"]["id"])])
            if d.get("direction") == "OUT" and d.get("status") == "PAID":
                rows.append([b("Отметить отправленным", "confirm", "sent", args[0])])
                rows.append([b("Выдать со склада", "confirm", "deliver", args[0])])
            return (
                "Сделка",
                f"{label(d.get('item') or {})}\n{d.get('direction')} · {d.get('status')}\n{d['id']}",
                rows + [[b("‹ Сделки", "deals")], HOME],
            )
        if action == "lot":
            key = args[0]
            lot = await call("item", key=key)
            product = db.get("products", {}).get(key)
            priority = db.get("priorities", {}).get(key)
            detail = f"{lot.get('status')} · {money(lot)}\nСклад · {db.count(key)} шт.\nВыдача · {product or 'нет шаблона'}"
            if priority:
                detail += f"\nПоднятие каждые {priority['minutes']} мин · до {rub(priority['max'])}"
            rows = [
                [
                    b("Изменить цену", "ask", "price", key),
                    b("Опубликовать", "confirm", "publish", key),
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
            if priority:
                rows.append([b("Убрать расписание", "delete", "priorities", key)])
            if product:
                rows.append([b("Убрать шаблон", "delete", "products", key)])
            return label(lot), detail, rows + [[b("‹ Лоты", "items")], HOME]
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
                + [HOME],
            )
        if action == "auto":
            rows = [
                [b(f"{flag(db.get(k))} {v}", "toggle", k)] for k, v in FEATURES.items()
            ]
            rows += [
                [b("Команды", "commands"), b("Дневной бюджет", "ask", "budget")],
                [b("Остановить всё", "stop")],
                HOME,
            ]
            return (
                "Автоматизация",
                f"Поднятия за сегодня (UTC) · {rub(db.spent())} из {rub(db.get('budget', 0))}\nНастройки склада и расписания — в карточке лота. При выдаче бот отправляет товар и переводит сделку в SENT.",
                rows,
            )
        if action == "stop":
            for k in FEATURES:
                db.set(k, False)
            return await self.route("auto")
        if action == "commands":
            return (
                "Автоответы",
                "Точное совпадение без учёта регистра. Нажмите команду для удаления.",
                [[b("× " + k, "delete", "commands", k)] for k in db.get("commands", {})]
                + [[b("Новая команда", "ask", "command")], BACK],
            )
        if action == "plugins":
            names = local_plugins()
            return (
                "Локальные плагины",
                "Включайте только проверенные файлы из state/plugins. Они исполняются на сервере и получают события.",
                [
                    [
                        b(
                            flag(db.get("plugins_on")) + " Общий переключатель",
                            "toggle",
                            "plugins_on",
                        )
                    ]
                ]
                + [
                    [
                        b(
                            flag(db.get("plugins", {}).get(n)) + " " + n,
                            "switch",
                            "plugins",
                            n,
                        )
                    ]
                    for n in names
                ]
                + [HOME],
            )
        if action == "alerts":
            chats = [str(self.owner), *db.get("chats", {})]
            info = "Управление остаётся в личном чате владельца. В группах текст переписки скрыт."
            if db.get("notify_fail"):
                info += "\nБыли ошибки доставки. Проверьте доступ бота к чатам."
            return (
                "Уведомления",
                info,
                [
                    [b("Владелец" if k == str(self.owner) else k, "topics", k)]
                    for k in chats
                ]
                + [[b("Добавить группу", "ask", "group")], HOME],
            )
        if action == "topics":
            k = args[0]
            rows = [
                [b(flag(t not in db.get("mute:" + k, [])) + " " + v, "mute", k, t)]
                for t, v in TOPICS.items()
            ]
            if k != str(self.owner):
                rows.append([b("Удалить группу", "delete", "chats", k)])
            return (
                "Уведомления · " + k,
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
            if not db.get(k):
                return confirm(
                    "Включить " + FEATURES[k] + "?",
                    "Правила начнут действовать на реальном аккаунте. Публикация и поднятие могут списывать средства.",
                    "enable",
                    k,
                )
            db.set(k, False)
            return await self.route("auto")
        if action == "switch":
            table, k = args
            if not db.get(table, {}).get(k):
                return confirm("Активировать правило?", k, "switch", table, k)
            db.update(table, k, None)
            return (
                await self.route("plugins")
                if table == "plugins"
                else await self.route("lot", k)
            )
        if action == "delete":
            table, k = args
            return confirm("Удалить настройку?", k, "delete", table, k)
        if action == "ask":
            self.prompt = (time.monotonic() + 300, args)
            tips = {
                "repository": "Введите OWNER/REPO или ссылку на публичный репозиторий Playerok Vexel на GitHub. Не присылайте токены.",
                "price": "Введите новую цену в рублях.",
                "reply": "Введите ответ покупателю до 1600 символов.",
                "stock": "Одна строка — один товар. Для конфиденциальных данных используйте локальный импорт. Бот попробует удалить сообщение.",
                "product": "Введите шаблон с {product}. Также доступны {buyer}, {item}, {deal}.",
                "priority": "Интервал в минутах и максимальная цена поднятия в рублях через пробел. Например, 120 15.",
                "budget": "Дневной бюджет поднятий в рублях. 0 останавливает покупки.",
                "command": "Введите команду и ответ через пробел. Например, !help Здравствуйте, {username}!",
                "group": "Введите отрицательный ID группы, в которую добавлен бот.",
            }
            return "Ввод данных", tips[args[0]] + "\nОтмена · /cancel", [HOME]
        if action == "input":
            return await self.input(*args)
        if action == "confirm":
            op, key = args
            titles = {
                "publish": "Опубликовать лот? Возможна оплата.",
                "read": "Отметить чат прочитанным?",
                "sent": "Перевести сделку в SENT?",
                "deliver": "Выдать товар и перевести в SENT?",
            }
            return confirm(titles[op], key, op, key)
        if action == "audit":
            rows = [
                [b(f"{r['kind']} · {r['state']}", "check", r["k"])]
                for r in db.pending()
            ]
            keys = await call("claimed")
            rows += [[b("Событие · " + key, "resolve", key)] for key in keys[:20]]
            return (
                "Журнал сверки",
                "Сверьте результат на Playerok. Подтверждение записи не повторяет операцию и не возвращает товар на склад.",
                rows + [HOME],
            )
        if action in ("check", "resolve"):
            return confirm("Результат сверен вручную?", args[0], action, args[0])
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
            )
        if kind == "stock":
            n = self.db.put(key, text.splitlines())
            return (
                "Склад",
                f"Добавлено · {n}\nВ наличии · {self.db.count(key)}",
                [[b("К лоту", "lot", key)], HOME],
            )
        if kind == "price":
            price = cents(text)
            return confirm(
                "Изменить цену?",
                f"{key}\n{rub(price)}",
                "price",
                key,
                f"{price // 100}.{price % 100:02d}",
            )
        if kind == "reply":
            if len(text) > 1600:
                raise ValueError()
            return confirm("Отправить ответ?", f"{key}\n{text}", "reply", key, text)
        if kind == "group":
            group = int(text)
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
        if op == "repository":
            self.updates.configure(key, True)
            return self.updates.view()
        if op == "enable":
            db.set(key, True)
        elif op == "switch":
            db.update(key, args[0], True)
        elif op == "delete":
            db.update(key, args[0], None)
        elif op == "budget":
            db.set("budget", key)
        elif op == "group":
            chat = await self.ui.bot.get_chat(int(key))
            if chat.type not in ("group", "supergroup"):
                raise ValueError()
            member = await self.ui.bot.get_chat_member(int(key), self.owner)
            if member.status not in ("creator", "administrator"):
                raise ValueError()
            db.update("chats", key, True)
        elif op == "rule":
            name, value = args
            if key == "priorities":
                value["next"] = int(time.time()) + value["minutes"] * 60
            db.update(key, name, value)
        elif op == "check":
            db.finish(key, "checked")
        elif op == "resolve":
            await self.api.call("resolve", key=key)
        elif op == "deliver":
            if not db.get("delivery"):
                return (
                    "Выдача выключена",
                    "Сначала проверьте настройки автовыдачи.",
                    [BACK, HOME],
                )
            await self.engine.deliver(key)
            record = db.action("delivery:" + key)
            if not record or record["state"] != "done":
                return "Нет новой выдачи", "Проверьте склад, шаблон и журнал.", [HOME]
        elif op in ("reply", "sent", "price", "read", "publish"):
            params = {"key": key}
            if op == "reply":
                params["text"] = args[0]
            if op == "price":
                params["price"] = args[0]
            await self.engine.once(
                f"manual:{time.time_ns()}",
                op,
                key,
                "send" if op == "reply" else op,
                params,
            )
        else:
            raise ValueError()
        if op == "reply":
            return (
                "Ответ отправлен",
                "Сообщение принято Playerok.",
                [[b("Открыть чат", "chat", key)], HOME],
            )
        if op in ("enable", "budget", "switch", "rule", "delete", "group"):
            return "Настройки сохранены", "Изменения вступили в силу.", [BACK, HOME]
        return "Готово", "Запрос обработан.", [HOME]
