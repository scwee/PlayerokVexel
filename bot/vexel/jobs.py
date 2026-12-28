"""Owner panel jobs. Polling still consumes inputs and one-shot buttons in order."""

import asyncio
import logging
import time
from dataclasses import dataclass

from aiogram.exceptions import TelegramAPIError

from .diagnostics import log
from .ui import HOME, button

# Reads can be abandoned on navigation. Submitted writes must finish exactly once.
WRITES = {
    "cleanup_run",
    "reply",
    "sent",
    "price",
    "edit",
    "read",
    "publish",
    "deliver",
    "refund",
    "draft",
    "check",
    "resolve",
    "login",
    "restart",
    "connect",
    "group",
}
READS = {
    "cleanup_preview",
    "cleanup_analysis",
    "items",
    "chats",
    "reviews",
    "deals",
    "messages",
    "page",
    "chat",
    "deal",
    "lot",
    "prices",
    "audit",
    "attachment",
    "tariffs",
    "preview_refund",
    "sync_helpers",
    "forum_candidate",
    "sync_resume",
    "sync_check",
    "check_updates",
    "cookie_input",
}
MAX_WRITES = 4


def mode(action, profile):
    name, *args = action
    if name == "apply" and args[0] in WRITES or name == "stock_file":
        return "write"
    if (
        name in READS
        or name == "profile"
        and (args or not profile.fresh)
        or name == "confirm"
        and args[0] != "read"
        or name == "input"
        and args[0][0] in ("price", "name", "description")
        or name == "new_lot"
        and args
        or name == "editor"
        and args[1] in ("search", "game", "category", "method")
        or name == "lot_input"
        and args[1] == "search"
    ):
        return "read"
    return None


@dataclass
class Screen:
    mid: int | None
    write: bool
    current: bool = True


class PanelJobs:
    def __init__(self, panel):
        self.panel = panel
        self.serial = asyncio.Lock()
        self.pending = {}
        self.switching = False

    def navigate(self, mid):
        for task, screen in tuple(self.pending.items()):
            screen.current = False
            if not screen.write:
                task.cancel()
            elif mid and screen.mid == mid:
                # The owner reused the progress message for another screen.
                screen.mid = None

    async def close(self):
        self.navigate(None)
        await asyncio.gather(*tuple(self.pending), return_exceptions=True)

    def track(self, screen, action):
        task = asyncio.create_task(self.run(screen, action))
        self.pending[task] = screen
        task.add_done_callback(lambda done: self.pending.pop(done, None))
        return task

    def full(self):
        return sum(screen.write for screen in self.pending.values()) >= MAX_WRITES

    def current(self):
        screen = self.pending.get(asyncio.current_task())
        return screen is None or screen.current

    async def topic_reply(self, msg):
        if self.switching or self.full():
            await self.panel.notify(
                "error",
                "Ответ не отправлен",
                "Дождитесь окончания операций и проверьте чат покупателя.",
                ("audit",),
            )
            return
        self.track(Screen(None, True), ("topic_reply", msg))

    async def start(self, action, mid, write):
        p = self.panel
        if write and self.full():
            return await p.ui.show(
                p.owner,
                "Запрос не принят",
                "Дождитесь окончания предыдущих операций. Новый запрос не отправлен.",
                [[button("Журнал", "audit")], HOME],
                mid=mid,
            )
        if action[0] != "cookie_input":
            loading = await p.ui.show(
                p.owner,
                "⏳  Выполняется",
                "Можно открыть меню. Результат появится после завершения операции."
                if write
                else "Загружаю данные. Можно вернуться в меню.",
                [HOME],
                mid=mid,
            )
            mid = getattr(loading, "message_id", mid)
        if action[:2] in (("apply", "login"), ("apply", "restart")):
            self.switching = True
        if action[:2] == ("apply", "draft"):
            # A later menu action may clear the editor while the save waits for I/O.
            action = (*action, p.detach_editor())
        task = self.track(Screen(mid, write), action)
        # Complete fast requests in this update. Network latency never holds polling.
        await asyncio.wait([task], timeout=0.075)

    async def run(self, screen, action):
        p = self.panel
        try:
            if screen.write:
                async with self.serial:
                    if action[0] == "topic_reply":
                        await p.forum.reply(action[1])
                        return
                    view = await p.view(action)
            else:
                view = await p.view(action)
                if not screen.current:
                    return
            if action[0] == "cookie_input":
                screen.mid = p.login.preview_mid or screen.mid
            await p.present(view, screen.mid, current=screen.current)
        except (TelegramAPIError, OSError, asyncio.TimeoutError):
            p.db.set("notify_fail", int(time.time()))
            log("panel_failed", level=logging.WARNING, reason="telegram")
        except Exception:  # noqa: BLE001 - never expose a background task's parameters
            log("panel_failed", level=logging.ERROR)
            await p.notify(
                "error",
                "Не удалось завершить действие",
                "Проверьте журнал и состояние операции на Playerok.",
                ("audit",),
            )
        finally:
            if action[:2] in (("apply", "login"), ("apply", "restart")):
                if (
                    p.login.committed
                    or action[:2] == ("apply", "restart")
                    and p.engine.draining
                ):
                    p.restart.set()
                else:
                    self.switching = False
