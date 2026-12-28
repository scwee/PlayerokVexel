"""Owner-only controls. Plugin labels never become Telegram actions."""

from . import plugins as registry
from .labels import flag
from .plugins import RIGHTS, PluginError, get, save
from .sandbox import backend
from .ui import HOME, Card, button as b, confirm

BACK = [b("‹ Плагины", "plugins")]


def pending(name, digest):
    _, source, actual = registry.queued(name)
    if actual != digest:
        raise PluginError("Файл изменился.")
    rows = [[b("Удалить из очереди", "reject_plugin", name, digest)], BACK, HOME]
    try:
        meta = registry.validate_source(source)
    except PluginError:
        return (
            "Старый формат",
            "Нужен новый заголовок # vexel: . Файл не выполняется.",
            rows,
        )
    rows.insert(0, [b("Установить", "apply", "plugin_install", name, digest)])
    return (
        "📥  Установить плагин?",
        Card(
            meta["name"] + " · " + name,
            quote="\n".join(RIGHTS[x] for x in meta["permissions"]),
            code=digest,
            note="После установки плагин выключен. Каждый доступ выдаётся отдельно.",
        ),
        rows,
    )


def detail(db, ident):
    p = get(db, ident)
    enabled = p["enabled"]
    states = [
        "Выключен",
        "Включён" if db.get("plugins_on") else "Пауза · внешние плагины выключены",
    ]
    rows = [
        [
            b(
                "Выключить" if enabled else "Включить",
                "plugin_toggle",
                ident,
                not enabled,
            )
        ],
        [b("⚙️ Настройки плагина", "plugin_settings", ident)],
        [b("🔐 Разрешения плагина", "plugin_rights", ident)],
        [b("Удалить плагин", "plugin_remove", ident)],
        BACK,
        HOME,
    ]
    return (
        "🧩  " + p["name"],
        Card(
            states[enabled],
            fields=(
                ("Среда", backend()),
                ("Файл", p["file"]),
                ("Разрешения", f"{len(p['grants'])} из {len(p['permissions'])}"),
            ),
            note=p.get("error")
            or (
                "При паузе или сбое решения о выдаче остаются владельцу."
                if db.get("delivery_plugin") == ident
                else ""
            ),
        ),
        rows,
    )


def settings(db, ident):
    p = get(db, ident)
    rows = []
    for key, field in p["settings"].items():
        value = p["values"].get(key)
        if field["type"] == "toggle":
            rows.append(
                [
                    b(
                        flag(value) + " " + field["label"],
                        "plugin_bool",
                        ident,
                        key,
                        not value,
                    )
                ]
            )
        else:
            row = [
                b(
                    ("✓ " if value else "") + field["label"],
                    "ask",
                    "plugin_field",
                    ident,
                    key,
                )
            ]
            if value:
                row.append(b("Очистить", "plugin_clear", ident, key))
            rows.append(row)
    return (
        "⚙️  " + p["name"],
        Card(
            "Настройки доступны только этому плагину."
            if rows
            else "Разработчик не добавил настроек.",
            note="Не вводите данные входа Playerok и токены Telegram.",
        ),
        rows + [[b("‹ К плагину", "plugin", ident)], HOME],
    )


def prompt(db, ident, key):
    p = get(db, ident)
    field = p["settings"][key]
    return (
        field["label"],
        Card(
            "Настройка плагина «"
            + p["name"]
            + "». Отправьте одно сообщение до 512 символов.",
            note="Код плагина получит значение целиком. Оно пройдёт через Telegram и сохранится в SQLite открытым текстом. Используйте отдельный ключ с минимальными правами. Не отправляйте cookies или токен бота.",
        ),
        [[b("Отмена", "plugin_settings", ident)]],
    )


def rights(db, ident):
    p = get(db, ident)
    return (
        "🔐  " + p["name"],
        Card(
            "Выберите доступ, чтобы выдать или отозвать его.",
            note="ID и ник доступны только вместе с событием. Сеть и доступ к файлам VPS закрыты.",
        ),
        [
            *[
                [
                    b(
                        flag(r in p["grants"]) + " " + RIGHTS[r],
                        "plugin_right",
                        ident,
                        r,
                        r not in p["grants"],
                    )
                ]
                for r in p["permissions"]
            ],
            [b("‹ К плагину", "plugin", ident)],
            HOME,
        ],
    )


def change(db, ident, key, value):
    p = get(db, ident)
    kind = p["settings"][key]["type"]
    if value is None:
        p["values"].pop(key, None)
    elif (kind == "toggle" and type(value) is bool) or (
        kind != "toggle" and isinstance(value, str) and 0 < len(value) <= 512
    ):
        p["values"][key] = value
    else:
        raise PluginError("Нужно от 1 до 512 символов.")
    save(db, ident, p)
    return settings(db, ident)


def route(db, action, ident, *args):
    if action == "plugin_install":
        return detail(db, registry.install(db, ident, args[0]))
    p = get(db, ident)
    if action == "plugin":
        return detail(db, ident)
    if action == "plugin_settings":
        return settings(db, ident)
    if action == "plugin_rights":
        return rights(db, ident)
    if action in ("plugin_bool", "plugin_clear"):
        return change(db, ident, args[0], args[1] if len(args) > 1 else None)
    if action == "plugin_remove":
        return confirm(
            "Удалить плагин?",
            p["name"]
            + " · Настройки и права будут удалены. Если плагин отвечал за выдачу, автовыдача отключится.",
            "plugin_delete",
            ident,
            back=("plugin", ident),
            submit="Удалить",
        )
    if action == "plugin_delete":
        if db.get("delivery_plugin") == ident:
            db.set("delivery", False)
            db.set("delivery_plugin", None)
        save(db, ident, None)
        db.set("plugin_source:" + ident, None)
        return "Плагин удалён", p["name"], [BACK, HOME]
    if action == "plugin_toggle":
        p["enabled"] = args[0]
        p.pop("error", None)
        save(db, ident, p)
        return detail(db, ident)
    right, grant = args
    if right not in p["permissions"]:
        raise PluginError("Доступ не запрошен.")
    if action == "plugin_right" and (grant or right == "delivery"):
        note = "Плагин получит доступ к выбранным данным или действию."
        if right == "delivery":
            note = (
                "Плагин будет решать по всем новым оплатам при включённой автовыдаче. При сбое или отключении потребуется ручная проверка."
                if grant
                else "Автовыдача отключится. После её повторного включения решения примет сам Vexel."
            )
        return confirm(
            ("Разрешить" if grant else "Отозвать") + " · " + p["name"] + "?",
            Card(RIGHTS[right], note=note),
            "plugin_grant",
            ident,
            right,
            grant,
            back=("plugin_rights", ident),
        )
    if (right in p["grants"]) == grant:
        return rights(db, ident)
    if right == "delivery":
        if grant and db.get("delivery_plugin") not in (None, ident):
            raise PluginError("Сначала отзовите право выдачи у другого плагина.")
        if not grant:
            db.set("delivery", False)
        db.set("delivery_plugin", ident if grant else None)
    if grant:
        p["grants"].append(right)
    else:
        p["grants"].remove(right)
    save(db, ident, p)
    return rights(db, ident)
