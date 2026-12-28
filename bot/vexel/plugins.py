"""Receive plugin sources without importing them. Only the sandbox may execute a plugin."""

import asyncio
import hashlib
import io
import json
import os
import re
import secrets
import tempfile
from pathlib import Path

from .config import STATE

LIMIT = 128 * 1024


class PluginError(Exception):
    """Fixed messages safe to display in chat."""


def validate_name(name):
    if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,47}\.py", name or "") or re.fullmatch(
        r"(?i)(con|prn|aux|nul|com[0-9]|lpt[0-9])\.py", name
    ):
        raise PluginError(
            "Нужен файл .py. Начните имя с латинской буквы, далее допустимы цифры и подчёркивания. Максимум 48 знаков без расширения."
        )


RIGHTS = {
    "payments": "События оплаты",
    "messages": "Текст входящих сообщений",
    "user": "ID и ник покупателя в событиях",
    "stock": "Остаток оплаченного лота",
    "notify": "Сигнал владельцу по шаблону",
    "delivery": "Решать по всем автовыдачам",
}


def label(text):
    return (
        isinstance(text, str)
        and re.fullmatch(r"[а-яА-ЯёЁa-zA-Z0-9 _-]{1,36}", text)
        and text.strip()
    )


def validate_source(source):
    # Parse a bounded JSON comment only. No Python parser or imports on the host.
    try:
        if not 0 < len(source) <= LIMIT:
            raise ValueError
        line = source.decode("utf-8-sig").split("\n", 1)[0]
        if len(line) > 4096 or not line.startswith("# vexel: "):
            raise ValueError
        meta = json.loads(line[9:])
        if not isinstance(meta, dict) or not label(meta.get("name")):
            raise ValueError
        rights = meta["permissions"]
        if (
            not isinstance(rights, list)
            or not rights
            or not set(rights) <= RIGHTS.keys()
            or len(set(rights)) != len(rights)
        ):
            raise ValueError
        options = meta.get("settings", {})
        if not isinstance(options, dict) or len(options) > 12:
            raise ValueError
        for key, field in options.items():
            if (
                not re.fullmatch("[a-z][a-z0-9_]{0,30}", key)
                or not isinstance(field, dict)
                or not label(field["label"])
                or field["type"] not in ("secret", "text", "toggle")
            ):
                raise ValueError
        return dict(name=meta["name"], permissions=rights, settings=options)
    except (ValueError, TypeError, KeyError, RecursionError) as exc:
        raise PluginError(
            "Нужен .py с заголовком # vexel: и корректным описанием разрешений и настроек."
        ) from exc


class Buffer(io.BytesIO):
    def write(self, data):
        if self.tell() + len(data) > LIMIT:
            raise PluginError("Файл превышает лимит 128 КиБ.")
        return super().write(data)


def folder(subdir):
    path = STATE / subdir
    if path.is_symlink():
        raise PluginError("Каталог плагинов не должен быть ссылкой.")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def save_new(path, source):
    # Publish a complete file atomically, never replacing an existing name.
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / "source"
        staged.write_bytes(source)
        staged.chmod(0o600)
        try:
            os.link(staged, path)
        except FileExistsError as exc:
            raise PluginError("Это имя уже занято. Переименуйте файл.") from exc


async def receive(bot, document):
    if not document:
        raise PluginError("Отправьте плагин как документ .py.")
    name = document.file_name
    validate_name(name)
    if document.file_size is not None and not 0 < document.file_size <= LIMIT:
        raise PluginError("Размер файла должен быть от 1 байта до 128 КиБ.")
    inbox = folder("plugin-inbox")
    if len(list(inbox.glob("*.py"))) >= 20:
        raise PluginError("В очереди уже 20 файлов. Проверьте их на сервере.")
    if (inbox / name).exists():
        raise PluginError(
            "Такой файл уже есть в очереди или установлен. Используйте другое имя."
        )
    buf = Buffer()
    await asyncio.wait_for(bot.download(document, destination=buf), timeout=30)
    source = buf.getvalue()
    validate_source(source)
    save_new(inbox / name, source)
    return hashlib.sha256(source).hexdigest()


def inbox_files():
    directory = STATE / "plugin-inbox"
    if not directory.is_dir() or directory.is_symlink():
        return []
    names = []
    for path in directory.glob("*.py"):
        if not path.is_symlink() and path.is_file():
            try:
                validate_name(path.name)
            except PluginError:
                continue
            names.append(path.name)
    return sorted(names)


def queued(name):

    validate_name(name)
    path = folder("plugin-inbox") / name
    if path.is_symlink() or not path.is_file():
        raise PluginError("Файл отсутствует в очереди или является ссылкой.")
    with path.open("rb") as f:
        source = f.read(LIMIT + 1)
    if len(source) > LIMIT:
        raise PluginError("Размер файла изменился. Проверьте очередь на сервере.")
    return path, source, hashlib.sha256(source).hexdigest()


def discard(name, digest):
    path, _, actual = queued(name)
    if actual != digest:
        raise PluginError("Файл изменился. Удаление отменено.")
    path.unlink()


def installed(db):
    return db.get("sandbox_plugins", {})


def get(db, ident):
    plugin = installed(db).get(ident)
    if not plugin:
        raise PluginError("Плагин удалён. Откройте список заново.")
    return plugin


def save(db, ident, plugin):
    if plugin:
        plugin["revision"] = secrets.token_hex(8)
    db.update("sandbox_plugins", ident, plugin)


def install(db, name, digest):
    path, source, actual = queued(name)
    if digest != actual:
        raise PluginError("Файл изменился.")
    plugin = validate_source(source)
    current = installed(db)
    if len(current) >= 20 or any(
        p["name"] == plugin["name"] or p["file"] == name for p in current.values()
    ):
        raise PluginError("Имя занято или достигнут лимит в 20 плагинов.")
    ident = secrets.token_hex(12)
    plugin.update(file=name, digest=digest, enabled=False, grants=[], values={})
    db.set("plugin_source:" + ident, source.decode("utf-8"))
    save(db, ident, plugin)
    path.unlink()
    return ident
