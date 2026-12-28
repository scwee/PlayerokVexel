"""Project private events to the smallest granted view. Replies are untrusted."""

import asyncio
import hashlib
import re
import time

from . import sandbox
from .login import looks_sensitive
from .plugins import installed, save


class Plugins:
    def __init__(self, db, notify):
        self.db, self.notify = db, notify
        self.slots = asyncio.Semaphore(3)
        self.last = {}
        self.running = set()
        self.metrics = {}

    def current(self, ident, p):
        return (
            self.db.get("plugins_on")
            and p["enabled"]
            and installed(self.db).get(ident, {}).get("revision") == p["revision"]
        )

    def project(self, kind, body, p):
        rights = p["grants"]
        view = {"kind": kind}
        if kind == "Message" and "messages" in rights:
            msg = body["message"]
            user = msg.get("user") or {}
            if (
                not user.get("id")
                or user["id"] == self.db.get("binding")[1]
                or msg.get("isBulkMessaging")
            ):
                return
            text = msg.get("text") or ""
            if looks_sensitive(text) or re.search(
                r"\b[0-9]{5,15}:[A-Za-z0-9_-]{30,}", text
            ):
                return
            view["text"] = text[:4000]
        elif (
            kind == "DealPaid"
            and ("payments" in rights or "delivery" in rights)
            and body.get("direction") == "OUT"
        ):
            user = body.get("user") or {}
            item = (body.get("item") or {}).get("id")
            view["item_id"] = item
            if "stock" in rights:
                view["stock"] = self.db.count(item)
        else:
            return
        if "user" in rights:
            view["user"] = {key: user.get(key) for key in ("id", "username")}
        return view

    async def invoke(self, ident, p, event, deciding):
        try:
            async with self.slots:
                if not self.current(ident, p):
                    return
                source = self.db.get("plugin_source:" + ident)
                if (
                    not isinstance(source, str)
                    or hashlib.sha256(source.encode()).hexdigest() != p["digest"]
                ):
                    raise ValueError
                self.running.add(ident)
                start = time.monotonic()
                peak = None
                try:
                    result, peak = await sandbox.run(source, event, p["values"])
                finally:
                    self.running.discard(ident)
                    active = installed(self.db)
                    self.metrics = {
                        key: v for key, v in self.metrics.items() if key in active
                    }
                    if ident in active:
                        self.metrics[ident] = (
                            peak,
                            round((time.monotonic() - start) * 1000),
                        )
            if not self.current(ident, p):
                return
            if deciding and result in ("deliver", "hold"):
                return result
            if result == "notify" and "notify" in p["grants"]:
                now = time.monotonic()
                if now - self.last.get(ident, -60) >= 60:
                    self.last[ident] = now
                    await self.notify(
                        "error",
                        "Сигнал плагина · " + p["name"],
                        "Проверьте новые события магазина.",
                        ("plugins",),
                    )
                return
            if result != "ok" or deciding:
                raise ValueError
        except (OSError, ValueError, RuntimeError, asyncio.TimeoutError):
            if self.current(ident, p):
                p["enabled"] = False
                p["error"] = (
                    "Остановлен. Проверьте песочницу, формат ответа и разрешения."
                )
                save(self.db, ident, p)
                await self.notify(
                    "error",
                    "Плагин остановлен · " + p["name"],
                    p["error"],
                    ("plugins",),
                )

    async def decide(self, ident, body):
        p = installed(self.db).get(ident)
        if not p or "delivery" not in p["grants"]:
            return
        event = self.project("DealPaid", body, p)
        if event:
            event["decision"] = True
            if await self.invoke(ident, p, event, True) == "deliver":
                return p

    async def dispatch(self, kind, body, skip):
        if kind not in ("DealPaid", "Message") or not self.db.get("plugins_on"):
            return
        jobs = []
        for ident, p in installed(self.db).items():
            if not p["enabled"] or ident == skip:
                continue
            event = self.project(kind, body, p)
            if event:
                jobs.append(self.invoke(ident, p, event, False))
        await asyncio.gather(*jobs)
