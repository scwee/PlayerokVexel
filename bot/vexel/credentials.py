"""Private, local session state. The active seller and their credentials change atomically."""

import asyncio
import hashlib
import json
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field

from . import config
from .cookie_input import HEADER, KEYS, masked, normalize, pairs_from
from .labels import money

BINDING = "# Vexel account "
ERRORS = {
    "auth": "Playerok отклонил сессию. Войдите на сайте и обновите куки.",
    "denied": "Playerok отказал в доступе. Проверьте сессию на сайте.",
    "limit": "Playerok временно ограничил запросы. Повторите позже.",
    "network": "Не удалось связаться с Playerok. Проверьте соединение.",
    "binding": "Аккаунт изменился во время проверки. Повторите ввод.",
    "file": "Не удалось сохранить сессию. Проверьте доступ к каталогу данных.",
}


class LoginError(Exception):
    def __init__(self, reason="bridge"):
        super().__init__(
            ERRORS.get(
                reason, "Не удалось проверить вход. Проверьте сборку и соединение."
            )
        )


def valid_account(value):
    return (
        isinstance(value, str)
        and 0 < len(value) <= 128
        and value.isprintable()
        and value.strip() == value
    )


def legacy_binding(root):
    path = root / "panel.sqlite"
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT v FROM settings WHERE k='binding'").fetchone()
        return json.loads(row[0]) if row else None


def seller_dir(root, owner, account):
    # Existing installations keep the original DB pair at the top level.
    if not account or legacy_binding(root) == [owner, account]:
        return root
    key = hashlib.sha256(f"{owner}/{account}".encode()).hexdigest()
    return root / "accounts" / key


def active_account(root, owner):
    with (root / "session.cookies").open(encoding="utf-8-sig") as file:
        for line in file:
            if line.startswith(BINDING):
                identity = json.loads(line[len(BINDING) :])
                if (
                    not isinstance(identity, list)
                    or len(identity) != 2
                    or identity[0] != owner
                    or not valid_account(identity[1])
                ):
                    raise config.SetupError(
                        "Сессия принадлежит другому владельцу. Проверьте настройки."
                    )
                return identity[1]
    binding = legacy_binding(root)
    if binding:
        if binding[0] != owner:
            raise config.SetupError(
                "База принадлежит другому владельцу. Проверьте настройки."
            )
        return binding[1]
    return None


def saved_session(owner, account, data):
    if not valid_account(account):
        raise LoginError("binding")
    binding = BINDING + json.dumps([owner, account])
    return normalize(pairs_from(data)).replace(HEADER, HEADER + "\n" + binding, 1)


def merge_update(data, update):
    pairs = pairs_from(data)
    if not isinstance(update, dict) or not update or update.keys() - set(KEYS):
        raise LoginError()
    for key, item in update.items():
        if not isinstance(item, list) or len(item) != 2:
            raise LoginError()
        if key == "refresh" and item[0] == "":
            pairs.pop(key, None)
        else:
            pairs[key] = tuple(item)
    return normalize(pairs)


def bridge_env():
    return {
        k: os.environ[k]
        for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "PATH", "HOME")
        if k in os.environ
    }


@dataclass(frozen=True)
class Candidate:
    account: str
    username: str
    rating: object
    reviews: object
    balance: object
    withdrawable: object
    data: str = field(repr=False)

    def fields(self):
        def rub(value):
            return money({"price": value}) if value is not None else "Нет данных"

        return (
            ("Ник", self.username),
            (
                "Рейтинг",
                str(self.rating).replace(".", ",")
                if self.rating is not None
                else "Нет данных",
            ),
            ("Отзывы", self.reviews if self.reviews is not None else "Нет данных"),
            ("Баланс", rub(self.balance)),
            ("К выводу", rub(self.withdrawable)),
        )

    def save(self, root, owner):
        try:
            config.private_write(
                root / "session.cookies", saved_session(owner, self.account, self.data)
            )
        except (OSError, ValueError):
            raise LoginError("file") from None

    @property
    def mask(self):
        return masked(self.data)


async def preview(data, expected=None):
    """Use only the one-shot read-only probe, with secrets on private pipes."""
    data = normalize(pairs_from(data))
    header = "; ".join(k + "=" + value for k, (value, _) in pairs_from(data).items())
    try:
        proc = await asyncio.create_subprocess_exec(
            str(config.BINARY),
            "--preview",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=bridge_env(),
        )
        try:
            output, _ = await asyncio.wait_for(
                proc.communicate((header + "\n").encode()), 55
            )
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
        info = json.loads(output)
        if not isinstance(info, dict):
            raise LoginError()
        if proc.returncode or not valid_account(info.get("id")):
            raise LoginError(info.get("fatal"))
        if expected is not None and info["id"] != expected:
            raise LoginError("binding")
        if info.get("sessionUpdate"):
            data = merge_update(data, info["sessionUpdate"])
        name = info.get("username") or "Нет данных"
        if not isinstance(name, str) or not name.isprintable():
            raise LoginError()
        return Candidate(
            info["id"],
            name[:64],
            info.get("rating"),
            info.get("reviews"),
            info.get("balance"),
            info.get("withdrawable"),
            data,
        )
    except asyncio.TimeoutError:
        raise LoginError("network") from None
    except (OSError, ValueError, TypeError):
        raise LoginError() from None
