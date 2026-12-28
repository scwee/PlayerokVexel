"""Owner-controlled maintenance of Vexel's own cache and panel database."""

import asyncio
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from .build_cache import inspect_cache
from .config import BINARY
from .profile import seller_offset, offset_name
from .resources import size
from .ui import Card, HOME, button as b, confirm

DAY = 86400
MODES = {"safe": "Безопасный", "standard": "Стандартный", "economy": "Экономный"}
DAYS = {"safe": None, "standard": 90, "economy": 30}
BACK = [b("‹ Очистка", "cleanup")]
# Preserve every key, and keep complete delivery, refund, sent and money records.
OLD = """kind IN ('reply','read','edit','draft','price') AND state IN ('done','checked')
       AND cost=0 AND ts<?"""
EXPIRED = "k GLOB 'cooldown:*' AND CAST(v AS INTEGER)>0 AND CAST(v AS INTEGER)<?"


def stamp(ts, offset):
    return datetime.fromtimestamp(ts + offset * 60, timezone.utc).strftime(
        "%d.%m.%Y %H:%M"
    )


def clean_db(conn, mode, now, apply, weekly):
    days = DAYS[mode]
    deleted = 0
    # Limit each transaction so live requests can keep using the database.
    for table, where, cutoff in [
        ("settings", EXPIRED, now),
        ("forum_seen", "ts<?", now - 7 * DAY),
        ("actions", OLD, now - (days or 0) * DAY),
    ]:
        if table == "actions" and days is None:
            continue
        if not apply:
            deleted += conn.execute(
                f"SELECT count(*) FROM {table} WHERE {where}", (cutoff,)
            ).fetchone()[0]
            continue
        while True:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                rows = conn.execute(
                    f"SELECT rowid FROM {table} WHERE {where} LIMIT 500", (cutoff,)
                ).fetchall()
                if not rows:
                    break
                keys = [(r[0],) for r in rows]
                if table == "actions":
                    conn.executemany(
                        "INSERT OR IGNORE INTO action_keys SELECT k FROM actions WHERE rowid=?",
                        keys,
                    )
                conn.executemany(f"DELETE FROM {table} WHERE rowid=?", keys)
                deleted += len(keys)
            if len(keys) < 500:
                break
    if apply and days and weekly:
        conn.execute("PRAGMA optimize").fetchall()
    return deleted


def disk_db(path, mode, now, apply, weekly):
    # Never open stream.sqlite or create a missing database.
    conn = sqlite3.connect(path.as_uri() + "?mode=rw", timeout=0.25, uri=True)
    try:
        conn.execute("PRAGMA secure_delete=ON")
        count = clean_db(conn, mode, now, apply, weekly)
        if (
            apply
            and mode != "safe"
            and length(Path(str(path) + "-wal")) >= 16 * 1024**2
        ):
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        return count
    finally:
        conn.close()


def length(path):
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def files(root, mode, now, apply):
    temp = build = 0
    for path in root.glob(".vexel-write-*.tmp"):
        if path.is_symlink() or not path.is_file():
            continue
        stat = path.stat()
        if now - stat.st_mtime >= 3600:
            if apply:
                path.unlink()
            temp += stat.st_size
    skipped = False
    try:
        if not apply or mode == "economy":
            build = inspect_cache(root, BINARY, remove=apply)
    except OSError:
        skipped = True
    return temp, build, skipped


class Cleanup:
    def __init__(self, panel):
        self.panel = panel
        self.db = panel.db
        self.lock = asyncio.Lock()
        path = self.db.db.execute("PRAGMA database_list").fetchone()[2]
        self.path = Path(path) if path else None

    @property
    def mode(self):
        return self.db.get("cleanup_mode", "standard")

    @property
    def enabled(self):
        return self.db.get("cleanup_enabled", True)

    def home(self):
        offset = seller_offset(self.db)
        history = self.db.get("cleanup_history", [])
        return (
            "🧹 Очистка и оптимизация",
            Card(
                fields=(
                    ("Автоочистка", "Включена" if self.enabled else "Выключена"),
                    ("Режим", MODES[self.mode]),
                    ("Ежедневно", "03:00 " + offset_name(offset)),
                    (
                        "Последний запуск",
                        stamp(history[0]["ts"], offset)
                        if history
                        else "Ещё не запускалась",
                    ),
                ),
                note=self.description(self.mode)
                + " Склад, заказы, резервы, финансовые операции и ключи защиты от повторов сохраняются.",
            ),
            [
                [b("Очистить сейчас", "cleanup_preview")],
                [b("Настроить автоочистку", "cleanup_settings")],
                [
                    b("Анализ хранилища", "cleanup_analysis"),
                    b("История", "cleanup_history"),
                ],
                [b("‹ Состояние", "health")],
                HOME,
            ],
        )

    @staticmethod
    def description(mode):
        note = "Временные файлы старше часа, истёкшие кнопки и кеш."
        if DAYS[mode]:
            note += f" Детали завершённых ответов, прочтений, правок и черновиков старше {DAYS[mode]} дней. Обслуживание SQLite."
        if mode == "economy":
            note += " Очистка кеша установщика. Следующая установка потребует полной сборки."
        return note

    def settings(self):
        return (
            "Расписание очистки",
            Card(
                "Ежедневно в 03:00 по времени продавца. Пропущенный запуск выполняется в тот же день после подключения.",
                entries=tuple(
                    (name, self.description(mode)) for mode, name in MODES.items()
                ),
            ),
            [
                [
                    b(
                        "Выключить" if self.enabled else "Включить",
                        "cleanup_enable",
                        not self.enabled,
                    )
                ],
                *[
                    [b(("✓ " if k == self.mode else "") + name, "cleanup_mode", k)]
                    for k, name in MODES.items()
                ],
                BACK,
            ],
        )

    def expire(self):
        ui = self.panel.ui
        tick = time.monotonic()
        old = [k for k, (deadline, _) in ui.actions.items() if deadline <= tick]
        for k in old:
            ui.actions.pop(k, None)
        for key, buttons in tuple(ui.by_message.items()):
            if not any(k in ui.actions for k in buttons):
                ui.by_message.pop(key, None)
        for key, deadline in tuple(ui.fallback.items()):
            if deadline <= tick:
                ui.fallback.pop(key, None)
        profile = self.panel.catalog.profile
        if not profile.fresh:
            profile.cached = None
        return len(old)

    async def perform(self, apply, now):
        mode = self.mode
        weekly = now - self.db.get("cleanup_optimized", 0) >= 7 * DAY
        if self.path:
            count = await asyncio.to_thread(
                disk_db, self.path, mode, now, apply, weekly
            )
        else:
            count = clean_db(self.db.db, mode, now, apply, weekly)
        if apply and weekly and DAYS[mode]:
            self.db.set("cleanup_optimized", now)
        temp, build, skipped = await asyncio.to_thread(
            files, self.panel.root, mode, now, apply
        )
        total = temp + (build if mode == "economy" else 0)
        if apply:
            buttons = self.expire()
            return dict(
                ts=now,
                mode=mode,
                rows=count,
                buttons=buttons,
                bytes=total,
                skipped=skipped,
            )
        return Card(
            MODES[mode],
            fields=(
                ("База панели", size(length(self.path)) if self.path else "В памяти"),
                ("Старые временные файлы", size(temp)),
                ("Кеш установщика", "пропущен" if skipped else size(build)),
                ("К удалению с диска", size(total)),
                ("Записей к очистке", count),
            ),
            note=self.description(mode)
            + " Освободившиеся страницы базы повторно используются SQLite.",
        )

    async def run(self, now, manual):
        async with self.lock:
            try:
                entry = await self.perform(True, now)
            except (OSError, sqlite3.Error):
                entry = dict(ts=now, mode=self.mode, error=True)
            entry["manual"] = manual
            self.db.set(
                "cleanup_history", [entry, *self.db.get("cleanup_history", [])[:19]]
            )
            return entry

    def summary(self, entry):
        if entry.get("error"):
            return "Очистка не завершена. Проверьте права и доступность базы."
        return (
            f"{MODES[entry['mode']]} · файлы {size(entry['bytes'])} · записей {entry['rows']} · кнопок {entry['buttons']}"
            + (" · кеш сборки пропущен" if entry["skipped"] else "")
        )

    async def tick(self, now):
        local = now + seller_offset(self.db) * 60
        day = local // DAY
        if (
            not self.enabled
            or self.lock.locked()
            or local % DAY < 3 * 3600
            or day <= self.db.get("cleanup_day", -1)
        ):
            return
        entry = await self.run(now, False)
        self.db.set("cleanup_day", day)
        if entry.get("error"):
            await self.panel.notify(
                "error", "Автоочистка", self.summary(entry), ("health",)
            )

    async def watch(self):
        while True:
            await asyncio.sleep(60)
            try:
                await self.tick(int(time.time()))
            except (OSError, sqlite3.Error):
                # A busy or unavailable disk must not stop order processing.
                await asyncio.sleep(300)

    async def view(self, action, *args):
        if action == "cleanup":
            return self.home()
        if action == "cleanup_settings":
            return self.settings()
        if action == "cleanup_history":
            entries = self.db.get("cleanup_history", [])
            page = args[0] if args else 0
            nav = []
            if page:
                nav.append(b("‹ Новее", "cleanup_history", page - 1))
            if len(entries) > (page + 1) * 8:
                nav.append(b("Ранее ›", "cleanup_history", page + 1))
            return (
                "История очисток",
                Card(
                    "Последние 20 запусков" if entries else "Запусков пока нет.",
                    entries=tuple(
                        (
                            stamp(e["ts"], seller_offset(self.db))
                            + (" · вручную" if e["manual"] else " · авто"),
                            self.summary(e),
                        )
                        for e in entries[page * 8 : (page + 1) * 8]
                    ),
                ),
                ([nav] if nav else []) + [BACK],
            )
        if self.lock.locked():
            return "Идёт очистка", "Дождитесь завершения операции.", [BACK]
        if action == "cleanup_enable":
            self.db.set("cleanup_enabled", args[0])
            return self.settings()
        if action == "cleanup_mode":
            return confirm(
                MODES[args[0]],
                self.description(args[0]),
                "cleanup_set",
                args[0],
                back=("cleanup_settings",),
            )
        if action == "cleanup_set":
            if args[0] not in MODES:
                raise ValueError
            self.db.set("cleanup_mode", args[0])
            return self.settings()
        if action == "cleanup_run":
            if args[0] != self.mode:
                return "Режим изменился", "Проверьте объём ещё раз.", [BACK]
            entry = await self.run(int(time.time()), True)
            return (
                "Очистка" if entry.get("error") else "Очистка завершена",
                self.summary(entry),
                [BACK, HOME],
            )
        if action not in ("cleanup_preview", "cleanup_analysis"):
            raise ValueError
        async with self.lock:
            try:
                card = await self.perform(False, int(time.time()))
            except (OSError, sqlite3.Error):
                return "Анализ недоступен", "Проверьте доступ к файлам и базе.", [BACK]
        if action == "cleanup_analysis":
            return (
                "Анализ хранилища",
                card,
                [[b("Очистить сейчас", "cleanup_preview")], BACK],
            )
        return confirm(
            "Очистить сейчас?",
            card,
            "cleanup_run",
            self.mode,
            back=("cleanup",),
            submit="Очистить",
        )
