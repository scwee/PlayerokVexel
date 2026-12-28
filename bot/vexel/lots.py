"""Owner-only lot editor. Keep unfinished items and delivery fields in memory."""

import asyncio
import base64
import secrets
from decimal import InvalidOperation

from . import media
from .bridge import Failure
from .labels import label, money
from .store import cents, rub
from .ui import HOME, Card, clip, confirm
from .ui import button as b

BACK = [b("‹ Мои лоты", "items")]
EXPIRED = ("Ввод завершён", "Откройте лот или начните новый черновик.", [BACK, HOME])
TITLES = {
    "name": "Название",
    "description": "Описание",
    "price": "Цена в рублях",
    "image": "Обложка",
}


def price_text(raw):
    value = cents(raw)
    if not value:
        raise ValueError("price")
    return f"{value // 100}.{value % 100:02d}"


async def options(api, op, **args):
    rows = []
    after = None
    seen = set()
    while True:
        page = await api.call(op, after=after, **args)
        rows.extend(page["items"])
        after = page.get("next")
        if not after:
            return rows
        if after in seen or not page["items"] or len(rows) > 500:
            raise Failure("protocol")
        seen.add(after)


async def tariffs(api, key):
    lot = await api.call("item", key=key)
    back = [[b("‹ К лоту", "lot", key)]]
    if lot.get("mayBePublished") is False or lot.get("status") == "APPROVED":
        return "Публикация недоступна", "Проверьте статус лота.", back
    price = price_text(lot["price"])
    rows = []
    for tariff in await api.call("priorities", key=key):
        if tariff.get("price") is None:
            continue
        title = tariff.get("name") or tariff.get("type") or "Тариф"
        cost = cents(tariff["price"])
        params = dict(
            price=price,
            name=lot["name"],
            status=lot["status"],
            priority=tariff["id"],
            cost=str(tariff["price"]),
        )
        rows.append(
            [b(f"{title} · {rub(cost)}", "publish_preview", key, title, params)]
        )
    if not rows:
        return (
            "Нет тарифов",
            "Playerok не сообщил цену публикации. Попробуйте позже.",
            back,
        )
    return (
        "Выберите тариф",
        Card(
            label(lot),
            fields=(("Цена лота", money(lot)),),
            note="На следующем шаге проверьте сумму списания.",
        ),
        rows + back,
    )


def publish_preview(key, title, params):
    cost = rub(cents(params["cost"]))
    return confirm(
        "Опубликовать лот?",
        Card(
            params["name"],
            fields=(
                ("Цена лота", money(params)),
                ("Тариф", title),
                ("К списанию", cost),
            ),
        ),
        "publish",
        key,
        params,
        back=("lot", key),
        submit="Опубликовать · " + cost,
    )


class Editor:
    def __init__(self, api, db, bot):
        self.api = api
        self.db = db
        self.bot = bot
        self.timer = None
        self.clear()

    def clear(self):
        if self.timer:
            self.timer.cancel()
        self.timer = self.token = self.prompt = None
        self.values = {}
        self.specs = {}
        self.query = ""
        self.image = None

    def renew(self):
        if self.timer:
            self.timer.cancel()
        self.token = secrets.token_urlsafe(10)
        self.timer = asyncio.get_running_loop().call_later(300, self.clear)
        self.prompt = None

    def button(self, text, *args):
        return b(text, "editor", self.token, *args)

    def ask(self, field, error="", page=0):
        self.prompt = ("editor", self.token, field)
        rows = []
        if field == "search":
            title, tip = "Новый лот", "Введите название игры или сервиса."
        elif field == "image":
            title, tip = "Обложка", "Пришлите одно фото, JPEG, PNG или WebP до 5 МиБ."
        elif field.startswith("private:"):
            title = self.specs[field]["label"]
            tip = "Данные товара для Playerok. Бот удалит сообщение. В карточке значение будет скрыто."
        elif field.startswith("attr:"):
            spec = self.specs[field]
            title, tip = spec["label"], "Выберите значение или введите его вручную."
            choices = list(spec["choices"].items())
            for value, name in choices[page : page + 8]:
                rows.append([self.button(name, "choice", field, value)])
            if len(choices) > page + 8:
                rows.append([self.button("Ещё ›", "ask", field, page + 8)])
        else:
            title, tip = TITLES[field], "Введите новое значение."
        if self.specs:
            rows.append([self.button("‹ К черновику", "form")])
        return (
            title,
            Card(error or tip, note="На ввод есть 5 минут. Отмена — /cancel."),
            rows + [BACK],
        )

    async def start(self, key=None):
        self.clear()
        self.renew()
        if not key:
            return self.ask("search")
        lot = await self.api.call("item", key=key)
        category, method = lot.get("category") or {}, lot.get("obtainingType") or {}
        if not category.get("id") or not method.get("id"):
            return (
                "Не удалось скопировать",
                "Неизвестны категория или способ получения.",
                [[b("Создать вручную", "new_lot")], BACK],
            )
        self.category = category
        self.values = {k: lot.get(k) for k in ("name", "description")}
        self.values["price"] = price_text(lot["price"])
        self.image = next(
            (f["url"] for f in lot.get("attachments") or [] if f.get("url")), None
        )
        return await self.configure(method["id"], label(method), lot.get("attributes"))

    async def configure(self, method, name, attrs=None):
        self.method, self.method_name = method, name
        fields = await options(
            self.api, "fields", key=self.category["id"], method=method
        )
        self.specs = {k: {"label": v} for k, v in TITLES.items()}
        for option in self.category.get("options") or []:
            field = option.get("field")
            if not field:
                continue
            key = "attr:" + field
            spec = self.specs.setdefault(
                key, {"label": option.get("group") or field, "choices": {}}
            )
            value = option.get("value")
            if isinstance(value, (int, str)) and str(value).strip():
                spec["choices"][str(value)] = option.get("label") or str(value)
            if isinstance(attrs, dict) and isinstance(attrs.get(field), (int, str)):
                self.values[key] = str(attrs[field])
        for field in fields:
            if field.get("type") == "ITEM_DATA" and not field.get("hidden"):
                self.specs["private:" + field["id"]] = dict(
                    label=field.get("label") or "Данные товара",
                    rules=field.get("validationRules") or {},
                )
        return self.form()

    def missing(self):
        return [
            k
            for k in self.specs
            if not (self.image if k == "image" else self.values.get(k))
        ]

    def form(self):
        missing = self.missing()
        rows = []
        if missing:
            rows.append(
                [
                    self.button(
                        "Заполнить · " + self.specs[missing[0]]["label"],
                        "ask",
                        missing[0],
                    )
                ]
            )
        else:
            rows.append([b("Сохранить черновик", "apply", "draft", self.token)])
        fields = [("Категория", label(self.category)), ("Получение", self.method_name)]
        for key, spec in self.specs.items():
            value = self.values.get(key)
            if key == "image":
                value = "Прикреплена" if self.image else None
            elif key.startswith("private:") and value:
                value = "••••"
            elif key == "price" and value:
                value = money(self.values)
            elif key.startswith("attr:"):
                value = spec["choices"].get(value, value)
            fields.append((spec["label"], clip(value or "—", 120)))
        buttons = [
            self.button(("＋ " if key in missing else "✎ ") + spec["label"], "ask", key)
            for key, spec in self.specs.items()
        ]
        rows.extend(buttons[i : i + 2] for i in range(0, len(buttons), 2))
        return (
            "📝  Черновик",
            Card(
                "Осталось заполнить · " + str(len(missing))
                if missing
                else "Проверьте данные перед сохранением.",
                fields=tuple(fields),
                note="Публикация подтверждается отдельно. Склад и данные выдачи из исходного лота не копируются.",
            ),
            rows + [BACK],
        )

    async def step(self, token, action, *args):
        if not self.token or token != self.token:
            return EXPIRED
        self.renew()
        if action == "ask":
            return self.ask(args[0], page=args[1] if len(args) > 1 else 0)
        if action == "search":
            data = await self.api.call("games", key=self.query, after=args[0])
            rows = [[self.button(label(g), "game", g["id"])] for g in data["items"]]
            if data.get("next"):
                rows.append([self.button("Дальше ›", "search", data["next"])])
            if not rows:
                return self.ask("search", "Ничего не найдено. Введите другое название.")
            return (
                "Выберите игру",
                self.query,
                rows + [[self.button("Другой запрос", "ask", "search")], BACK],
            )
        if action == "game":
            game = await self.api.call("game", key=args[0])
            rows = [
                [self.button(label(c), "category", c["id"])]
                for c in game.get("categories") or []
            ]
            return (
                "Выберите категорию",
                label(game) if rows else "Нет доступных категорий.",
                rows + [[self.button("‹ К играм", "search", None)], BACK],
            )
        if action == "category":
            self.category = await self.api.call("category", key=args[0])
            methods = await options(self.api, "methods", key=args[0])
            rows = [
                [self.button(label(m), "method", m["id"], label(m))] for m in methods
            ]
            return (
                "Способ получения",
                label(self.category) if rows else "Нет доступных способов.",
                rows + [[self.button("‹ К играм", "search", None)], BACK],
            )
        if action == "method":
            return await self.configure(*args)
        if action == "choice":
            self.values[args[0]] = args[1]
        return self.form()

    async def receive(self, token, field, msg):
        if not self.token or token != self.token:
            return EXPIRED
        self.renew()
        text = (msg.text or "").strip()
        if field.startswith("private:"):
            try:
                if not await msg.delete():
                    raise ValueError()
            except media.ERRORS:
                return self.ask(
                    field, "Удалите сообщение вручную. Бот не сохранил данные."
                )
            rules = self.specs[field]["rules"]
            if (
                not (rules.get("minLength") or 1)
                <= len(text)
                <= (rules.get("maxLength") or 4096)
            ):
                return self.ask(field, "Проверьте длину значения и повторите ввод.")
        if field == "image":
            try:
                self.image = media.source(msg, image=True)
            except ValueError:
                return self.ask(field)
        elif not text:
            return self.ask(field)
        elif field == "search":
            self.query = text
            return await self.step(self.token, "search", None)
        else:
            if field == "price":
                try:
                    text = price_text(text)
                except (ValueError, InvalidOperation):
                    return self.ask(
                        field, "Введите положительную цену, например 199,90."
                    )
            self.values[field] = text
        return self.form()

    async def save(self, token):
        if not self.token or token != self.token or not self.specs or self.missing():
            return EXPIRED
        try:
            if isinstance(self.image, str):
                data, mime = await media.download(self.image)
                if not mime.startswith("image/"):
                    raise ValueError()
                upload = dict(file=base64.b64encode(data).decode("ascii"), mime=mime)
            else:
                upload = await media.telegram(self.bot, self.image)
        except media.ERRORS:
            if token != self.token:
                return EXPIRED
            self.renew()
            return self.ask("image", "Обложка недоступна. Пришлите другое фото.")
        if self.token != token:
            return EXPIRED

        def values(prefix):
            return {
                k.removeprefix(prefix): v
                for k, v in self.values.items()
                if k.startswith(prefix)
            }

        params = dict(
            key=self.category["id"],
            method=self.method,
            name=self.values["name"],
            description=self.values["description"],
            price=self.values["price"],
            attributes=values("attr:"),
            fields=values("private:"),
            **upload,
        )
        operation = "draft:" + token
        if not self.db.begin(operation, "draft"):
            return EXPIRED
        self.clear()
        with self.db.performing(operation):
            key = await self.api.call("draft", **params)
            self.db.link_draft(operation, key)
        self.db.remember("lot", key, lot=params["name"])
        return (
            "✓  Черновик сохранён",
            Card(
                params["name"],
                fields=(("Цена", money(params)),),
                note="Лот ещё не опубликован.",
            ),
            [[b("Открыть черновик", "lot", key), b("К тарифам", "tariffs", key)], BACK],
        )
