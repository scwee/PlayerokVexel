"""On-demand process counters for the private /health screen."""

import os
import shutil
import time

import psutil

from .plugins import installed
from .ui import Card, HOME, button as b

ERRORS = (OSError, psutil.Error, NotImplementedError)
MISSING = "нет данных"


def size(value):
    if value >= 1 << 30:
        return f"{value / (1 << 30):.1f} ГиБ"
    return f"{value / (1 << 20):.1f} МиБ"


def snapshot(pid):
    try:
        proc = psutil.Process(pid)
        with proc.oneshot():
            cpu = proc.cpu_times()
            return proc.create_time(), cpu.user + cpu.system, proc.memory_info().rss
    except ERRORS:
        return None


def sample(root, bridge_pid):
    # Compare process identities as the bridge may restart during the sample.
    pids = [os.getpid()] + ([bridge_pid] if bridge_pid else [])
    start = time.monotonic()
    before = [snapshot(pid) for pid in pids]
    time.sleep(0.3)
    after = [snapshot(pid) for pid in pids]
    elapsed = time.monotonic() - start
    valid = [
        (old, new)
        for old, new in zip(before, after)
        if old and new and old[0] == new[0] and new[1] >= old[1]
    ]
    cpu = memory = MISSING
    if len(valid) == len(pids):
        cpu = f"{sum(new[1] - old[1] for old, new in valid) * 100 / elapsed:.1f}%"
        memory = size(sum(new[2] for old, new in valid))
    python = size(after[0][2]) if after[0] else MISSING
    rust = "остановлен"
    if bridge_pid:
        rust = size(after[1][2]) if len(valid) == 2 else MISSING
    available = ()
    if not os.environ.get("VEXEL_CONTAINER"):
        try:
            ram = psutil.virtual_memory()
            available = (
                ("RAM доступно в ОС", f"{size(ram.available)} из {size(ram.total)}"),
            )
        except ERRORS:
            pass
    disk = MISSING
    try:
        usage = shutil.disk_usage(root)
        disk = f"{size(usage.free)} из {size(usage.total)}"
    except ERRORS:
        pass
    return (
        ("CPU · 100% = 1 ядро", cpu),
        ("RAM · Python + Rust", memory),
        ("Python", python),
        ("Rust SDK", rust),
        *available,
        ("Свободно на диске", disk),
    )


def plugins_view(db, runtime):
    rows = []
    for ident, p in installed(db).items():
        result = runtime.metrics.get(ident)
        if ident in runtime.running:
            info = "выполняется"
        elif result:
            peak, ms = result
            info = f"{size(peak) if peak else MISSING} · {ms} мс"
        else:
            info = "нет запусков"
        rows.append((p["name"], info))
    return (
        "🧩  Ресурсы плагинов",
        Card(
            "Пик RSS и время последнего вызова"
            if rows
            else "Нет установленных плагинов.",
            tuple(rows),
            note="Время включает запуск песочницы. Статистика сбрасывается при перезапуске.",
        ),
        [
            [b("↻ Обновить", "plugin_metrics"), b("‹ Состояние", "health")],
            [b("Плагины", "plugins")],
            HOME,
        ],
    )
