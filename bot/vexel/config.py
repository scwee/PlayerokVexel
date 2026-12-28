"""Local setup, private configuration and interactive session checks."""

import asyncio
import getpass
import json
import os
import re
import sys
import tempfile
import warnings
from pathlib import Path

from .cookie_input import cookies, read_export

ROOT = Path(__file__).resolve().parents[1]
STATE = Path(os.environ.get("VEXEL_HOME", ROOT / "state")).expanduser().resolve()
BINARY = Path(
    os.environ.get(
        "VEXEL_BIN",
        ROOT / ".runtime" / ("vexel-bridge.exe" if os.name == "nt" else "vexel-bridge"),
    )
)


def private_write(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".vexel-write-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(data)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


class SetupError(Exception):
    """Only fixed, non-sensitive setup diagnostics may be shown to the user."""


def hidden(prompt):
    # Never fall back to echoing credentials when the terminal lacks echo control.
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(prompt).strip()
        except (getpass.GetPassWarning, OSError, ValueError) as exc:
            raise SetupError(
                "Скрытый ввод недоступен. Откройте интерактивный SSH-терминал "
                "и запустите bash start.sh setup."
            ) from exc


HELPER_COUNT = 4


def launch_command(action):
    if os.getenv("VEXEL_CONTAINER") == "1":
        prefix = (
            "docker compose exec vexel python -m vexel"
            if action == "approve"
            else "docker compose run --rm vexel"
        )
    else:
        prefix = "Start.bat" if os.name == "nt" else "bash start.sh"
    return f"{prefix} {action}"


def token_id(token):
    if not isinstance(token, str) or not re.fullmatch(
        r"[1-9][0-9]{0,15}:[a-zA-Z0-9_-]{20,}", token
    ):
        return None
    return int(token.partition(":")[0])


def helper_tokens(primary, previous=(), *, optional=True):
    """Keep the previous set intact if setup is skipped or interrupted."""
    if not isinstance(previous, (list, tuple)):
        previous = ()
    if not sys.stdin.isatty():
        raise SetupError("Для настройки помощников нужен интерактивный терминал.")
    print("Для тем в закрытой группе нужны четыре дополнительных бота от BotFather.")
    if optional:
        hint = "оставить прежних" if previous else "пропустить"
        if input(f"1 — настроить помощников, Enter — {hint}: ").strip() != "1":
            return list(previous)
    helpers = []
    ids = {token_id(primary)}
    while len(helpers) < HELPER_COUNT:
        token = hidden(
            f"Помощник {len(helpers) + 1} из {HELPER_COUNT} · токен (Enter — отмена): "
        )
        if not token:
            print("Изменения помощников отменены.")
            return list(previous)
        identity = token_id(token)
        if not identity:
            print("Неверный формат токена. Введите его целиком.")
            continue
        if identity in ids:
            print("Этот бот уже добавлен. Укажите другого помощника.")
            continue
        ids.add(identity)
        helpers.append(token)
    return helpers


def setup_helpers():
    cfg = load()
    helpers = helper_tokens(cfg["token"], cfg.get("helpers", []), optional=False)
    if helpers and cfg.get("helpers") != helpers:
        cfg["helpers"] = helpers
        private_write(STATE / "config.json", json.dumps(cfg))
        print("Настройки сохранены. После запуска откройте /sync в личном чате.")


def session_wizard(console, owner):
    from .credentials import LoginError, preview, seller_dir

    if not sys.stdin.isatty():
        raise SetupError("Для настройки нужен интерактивный терминал.")
    while True:
        console.rule("Вход в Playerok")
        console.print(
            "Enter — строка Cookie    2 — файл TXT, JSON или RTF    3 — два поля    q — отмена"
        )
        choice = input("Способ входа › ").strip().lower()
        if choice == "q":
            raise SetupError("Вход отменён. Сессия не изменена.")
        try:
            if choice == "2":
                path = (
                    input("Перетащите файл в терминал или вставьте путь › ")
                    .strip()
                    .strip("\"'")
                    .replace("\\ ", " ")
                )
                data = read_export(path)
            elif choice in ("", "1"):
                data = cookies(hidden("Вставьте token=…; refresh=… (скрытый ввод) › "))
            elif choice == "3":
                token = hidden("token (скрытый ввод) › ")
                refresh = hidden("refresh (скрытый ввод) › ")
                if any(c in token + refresh for c in ";\r\n\t"):
                    raise ValueError()
                data = cookies(f"token={token}; refresh={refresh}")
            else:
                continue
            console.print("Проверяю сессию в Playerok…")
            candidate = asyncio.run(preview(data))
        except OSError:
            console.print(
                "[yellow]Не удалось прочитать файл. Проверьте путь и права доступа.[/]"
            )
            continue
        except ValueError:
            console.print(
                "[yellow]Проверьте формат и срок cookies. Для строки нужны token и refresh.[/]"
            )
            continue
        except LoginError as exc:
            console.print(str(exc), markup=False)
            continue
        console.print(candidate.mask, markup=False, highlight=False)
        for label, value in candidate.fields():
            console.print(f"{label}  ·  {value}", markup=False, highlight=False)
        if not (seller_dir(STATE, owner, candidate.account) / "panel.sqlite").exists():
            console.print(
                "Новый продавец. Будет создан отдельный склад с настройками по умолчанию."
            )
        while True:
            confirm = (
                input("1 — Подтвердить вход  |  2 — Изменить куки  |  q — Отмена › ")
                .strip()
                .lower()
            )
            if confirm == "1":
                return candidate
            if confirm == "2":
                break
            if confirm == "q":
                raise SetupError("Вход отменён. Сессия не изменена.")


def change_cookies():
    from rich.console import Console

    cfg = load()
    session_wizard(Console(), cfg["owner"]).save(STATE, cfg["owner"])
    print("Сессия подтверждена. Запустите бота.")


def wizard():
    if not sys.stdin.isatty():
        raise SetupError("Для настройки нужен интерактивный терминал.")
    from rich.console import Console

    console = Console()
    console.rule("[bold cyan]PLAYEROK VEXEL")
    console.print(
        "Управление доступно одному владельцу в личном чате. Автоматизация выключена."
    )
    while True:
        raw = (
            input("Ваш числовой Telegram ID: ")
            .strip()
            .strip("\ufeff\u200b\u200e\u200f")
            .strip()
        )
        if re.fullmatch(r"[0-9]{1,16}", raw) and 0 < int(raw) < 2**52:
            owner = int(raw)
            break
        console.print("[yellow]Введите личный Telegram ID цифрами без пробелов и @.[/]")
    console.print("Введите токен бота от BotFather. При вводе символы не отображаются.")
    while True:
        token = hidden("Токен Telegram-бота: ")
        if token_id(token):
            break
        console.print(
            "[yellow]Неверный формат токена. Вставьте токен целиком, включая цифры и двоеточие.[/]"
        )
    candidate = session_wizard(console, owner)
    cfg = {"owner": owner, "token": token}
    previous = []
    if (STATE / "config.json").exists():
        try:
            old = load()
            if old["owner"] == owner and token_id(old["token"]) == token_id(token):
                previous = old.get("helpers", [])
        except (SetupError, ValueError, KeyError, OSError):
            pass
    helpers = helper_tokens(token, previous)
    if helpers:
        cfg["helpers"] = helpers
    candidate.save(STATE, owner)
    private_write(STATE / "config.json", json.dumps(cfg))
    console.print(
        "[green]Готово.[/] После запуска откройте личный чат бота и отправьте /menu."
    )


def load():
    try:
        cfg = json.loads((STATE / "config.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise SetupError(
            "Не удалось прочитать config.json. Проверьте права на каталог данных и повторите настройку."
        ) from exc
    setup = launch_command("setup")
    if (
        not isinstance(cfg, dict)
        or type(cfg.get("owner")) is not int
        or not 0 < cfg["owner"] < 2**52
    ):
        raise SetupError(
            f"В настройках нет корректного ID владельца. Запустите {setup}."
        )
    if not token_id(cfg.get("token")):
        raise SetupError(
            f"В настройках неверный формат токена основного бота. Запустите {setup}."
        )
    if not (STATE / "session.cookies").is_file():
        raise SetupError(f"Не найден файл сессии. Запустите {setup}.")
    return cfg
