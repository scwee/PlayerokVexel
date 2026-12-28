"""Read-only checks of public GitHub releases for Playerok Vexel."""

import asyncio
import os
import re
import time

import aiohttp
from aiogram.exceptions import TelegramAPIError

from . import __version__
from .ui import button

INTERVAL = 6 * 3600
PROJECT_REPO = "scwee/PlayerokVexel"


def repository(value):
    name = (
        value.strip()
        .removeprefix("https://github.com/")
        .rstrip("/")
        .removesuffix(".git")
    )
    if not re.fullmatch(
        r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,99}", name
    ):
        raise ValueError("repository")
    return name.lower()


def version(tag):
    if not isinstance(tag, str) or not re.fullmatch(
        r"v?[0-9]{1,9}(?:\.[0-9]{1,9}){2}", tag
    ):
        raise ValueError("tag")
    return tuple(map(int, tag.removeprefix("v").split(".")))


async def latest(repo):
    url = f"https://api.github.com/repos/{repository(repo)}/releases/latest"
    async with (
        aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=7),
            headers={"User-Agent": f"Playerok-Vexel/{__version__}"},
        ) as client,
        client.get(url, allow_redirects=False) as response,
    ):
        if response.status == 404:
            return None
        if response.status != 200:
            raise ValueError("GitHub")
        data = await response.json()
    if (
        not isinstance(data, dict)
        or data.get("draft") is not False
        or data.get("prerelease") is not False
    ):
        raise ValueError("release")
    tag = data.get("tag_name")
    version(tag)
    return tag


class Updates:
    def __init__(self, db, ui, owner):
        self.db, self.ui, self.owner = db, ui, owner
        self.lock = asyncio.Lock()
        self.wake = asyncio.Event()
        if not self.repo and os.getenv("VEXEL_REPO"):
            try:
                self.db.set("release_repo", repository(os.environ["VEXEL_REPO"]))
            except ValueError:
                pass

    @property
    def repo(self):
        return self.db.get("release_repo")

    @property
    def enabled(self):
        return bool(self.repo and self.db.get("release_auto", True))

    @property
    def available(self):
        result = self.db.get("release_result", {})
        tag = result.get("tag")
        if not tag or result.get("repo") != self.repo:
            return False
        try:
            return version(tag) > version(__version__)
        except ValueError:
            return False

    def configure(self, repo, enabled):
        self.db.set("release_repo", repository(repo))
        self.db.set("release_auto", enabled)
        self.wake.set()

    async def check(self, automatic=False):
        async with self.lock:
            repo = self.repo
            if not repo or (automatic and not self.enabled):
                return
            try:
                tag = await latest(repo)
                result = {"tag": tag}
            except (
                aiohttp.ClientError,
                asyncio.TimeoutError,
                ValueError,
                RecursionError,
            ):
                result = {"error": True}
            if repo != self.repo:
                return
            self.db.set("release_result", dict(result, repo=repo, ts=int(time.time())))
            tag = result.get("tag")
            if (
                not tag
                or version(tag) <= version(__version__)
                or not automatic
                or not self.enabled
            ):
                return
            key = f"notified:{repo}"
            if version(tag) <= version(self.db.get(key, "0.0.0")):
                return
            await self.ui.show(
                self.owner,
                "🔄  Доступно обновление",
                f"Установлено · {__version__}\nНовая версия · {tag}\nИсточник · {repo}\nУстановка вручную.",
                [[self.link(repo, tag)], [button("Обновления", "updates")]],
                notification=True,
            )
            self.db.set(key, tag)

    @staticmethod
    def link(repo, tag):
        return button(
            "Открыть релиз ↗", "url", f"https://github.com/{repo}/releases/tag/{tag}"
        )

    def view(self):
        repo = self.repo
        lines = [f"Установлено · {__version__}"]
        rows = []
        if repo:
            lines.extend(
                [
                    f"GitHub · {repo}",
                    "Автопроверка каждые 6 часов"
                    if self.enabled
                    else "Автопроверка выключена",
                ]
            )
            info = self.db.get("release_result", {})
            if info.get("repo") == repo:
                lines.append(
                    time.strftime(
                        "Проверено · %d.%m.%Y %H:%M UTC", time.gmtime(info["ts"])
                    )
                )
                tag = info.get("tag")
                if info.get("error"):
                    lines.append("Не удалось проверить релиз. Повторите позже.")
                elif not tag:
                    lines.append(
                        "Нет доступного релиза. Проверьте адрес и публичность репозитория."
                    )
                elif version(tag) > version(__version__):
                    lines.append(f"Доступно обновление · {tag}")
                    rows.append([self.link(repo, tag)])
                else:
                    lines.append(f"Последний релиз · {tag}. Обновлений нет.")
            rows.extend(
                [
                    [button("Проверить сейчас", "check_updates")],
                    [
                        button(
                            ("Выключить" if self.enabled else "Включить")
                            + " автопроверку",
                            "update_auto",
                            repo,
                            not self.enabled,
                        )
                    ],
                ]
            )
        else:
            lines.append(
                "Проверяйте новые версии раз в 6 часов. Установка остаётся ручной."
            )
            rows.append([button("Включить автопроверку", "update_source")])
        rows.extend(
            [
                [
                    button(
                        "Изменить источник" if repo else "Другой источник",
                        "ask",
                        "repository",
                    )
                ],
                [button("‹ Главное меню", "home")],
            ]
        )
        return "🔄  Обновления", "\n".join(lines), rows

    async def watch(self):
        while True:
            self.wake.clear()
            try:
                await self.check(automatic=True)
            except (TelegramAPIError, OSError, asyncio.TimeoutError):
                # A failed Telegram notification must not stop order processing.
                self.db.set("notify_fail", int(time.time()))
            try:
                await asyncio.wait_for(self.wake.wait(), INTERVAL)
            except asyncio.TimeoutError:
                pass
