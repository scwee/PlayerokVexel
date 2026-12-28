"""Log only explicit event codes, never arbitrary messages, arguments or traces."""

import json
import logging
import os
from datetime import datetime, timezone

EVENTS = frozenset(
    {
        "started",
        "ready",
        "stopped",
        "offline",
        "recovered",
        "delivery_failed",
        "event_deferred",
        "rpc_failure",
        "notification_retry",
        "notification_failed",
        "raise_paused",
        "session_saved",
        "action_started",
        "action_finished",
        "action_failed",
        "worker_failed",
        "panel_failed",
    }
)
REASONS = frozenset(
    {
        "auth",
        "denied",
        "binding",
        "offline",
        "limit",
        "unknown",
        "invalid",
        "storage",
        "overflow",
        "network",
        "protocol",
        "length",
        "bridge",
        "missing",
        "timeout",
        "renewal",
        "telegram",
    }
)
LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
logger = logging.getLogger("vexel")


def safe_reason(value):
    return value if type(value) is str and value in REASONS else "unknown"


class SafeFormatter(logging.Formatter):
    def format(self, record):
        # Even aiogram exception messages can contain Telegram URLs and entire updates.
        event = getattr(record, "vexel_event", None)
        if record.name != "vexel" or type(event) is not str or event not in EVENTS:
            event = "library" if record.name != "vexel" else "redacted"
        data = {
            "time": datetime.fromtimestamp(record.created, timezone.utc).isoformat(
                timespec="seconds"
            ),
            "level": record.levelname if record.levelname in LEVELS else "INFO",
            "event": event,
        }
        if event == "library":
            data["source"] = (
                record.name.partition(".")[0]
                if record.name.partition(".")[0] in {"aiogram", "asyncio", "aiohttp"}
                else "external"
            )
        if getattr(record, "reason", None) is not None:
            data["reason"] = safe_reason(record.reason)
        return json.dumps(data, separators=(",", ":"))


def configure():
    level = os.getenv("VEXEL_LOG_LEVEL", "INFO").upper()
    handler = logging.StreamHandler()
    handler.setFormatter(SafeFormatter())
    logging.basicConfig(
        level=level if level in LEVELS else "INFO", handlers=[handler], force=True
    )
    logging.raiseExceptions = False


def log(event, *, level=logging.INFO, reason=None):
    logger.log(level, "vexel", extra={"vexel_event": event, "reason": reason})
