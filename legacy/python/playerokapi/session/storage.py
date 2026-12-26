"""Хранилище Netscape. Значения не попадают в сообщения об ошибках и repr."""
from __future__ import annotations

import os
import tempfile
import time
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from http.cookies import CookieError, SimpleCookie
from pathlib import Path

from ..core.errors import AuthenticationError
from ..models import Credentials

HOST = "playerok.com"


@dataclass(frozen=True)
class Record:
    domain: str
    path: str
    name: str
    value: str = field(repr=False)
    expires: int = 0
    secure: bool = True
    http_only: bool = False
    subdomains: bool = False

    @property
    def key(self) -> tuple[str, str, str]:
        return self.domain.lstrip(".").lower(), self.path, self.name

    def valid(self) -> bool:
        return (self.key[0] == HOST and self.path in {"/", "/graphql"} and bool(self.name)
                and bool(self.value) and not any(c in self.name for c in "=,")
                and not any(ord(c) <= 32 or ord(c) >= 127 or c == ";" for c in self.name + self.value)
                and (self.expires == 0 or self.expires > time.time()))

    def line(self) -> str:
        domain = ("#HttpOnly_" if self.http_only else "") + self.domain
        return "\t".join((domain, str(self.subdomains).upper(), self.path, str(self.secure).upper(),
                          str(self.expires), self.name, self.value))


def parse(line: str) -> Record | None:
    parts = line.removeprefix("#HttpOnly_").split("\t")
    if len(parts) != 7 or parts[0].startswith("#") or not parts[4].isdigit():
        return None
    domain, sub, path, secure, expires, name, value = parts
    return Record(domain, path, name, value, int(expires), secure == "TRUE", line.startswith("#HttpOnly_"),
                  sub == "TRUE")


def updates(headers: tuple[str, ...]) -> list[Record]:
    result = []
    for header in headers:
        try:
            jar = SimpleCookie()
            jar.load(header)
            for name, cookie in jar.items():
                domain = cookie["domain"].lower() or HOST
                path = cookie["path"] or "/"
                expires = 0
                if cookie["max-age"]:
                    age = int(cookie["max-age"])
                    expires = int(time.time()) + age if age > 0 else 1
                elif cookie["expires"]:
                    expires = max(1, int(parsedate_to_datetime(cookie["expires"]).timestamp()))
                item = Record(domain, path, name, cookie.coded_value if cookie.value else "", expires,
                              bool(cookie["secure"]), bool(cookie["httponly"]), bool(cookie["domain"]))
                if item.key[0] == HOST and path in {"/", "/graphql"} and (item.valid() or
                        not item.value or 0 < expires <= time.time()):
                    result.append(item)
        except (CookieError, ValueError, OverflowError, TypeError, OSError):
            continue
    return result


class CookieManager:
    def __init__(self, source: str):
        self.source = source

    def credentials(self) -> Credentials:
        records = [r for line in self.source.splitlines() if (r := parse(line)) and r.valid()]
        records.sort(key=lambda r: -len(r.path))
        if not any(r.name == "token" for r in records):
            raise AuthenticationError("Нет действующего token Playerok в Netscape-файле")
        return Credentials(cookies="; ".join(f"{r.name}={r.value}" for r in records))

    def merged(self, headers: tuple[str, ...]) -> CookieManager:
        changed = {r.key: r for r in updates(headers)}
        if not changed:
            return self
        lines = [line for line in self.source.splitlines() if not (r := parse(line)) or r.key not in changed]
        lines.extend(r.line() for r in changed.values() if r.valid())
        return CookieManager("\n".join(lines) + "\n")


class FileCookieStore:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser().absolute()

    def read(self) -> CookieManager:
        if self.path.is_symlink() or not self.path.is_file() or self.path.stat().st_size > 1024 * 1024:
            raise OSError("Ожидается обычный файл cookies")
        return CookieManager(self.path.read_text(encoding="utf-8"))

    def replace(self, previous: CookieManager, current: CookieManager) -> bool:
        # Не затираем вручную заменённую сессию ответом старого HTTP-запроса.
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                         delete=False) as out:
            tmp = Path(out.name)
            try:
                os.fchmod(out.fileno(), 0o600)
                out.write(current.source)
                out.flush()
                os.fsync(out.fileno())
                if self.read().source != previous.source:
                    return False
                os.replace(tmp, self.path)
                return True
            finally:
                tmp.unlink(missing_ok=True)
