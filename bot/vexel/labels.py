"""Short, consistent storefront text shared by menus and notifications."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

STATES = {
    "PENDING": "Ожидает оплаты",
    "PAID": "Оплачено",
    "SENT": "Отправлено",
    "CONFIRMED": "Завершено",
    "CONFIRMED_AUTOMATICALLY": "Завершено автоматически",
    "ROLLED_BACK": "Возврат",
    "CANCELED": "Отменено",
    "CANCELLED": "Отменено",
    "APPROVED": "В продаже",
    "SOLD": "Продано",
    "EXPIRED": "Срок истёк",
    "DRAFT": "Черновик",
    "REJECTED": "Отклонено",
    "REMOVED": "Удалено",
    "BLOCKED": "Заблокировано",
    "PENDING_APPROVAL": "На проверке",
    "MODERATION": "На проверке",
    "CLOSED": "Закрыто",
    "ACTIVE": "Активно",
    "INACTIVE": "Снято с продажи",
}


def state(obj):
    if obj.get("hasProblem"):
        return "Открыт спор"
    return (
        STATES.get(obj.get("status"))
        or obj.get("statusDescription")
        or "Статус не указан"
    )


def money(item):
    try:
        n = Decimal(str(item.get("price")))
        if n.is_finite():
            return (
                f"{n:,.2f}".removesuffix(".00").replace(",", "\u202f").replace(".", ",")
                + " ₽"
            )
    except (InvalidOperation, ValueError):
        pass
    return "—"


def stars(obj):
    n = obj.get("rating")
    return (
        "★" * n + "☆" * (5 - n) if isinstance(n, int) and 1 <= n <= 5 else "Без оценки"
    )


def person(user):
    return (user or {}).get("username") or "Система"


def when(text, offset=0):
    if not text:
        return ""
    try:
        moment = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        moment = moment.astimezone(timezone(timedelta(minutes=offset)))
        return moment.strftime("%d.%m · %H:%M")
    except (ValueError, OverflowError):
        return ""


def flag(value):
    return "🟢" if value else "⚪"


def label(item):
    return item.get("name") or item.get("id", "—")


def duration(seconds):
    m = int(seconds) // 60
    if not m:
        return "меньше минуты"
    if m < 60:
        return f"{m} мин"
    if m < 1440:
        return f"{m // 60} ч {m % 60} мин"
    return f"{m // 1440} дн {m // 60 % 24} ч"
