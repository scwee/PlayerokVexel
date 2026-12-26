"""Private, local configuration only. No cookie data is accepted over Telegram."""

import getpass
import json
import os
import re
import subprocess
import sys
import tempfile
import time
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


def wizard():
    if not sys.stdin.isatty():
        raise ValueError("Нужен интерактивный терминал")
    from rich.console import Console

    console = Console()
    console.rule("[bold cyan]PLAYEROK VEXEL")
    console.print(
        "Управление доступно одному владельцу в личном чате. Автоматизация выключена."
    )
    owner = int(input("Ваш числовой Telegram ID: ").strip())
    token = getpass.getpass("Токен Telegram-бота от BotFather: ").strip()
    if owner <= 0 or not re.fullmatch(r"\d+:[\w-]{20,}", token):
        raise ValueError("Неверный ID или формат токена")
    if (
        input("Сессия Playerok · Enter для строки cookies или 2 для файла: ").strip()
        == "2"
    ):
        data = read_export(
            input("Путь к файлу Netscape или RTF на Mac: ").strip().strip('"')
        )
    else:
        data = cookies(getpass.getpass("Cookie: token=…; refresh=… (скрытый ввод): "))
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
