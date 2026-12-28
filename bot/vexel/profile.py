"""Private seller report. Only aggregate values are retained between views."""

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import InvalidOperation

from .bridge import Failure
from .store import cents
from .ui import HOME, Card, clip
from .ui import button as b

UNKNOWN = "Нет данных"
WINDOWS = (("24 часа", 1), ("7 дней", 7), ("30 дней", 30), ("Всё время", None))
HORIZONS = ((2, "Через 2 часа"), (24, "Через сутки"), (48, "Через 2 дня"))
SALES = {"CONFIRMED", "CONFIRMED_AUTOMATICALLY"}
REFUND = "ROLLED_BACK"
OFFSETS = sorted(
    {h * 60 for h in range(-12, 15)}
    | {-570, -210, -150, 210, 270, 330, 345, 390, 525, 570, 630, 765}
)
CACHE_SECONDS = 60


def seller_offset(db):
    value = db.get("profile_utc_offset", 180)
    return value if type(value) is int and value in OFFSETS else 180


def offset_name(minutes):
    hours, remainder = divmod(abs(minutes), 60)
    return f"UTC{'+' if minutes >= 0 else '−'}{hours}" + (
        f":{remainder:02d}" if remainder else ""
    )


def amount(value):
    try:
        return cents(value)
    except (ValueError, InvalidOperation, OverflowError):
        return None


def price(value):
    if value is None:
        return UNKNOWN
    whole, fraction = divmod(value, 100)
    number = f"{whole:,}".replace(",", "\u202f")
    return number + (f",{fraction:02d}" if fraction else "") + " ₽"


def instant(value):
    try:
        date = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return date.timestamp() if date.tzinfo else None
    except (ValueError, OSError, OverflowError):
        return None


def finished(deal):
    events = (
        {"DEAL_ROLLED_BACK", "ROLLED_BACK"}
        if deal["status"] == REFUND
        else {"DEAL_CONFIRMED", "DEAL_CONFIRMED_AUTOMATICALLY", *SALES}
    )
    dates = [
        stamp
        for log in deal.get("logs") or []
        if log
        and log.get("event") in events
        and (stamp := instant(log.get("createdAt"))) is not None
    ]
    return max(dates) if dates else instant(deal.get("completedAt"))


def credit_amount(credit, gross):
    """Use a seller's credit. Do not subtract a fee twice or assume a commission rate."""
    value = amount(credit.get("value"))
    fee = amount(credit.get("fee"))
    if value is None or (gross is not None and value > gross):
        return None
    if credit.get("fee") is not None and fee is None:
        return None
    if not fee:
        return value
    if value == gross and value >= fee:
        return value - fee
    if gross == value + fee:
        return value
    return None


@dataclass
class Totals:
    count: int = 0
    net: int | None = 0
    gross: int | None = 0

    def add(self, gross, net):
        self.count += 1
        self.net = self.net + net if self.net is not None and net is not None else None
        self.gross = (
            self.gross + gross if self.gross is not None and gross is not None else None
        )

    def show(self):
        return f"{self.count} шт.  ·  {price(self.net)}"

    def commission(self):
        if self.gross is None or self.net is None:
            return UNKNOWN
        return price(self.gross - self.net)


def linked_credits(orders, credits):
    """Some accounts identify a sale only via deal.transaction.id."""
    links = {}
    for row in orders or ():
        tx_id = (row.get("transaction") or {}).get("id")
        if tx_id:
            links[tx_id] = row["id"] if tx_id not in links else None
    for tx in credits or ():
        if tx.get("operation") != "SELL" or tx.get("direction") != "IN":
            continue
        key = (tx.get("props") or {}).get("dealId")
        if tx.get("id") in links:
            linked = links[tx["id"]]
            key = linked if not key or linked == key else None
        yield key, tx


def credit_index(orders, credits):
    result = {}
    for key, tx in linked_credits(orders, credits):
        if not key or tx.get("status") not in {"PROCESSING", "CONFIRMED", REFUND}:
            continue
        # A second transaction is not necessarily a second sale.
        result[key] = tx if key not in result else None
    return result


def summarize(orders, credits, now):
    sales = [Totals() for _ in WINDOWS]
    refunds = [Totals() for _ in WINDOWS]
    dates_missing = set()
    products = {}
    incomplete = False
    index = credit_index(orders, credits)
    for deal in orders or ():
        if deal.get("direction") != "OUT":
            continue
        status = deal.get("status")
        if status not in SALES and status != REFUND:
            continue
        returned = status == REFUND
        totals = refunds if returned else sales
        gross = amount((deal.get("item") or {}).get("price"))
        tx = index.get(deal["id"])
        net = None
        if tx and (tx["status"] == REFUND) == returned:
            net = credit_amount(tx, gross)
        stamp = finished(deal)
        if stamp is None or stamp > now:
            dates_missing.add(returned)
        if not returned and stamp is not None and now - 30 * 86400 <= stamp <= now:
            name = " ".join(((deal.get("item") or {}).get("name") or "").split())
            if not name or net is None:
                incomplete = True
            else:
                products.setdefault(name, Totals()).add(gross, net)
        for (_, days), row in zip(WINDOWS, totals):
            if days is None or (
                stamp is not None and now - days * 86400 <= stamp <= now
            ):
                row.add(gross, net)

    def lines(totals, returned, fees=False):
        return "\n".join(
            f"{label}  ·  "
            + (
                UNKNOWN
                if orders is None or (days and returned in dates_missing)
                else row.commission()
                if fees
                else row.show()
            )
            for (label, days), row in zip(WINDOWS, totals)
        )

    top = UNKNOWN
    if orders is not None and not incomplete and False not in dates_missing:
        ranked = sorted(products.items(), key=lambda pair: pair[1].net, reverse=True)
        top = (
            "\n".join(f"{clip(name, 37)}  ·  {row.show()}" for name, row in ranked[:3])
            or "Нет продаж"
        )
    return (
        lines(sales, False),
        lines(refunds, True),
        lines(sales, False, fees=True),
        top,
    )


def forecast(balance, orders, credits, now):
    """Project only dated sale holds that reconcile exactly to the frozen balance."""
    current = amount(balance.get("withdrawable"))
    frozen = amount(balance.get("frozen"))
    unknown = [None] * len(HORIZONS)
    if current is None or frozen is None:
        return current, unknown
    holds = [
        (key, tx)
        for key, tx in linked_credits(orders, credits)
        if tx.get("status") == "PROCESSING"
    ]
    if frozen == 0 and not holds:
        return current, [current] * len(HORIZONS)
    completed = {
        row["id"]: amount((row.get("item") or {}).get("price"))
        for row in orders or ()
        if row.get("direction") == "OUT" and row.get("status") in SALES
    }
    releases = {}
    for key, tx in holds:
        props = tx.get("props") or {}
        if key not in completed or key in releases:
            return current, unknown
        value = credit_amount(tx, completed[key])
        spent = props.get("alreadySpent")
        used = 0 if spent is None or spent is False else amount(spent)
        due = instant(tx.get("statusExpirationDate"))
        if value is None or used is None or used > value or due is None or due <= now:
            return current, unknown
        releases[key] = (due, value - used)
    if sum(value for _, value in releases.values()) != frozen:
        return current, unknown
    return current, [
        current
        + sum(value for due, value in releases.values() if due <= now + hours * 3600)
        for hours, _ in HORIZONS
    ]


async def history(api, op):
    """Follow all pages. Never publish a partial page as the lifetime total."""
    after = None
    cursors = set()
    rows = {}
    total = None
    required = (
        ("id", "status", "direction")
        if op == "seller_history"
        else ("id", "status", "direction", "operation")
    )
    while True:
        page = await api.call(op, after=after)
        if not isinstance(page, dict) or not isinstance(page.get("items"), list):
            raise Failure("protocol")
        count = page.get("total")
        if count is not None:
            if (
                type(count) is not int
                or count < 0
                or (total is not None and count != total)
            ):
                raise Failure("protocol")
            total = count
        before = len(rows)
        for row in page["items"]:
            if not isinstance(row, dict) or not all(
                isinstance(row.get(k), str) and row[k] for k in required
            ):
                raise Failure("protocol")
            key = row["id"]
            if key in rows and rows[key] != row:
                raise Failure("protocol")
            rows[key] = row
        after = page.get("next")
        if after is None:
            if total is not None and len(rows) != total:
                raise Failure("protocol")
            return list(rows.values())
        if (
            not isinstance(after, str)
            or not after
            or after in cursors
            or before == len(rows)
        ):
            raise Failure("protocol")
        cursors.add(after)


class SellerProfile:
    def __init__(self, db, api):
        self.db = db
        self.api = api
        self.cached = None

    @property
    def offset(self):
        return seller_offset(self.db)

    def settings(self, minutes=None):
        if minutes is not None:
            if type(minutes) is not int or minutes not in OFFSETS:
                raise ValueError("timezone")
            self.db.set("profile_utc_offset", minutes)
        active = self.offset
        rows = [[b("Москва", "timezone", 180), b("Екатеринбург", "timezone", 300)]]
        for start in range(0, len(OFFSETS), 4):
            rows.append(
                [
                    b(
                        ("✓ " if value == active else "") + offset_name(value),
                        "timezone",
                        value,
                    )
                    for value in OFFSETS[start : start + 4]
                ]
            )
        rows.append([b("‹ Настройки", "auto"), b("👤 Профиль", "profile")])
        return (
            "🕓  Часовой пояс",
            Card(
                "Время в профиле  ·  " + offset_name(active),
                note="Выберите смещение от UTC. Периоды отсчитываются назад от времени отчёта. Дневной бюджет по-прежнему обновляется в полночь UTC.",
            ),
            rows,
        )

    async def collect(self):
        profile = await self.api.call("profile")
        if not profile or profile.get("id") != self.api.account:
            raise Failure("binding")
        notes = []
        data = {}
        for op in ("seller_history", "seller_credits", "balance"):
            try:
                data[op] = await (
                    self.api.call(op) if op == "balance" else history(self.api, op)
                )
            except (Failure, OSError, asyncio.TimeoutError) as exc:
                if str(exc) in ("auth", "binding"):
                    raise
                data[op] = None
        now = time.time()
        orders, credits = data["seller_history"], data["seller_credits"]
        balance = data["balance"] or {}
        sales, refunds, fees, top = summarize(orders, credits, now)
        current, future = forecast(balance, orders, credits, now)
        lines = ["Сейчас  ·  " + price(current)] + [
            f"{label}  ·  {price(value)}" for (_, label), value in zip(HORIZONS, future)
        ]
        if orders is None:
            notes.append("Не удалось получить всю историю сделок.")
        elif orders:
            notes.append("Суммы после комиссии. Без учёта себестоимости.")
        if None in future:
            notes.append("Для прогноза не хватает подтверждённых сумм или сроков.")
        else:
            notes.append(
                "Прогноз по срокам разморозки, без новых операций и комиссии за вывод."
            )
        fields = [
            (title, price(amount(balance[key])))
            for key, title in (
                ("value", "Баланс"),
                ("available", "Доступно для покупок"),
                ("frozen", "Заморожено"),
                ("pendingIncome", "Ожидается"),
            )
            if balance.get(key) is not None
        ]
        if profile.get("unreadChatsCounter") is not None:
            fields.append(("Непрочитанные чаты", profile["unreadChatsCounter"]))
        return (
            now,
            "👤  " + clip(profile.get("username") or "Профиль", 64),
            tuple(fields),
            (
                ("✅  Завершённые продажи", sales),
                ("↩️  Возвраты", refunds),
                ("Комиссия по продажам", fees),
                ("🏆  По начислениям за 30 дней", top),
                ("💳  Доступно к выводу", "\n".join(lines)),
            ),
            "\n".join(notes),
        )

    @property
    def fresh(self):
        return (
            self.cached is not None
            and time.monotonic() - self.cached[0] < CACHE_SECONDS
        )

    async def view(self, refresh=False):
        if refresh or not self.fresh:
            self.cached = None
            report = await self.collect()
            self.cached = time.monotonic(), report
        now, title, fields, entries, note = self.cached[1]
        offset = self.offset
        local = datetime.fromtimestamp(now, timezone(timedelta(minutes=offset)))
        return (
            title,
            Card(
                lead=f"{local:%d.%m.%Y · %H:%M}  {offset_name(offset)}",
                fields=fields,
                entries=entries,
                note=note,
            ),
            [
                [b("↻ Обновить", "profile", True), b("Часовой пояс", "timezone")],
                [b("Сделки", "deals"), b("Чаты", "chats")],
                [b("🔐 Сессия и куки", "cookies")],
                HOME,
            ],
        )
