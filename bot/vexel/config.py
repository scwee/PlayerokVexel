"""Private, local configuration only. No cookie data is accepted over Telegram."""

import getpass
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import warnings
from pathlib import Path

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
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(data)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def cookies(text):
    pairs = {}
    text = text.strip().removeprefix("\ufeff")
    if "\t" in text:
        for line in text.splitlines():
            row = line.removeprefix("#HttpOnly_").split("\t")
            if (
                len(row) != 7
                or row[0].lstrip(".") != "playerok.com"
                or row[2] not in ("/", "/graphql")
            ):
                continue
            if row[4].isdigit() and (int(row[4]) == 0 or int(row[4]) > time.time()):
                pairs[row[5]] = (row[6], row[4])
    else:
        for part in text.removeprefix("Cookie:").strip().split(";"):
            k, sep, v = part.strip().partition("=")
            if sep and k in ("token", "refresh"):
                pairs[k] = (v, "0")
        if "refresh" not in pairs:
            raise ValueError("Нужны token и refresh")
    if not pairs.get("token", ("",))[0]:
        raise ValueError("Нет действующей cookie token")
    rows = ["# Netscape HTTP Cookie File"]
    for k, (v, expiry) in pairs.items():
        if (
            not v
            or not re.fullmatch(r"[a-zA-Z0-9._-]+", k)
            or any(c in v for c in ";\r\n\t ")
        ):
            if k in ("token", "refresh"):
                raise ValueError("Проверьте значения cookies")
            continue
        rows.append(f".playerok.com\tTRUE\t/\tTRUE\t{expiry}\t{k}\t{v}")
    return "\n".join(rows) + "\n"


def read_export(path):
    raw = Path(path).expanduser().read_bytes()
    if raw.startswith(b"{\\rtf"):
        if sys.platform != "darwin":
            raise ValueError("Для RTF нужен macOS. Экспортируйте обычный текст.")
        raw = subprocess.run(
            [
                "/usr/bin/textutil",
                "-format",
                "rtf",
                "-convert",
                "txt",
                "-stdin",
                "-stdout",
            ],
            input=raw,
            stdout=subprocess.PIPE,
            check=True,
        ).stdout
    return cookies(raw.decode("utf-8-sig"))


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
        if re.fullmatch(r"[0-9]+:[a-zA-Z0-9_-]{20,}", token):
            break
        console.print(
            "[yellow]Неверный формат токена. Вставьте токен целиком, включая цифры и двоеточие.[/]"
        )
    while True:
        choice = input(
            "Сессия Playerok · Enter для строки cookies или 2 для файла: "
        ).strip()
        try:
            if choice == "2":
                path = (
                    input("Путь к файлу Netscape или RTF на Mac: ").strip().strip('"')
                )
                data = read_export(path)
            elif choice in ("", "1"):
                data = cookies(hidden("Cookie: token=…; refresh=… (скрытый ввод): "))
            else:
                console.print("[yellow]Нажмите Enter или введите 2.[/]")
                continue
        except (OSError, subprocess.SubprocessError, UnicodeError):
            console.print(
                "[yellow]Не удалось прочитать файл cookies. Проверьте путь, права и кодировку UTF-8.[/]"
            )
            continue
        except ValueError:
            console.print(
                "[yellow]Проверьте cookies Playerok. Для строки нужны непустые token и refresh, для файла — действующая cookie token.[/]"
            )
            continue
        break
    private_write(STATE / "session.cookies", data)
    private_write(STATE / "config.json", json.dumps({"owner": owner, "token": token}))
    console.print("[green]Готово.[/] Откройте личный чат бота и отправьте /menu.")


def load():
    cfg = json.loads((STATE / "config.json").read_text(encoding="utf8"))
    if not isinstance(cfg.get("owner"), int) or cfg["owner"] <= 0:
        raise ValueError("owner")
    if not (STATE / "session.cookies").is_file():
        raise ValueError("cookies")
    return cfg
