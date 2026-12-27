"""Owner-authored replies. Saving and previewing never sends anything."""

import time

from .labels import duration
from .ui import HOME, Card, clip, confirm
from .ui import button as b

LIMIT = 20
MAX_PINS = 12
PAGE_SIZE = 8
_UNSET = object()


class Replies:
    def __init__(self, db):
        self.db = db
        self.names = {}

    def remember(self, chat, name):
        if not chat or not name:
            return
        if len(self.names) >= 200 and chat not in self.names:
            self.names.pop(next(iter(self.names)))
        self.names[chat] = clip(" ".join(name.split()), 40)

    def recipient(self, chat):
        queued = self.db.waiting(chat)
        return (
            self.names.get(chat)
            or (queued and queued["name"])
            or self.db.get("pins", {}).get(chat)
            or "Чат " + clip(chat, 36)
        )

    def preview(self, chat, text, back=None):
        if not chat or not text.strip() or len(text) > 1600:
            raise ValueError("reply")
        queued = self.db.waiting(chat)
        return confirm(
            "Отправить ответ?",
            Card(fields=(("Получатель", self.recipient(chat)),), quote=text),
            "reply",
            chat,
            text,
            *((queued["latest"],) if queued else ()),
            back=back or ("chat", chat),
            submit="Отправить",
        )

    def inbox(self, page=0):
        count = self.db.inbox_count()
        last = max(0, (count - 1) // PAGE_SIZE)
        page = max(0, min(page, last))
        now = int(time.time())
        rows = []
        for item in self.db.inbox_page(PAGE_SIZE, page * PAGE_SIZE):
            age = duration(max(0, now - item["since"]))
            name = clip(item["name"] or "Покупатель", 24)
            badge = f" ×{item['total']}" if item["total"] > 1 else ""
            rows.append([b(f"{name}{badge}  ·  {age}", "chat", item["chat"])])
        nav = []
        if page:
            nav.append(b("‹ Назад", "inbox", page - 1))
        nav.append(b("↻ Обновить", "inbox", page))
        if page < last:
            nav.append(b("Дальше ›", "inbox", page + 1))
        rows.extend([nav, [b("Все чаты", "chats"), *HOME]])
        return (
            "📥  Ждут ответа",
            Card(
                f"Диалогов  ·  {count}"
                + (f"     Страница {page + 1} из {last + 1}" if last else "")
                if count
                else "Все новые обращения разобраны.",
                note="Сверху те, кто ждёт дольше. Если ответили на сайте, откройте чат и нажмите «Разобрано»."
                if count
                else "Здесь появятся новые сообщения покупателей, даже если уведомления выключены.",
            ),
            rows,
        )

    def dismiss(self, chat, latest):
        if self.db.answered(chat, latest):
            return self.inbox()
        return (
            "Список изменился",
            "Чат уже разобран или пришло новое сообщение. Проверьте переписку.",
            [[b("Открыть чат", "chat", chat)], [b("Ждут ответа", "inbox")], HOME],
        )

    @staticmethod
    def changed(chat, text=""):
        return (
            "Переписка изменилась",
            Card("Ответ не отправлен. Проверьте последние сообщения.", quote=text),
            [[b("Открыть чат", "chat", chat)], [b("Ждут ответа", "inbox")], HOME],
        )

    def pin(self, chat, enabled):
        pins = self.db.get("pins", {})
        if enabled and chat not in pins and len(pins) >= MAX_PINS:
            return (
                "Все места заняты",
                f"Можно закрепить до {MAX_PINS} чатов. Открепите один из них.",
                [[b("Закреплённые", "pins")], [b("‹ К переписке", "chat", chat)]],
            )
        self.db.update("pins", chat, self.recipient(chat) if enabled else None)
        return self.pins()

    def pins(self):
        pins = self.db.get("pins", {})
        rows = [
            [b(self.recipient(chat), "chat", chat), b("Открепить", "pin", chat, False)]
            for chat in pins
        ]
        rows.append([b("‹ Чаты", "chats"), b("Главное меню", "home")])
        return (
            "📌  Закреплённые",
            Card(
                "Выберите переписку."
                if pins
                else "Откройте переписку и нажмите «Закрепить».",
                note=f"В личной панели можно закрепить до {MAX_PINS} диалогов.",
            ),
            rows,
        )

    def view(self, chat="", expected=_UNSET):
        latest = self.db.latest_incoming(chat) if chat else None
        if expected is not _UNSET and expected != latest:
            return self.changed(chat)
        saved = self.db.get("shortcuts", {})
        rows = [[b(label, "quick_open", chat, label, latest)] for label in saved]
        if len(saved) < LIMIT:
            rows.append([b("＋ Создать ответ", "ask", "shortcut", chat, latest)])
        if chat:
            rows.append([b("‹ К переписке", "chat", chat), b("Главное меню", "home")])
        else:
            rows.append([b("‹ Чаты", "chats"), b("Главное меню", "home")])
        if chat:
            lead = "Получатель  ·  " + self.recipient(chat)
            note = "Перед отправкой вы увидите полный текст."
        else:
            lead = (
                "Выберите заготовку, чтобы прочитать её или изменить."
                if saved
                else "Сохраните частые ответы для переписки с покупателями."
            )
            note = "Выберите заготовку в чате покупателя, чтобы отправить её вручную."
        return "⚡  Быстрые ответы", Card(lead, note=note), rows

    def open(self, chat, label, expected=_UNSET):
        latest = self.db.latest_incoming(chat) if chat else None
        if expected is not _UNSET and expected != latest:
            return self.changed(chat)
        text = self.db.get("shortcuts", {})[label]
        if chat:
            text = text.replace("{username}", self.recipient(chat))
            return self.preview(chat, text, back=("quick", chat, latest))
        return (
            "⚡  " + label,
            Card(quote=text),
            [
                [
                    b("Изменить", "ask", "shortcut_edit", label),
                    b("Удалить", "quick_delete", label),
                ],
                [b("‹ Быстрые ответы", "quick")],
            ],
        )

    def prepare(self, action, text):
        snapshot = action[2:]
        if action[0] == "shortcut_edit":
            name = action[1]
            body = text.strip()
            chat = ""
            original = self.db.get("shortcuts", {})[name]
        else:
            chat = action[1]
            title, _, body = text.partition("\n")
            name = " ".join(title.split())
            body = body.strip()
            original = None
            if name in self.db.get("shortcuts", {}):
                return (
                    "Название занято",
                    "Используйте другое название или измените сохранённый ответ.",
                    [
                        [b("Другое название", "ask", "shortcut", chat, *snapshot)],
                        [b("‹ Быстрые ответы", "quick", chat, *snapshot)],
                    ],
                )
        if not 1 <= len(name) <= 36 or not 1 <= len(body) <= 1600:
            return (
                "Проверьте заготовку",
                "В первой строке укажите название до 36 символов, ниже — ответ до 1600 символов.",
                [
                    [b("Попробовать снова", "ask", *action)],
                    [b("‹ Быстрые ответы", "quick", chat, *snapshot)],
                ],
            )
        return confirm(
            "Сохранить ответ?",
            Card(name, quote=body, note="Покупатель пока ничего не получит."),
            "save_shortcut",
            name,
            body,
            chat,
            original,
            *snapshot,
            back=("quick", chat, *snapshot),
            submit="Сохранить",
        )

    def change(self, op, name, *args):
        saved = self.db.get("shortcuts", {})
        if op == "save_shortcut":
            body, chat, original, *snapshot = args
            if not original and len(saved) >= LIMIT:
                return self.view(chat, *snapshot)
        else:
            (original,) = args
            snapshot = ()
            chat = ""
            body = None
        if saved.get(name) != original:
            return (
                "Ответ уже изменился",
                "Проверьте актуальную версию.",
                [[b("Быстрые ответы", "quick", chat, *snapshot)]],
            )
        self.db.update("shortcuts", name, body)
        return self.view(chat, *snapshot)
