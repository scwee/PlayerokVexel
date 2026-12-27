"""Parse a bounded Playerok export in memory. Never include a value in diagnostics."""

import json
import re
import time
from pathlib import Path

LIMIT = 128 * 1024
KEYS = ("token", "refresh")
HEADER = "# Netscape HTTP Cookie File"
BAD = "Не удалось прочитать cookies Playerok. Проверьте формат и срок действия."


def _rtf(raw):
    """Plain-text subset used by TextEdit. No file references or embedded objects."""
    source = raw.decode("latin-1")
    if not source.startswith("{\\rtf1") or re.search(
        r"\\(?:bin|object|pict|field|filetbl|htmltag)\b", source, re.I
    ):
        raise ValueError(BAD)
    text = []
    skip = False
    stack = []
    for token in re.finditer(
        r"\\([a-zA-Z]+)(-?\d+)? ?|\\'([0-9a-fA-F]{2})|\\(\r\n|[\s\S])|([{}])|([^{}\\\r\n]+)",
        source,
    ):
        word, number, hexbyte, char, brace, normal = token.groups()
        if brace == "{":
            if len(stack) >= 64:
                raise ValueError(BAD)
            stack.append(skip)
        elif brace == "}":
            if not stack:
                raise ValueError(BAD)
            skip = stack.pop()
        elif skip:
            continue
        elif word in ("fonttbl", "colortbl", "stylesheet", "info") or char == "*":
            skip = True
        elif word in ("par", "line") or char in ("\r", "\n", "\r\n"):
            text.append("\n")
        elif word == "tab":
            text.append("\t")
        elif char in ("{", "}", "\\"):
            text.append(char)
        elif hexbyte:
            text.append(chr(int(hexbyte, 16)))
        elif word == "u" and number:
            # Cookie values are ASCII. Never silently join across a non-ASCII escape.
            text.append("\ufffd")
        elif normal:
            text.append(normal)
    if stack:
        raise ValueError(BAD)
    return "".join(text)


def _records(text):
    if text.startswith(("[", "{")):
        data = json.loads(text)
        if isinstance(data, dict):
            data = data.get("cookies")
        if not isinstance(data, list):
            raise ValueError(BAD)
        for obj in data:
            if not isinstance(obj, dict):
                raise ValueError(BAD)
            if obj.get("name") not in KEYS:
                continue
            expires = obj.get("expirationDate", obj.get("expires", 0))
            if expires in (None, -1):
                expires = 0
            if type(expires) not in (int, float):
                raise ValueError(BAD)
            yield (
                obj.get("domain"),
                obj.get("path", "/"),
                int(expires),
                obj["name"],
                obj.get("value"),
            )
    elif "\t" in text:
        for line in text.splitlines():
            row = line.removeprefix("#HttpOnly_").split("\t")
            if (
                len(row) == 7
                and row[5] in KEYS
                and row[4].isascii()
                and row[4].isdigit()
            ):
                yield row[0], row[2], int(row[4]), row[5], row[6]
    else:
        text = re.sub(r"^cookie\s*:\s*", "", text, flags=re.I)
        for part in re.split(r"[;\r\n]", text):
            key, sep, value = part.strip().partition("=")
            if sep and key.strip() in KEYS:
                yield "playerok.com", "/", 0, key.strip(), value.strip()


def normalize(pairs):
    if not pairs.get("token"):
        raise ValueError("Нет действующей cookie token.")
    rows = [HEADER]
    for key in KEYS:
        if key not in pairs:
            continue
        value, expiry = pairs[key]
        if (
            not isinstance(value, str)
            or not re.fullmatch(r"[!#-+\--:<-\[\]-~]{1,16384}", value)
            or type(expiry) is not int
            or not 0 <= expiry <= 253402300799
            or (expiry and expiry <= time.time())
        ):
            raise ValueError(BAD)
        rows.append(f".playerok.com\tTRUE\t/\tTRUE\t{expiry}\t{key}\t{value}")
    return "\n".join(rows) + "\n"


def pairs_from(text):
    pairs = {}
    text = text.strip().removeprefix("\ufeff").strip()
    if not text or len(text.encode("utf-8")) > LIMIT:
        raise ValueError(BAD)
    for domain, path, expiry, key, value in _records(text):
        if (
            not isinstance(domain, str)
            or domain.lower() not in ("playerok.com", ".playerok.com")
            or path not in ("/", "/graphql")
            or (expiry and expiry <= time.time())
        ):
            continue
        if key in pairs and pairs[key] != (value, expiry):
            raise ValueError("В экспорте несколько разных сессий.")
        pairs[key] = (value, expiry)
    if "\t" not in text and not text.startswith(("[", "{")) and "refresh" not in pairs:
        raise ValueError("Для строки нужны token и refresh.")
    return pairs


def cookies(text):
    try:
        return normalize(pairs_from(text))
    except (ValueError, OverflowError, RecursionError):
        raise ValueError(BAD) from None


def parse_bytes(raw):
    if not 0 < len(raw) <= LIMIT:
        raise ValueError("Размер файла должен быть от 1 байта до 128 КиБ.")
    try:
        text = _rtf(raw) if raw.startswith(b"{\\rtf") else raw.decode("utf-8-sig")
        return cookies(text)
    except (ValueError, OverflowError, RecursionError):
        raise ValueError(BAD) from None


def read_export(path):
    with Path(path).expanduser().open("rb") as stream:
        return parse_bytes(stream.read(LIMIT + 1))


def masked(data):
    return "\n".join(f"{key}=••••••" for key in pairs_from(data))
