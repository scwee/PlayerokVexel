"""Receive plugin sources without importing them. Installation is local only."""

import ast
import asyncio
import hashlib
import io
import os
import re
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


def validate_source(source):
    if not 0 < len(source) <= LIMIT:
        raise PluginError("Размер файла должен быть от 1 байта до 128 КиБ.")
    try:
        tree = ast.parse(source.decode("utf-8-sig"))
    except (ValueError, SyntaxError, RecursionError, UnicodeError) as exc:
        raise PluginError("Проверьте синтаксис Python и кодировку UTF-8.") from exc
    handlers = [
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "on_event"
    ]
    if len(handlers) == 1:
        args = handlers[0].args
        count = len(args.posonlyargs) + len(args.args)
        if (
            count - len(args.defaults) <= 3
            and (count >= 3 or args.vararg)
            and None not in args.kw_defaults
        ):
            return
    raise PluginError("Нужна функция async def on_event(kind, body, notify).")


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
    if (folder("plugins") / name).exists() or (inbox / name).exists():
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


def approve(name, digest):
    path, source, actual = queued(name)
    if actual != digest:
        raise PluginError("SHA-256 не совпадает. Проверьте содержимое файла.")
    validate_source(source)
    save_new(folder("plugins") / name, source)
    path.unlink()
