"""Small, persistent order summaries. Never store the full deal or chat messages."""

import json
import secrets
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import InvalidOperation
from html import escape
from urllib.parse import quote

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .labels import state
from .store import cents, rub
from .ui import clip

ICONS = {
    "PAID": "💳",
    "SENT": "📦",
    "CONFIRMED": "✅",
    "CONFIRMED_AUTOMATICALLY": "✅",
    "CLOSED": "✅",
    "ROLLED_BACK": "↩️",
    "CANCELED": "↩️",
    "CANCELLED": "↩️",
}
FINAL = frozenset(ICONS) - {"PAID", "SENT"}


def clean(value, size):
    return clip(" ".join((value or "").split()), size)


def playerok_link(label, path, value):
    text = escape(label)
    if not value or value in (".", "..") or len(value) > 512:
        return text
    url = "https://playerok.com/" + path.format(quote(value, safe=""))
    return f'<a href="{url}">{text}</a>'


@dataclass(frozen=True)
class Order:
    deal: str
    chat: str
    buyer: str
    username: str
    item: str
    title: str
    amount: int | None
    status: str
    problem: bool | None
    created: float | None
    # Older saved cards lack a slug. Link metadata is not part of refund approval.
    slug: str = field(default="", compare=False)

    @classmethod
    def read(cls, data, account):
        item = data.get("item") or {}
        chat = (data.get("chat") or {}).get("id")
        user = data.get("user") or {}
        if (
            data.get("direction") != "OUT"
            or (item.get("user") or {}).get("id") != account
            or user.get("id") == account
            or not data.get("id")
            or not chat
            or not item.get("id")
            or data.get("status") not in ICONS
        ):
            return None
        try:
            amount = cents(item.get("price"))
        except (ValueError, InvalidOperation):
            amount = None
        try:
            date = datetime.fromisoformat(
                str(data.get("createdAt")).replace("Z", "+00:00")
            )
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            created = date.timestamp()
        except (ValueError, OverflowError):
            created = None
        return cls(
            data["id"],
            chat,
            user.get("id") or "",
            (user.get("username") or "").strip(),
            item["id"],
            clean(item.get("name"), 220) or "Лот",
            amount,
            data["status"],
            data.get("hasProblem"),
            created,
            (item.get("slug") or "").strip(),
        )

    @property
    def name(self):
        return clean(self.username, 72) or "Покупатель"

    @property
    def icon(self):
        return "⚠️" if self.problem else ICONS.get(self.status, "💬")

    @property
    def price(self):
        return rub(self.amount) if self.amount is not None else "—"

    def refundable(self, db):
        return bool(
            self.status == "PAID"
            and self.problem is False
            and self.buyer
            and self.amount
            and not db.refund_blocked(self.deal)
        )

    def card(self, db, token, *, history=False):
        status = state({"status": self.status, "hasProblem": self.problem})
        header = "История заказа · " if history else ""
        buyer = playerok_link(self.name, "profile/{}/products", self.username)
        product = playerok_link(self.title, "products/{}", self.slug)
        text = (
            f"{self.icon} <b>{header}{escape(status)}</b>\n\n"
            f"Покупатель  ·  <b>{buyer}</b>\n"
            f"Товар  ·  {product}\n"
            f"Сумма  ·  <b>{self.price}</b>\n\n"
            f"Заказ  ·  <code>{escape(self.deal)}</code>"
        )
        buttons = [
            InlineKeyboardButton(
                text="Открыть чат",
                url="https://playerok.com/chats/" + quote(self.chat, safe=""),
            )
        ]
        refund = db.action("refund:" + self.deal)
        if refund and self.status == "PAID":
            if refund["state"] in ("check", "pending"):
                text += "\n\n⚠️ Результат возврата нужно проверить на Playerok."
            elif refund["state"] == "checked":
                text += "\n\nВозврат сверен вручную."
        if not history and self.refundable(db):
            buttons.append(
                InlineKeyboardButton(
                    text="Сделать возврат", callback_data="refund:" + token
                )
            )
        return text, InlineKeyboardMarkup(inline_keyboard=[buttons])


def unpack(row):
    details = json.loads(row["details"])
    if "name" in details:  # Older cards only stored a display name.
        name = details.pop("name")
        details["username"] = "" if name == "Покупатель" else name
    return Order(**details)


class OrderBook:
    """One current card per conversation, plus editable individual history entries."""

    def __init__(self, db):
        self.db = db
        db.executescript("""
        CREATE TABLE IF NOT EXISTS forum_orders(
            group_id INTEGER NOT NULL, chat TEXT NOT NULL, deal TEXT NOT NULL,
            details TEXT NOT NULL, current INTEGER NOT NULL, mid INTEGER,
            token TEXT NOT NULL, dirty INTEGER NOT NULL,
            PRIMARY KEY(group_id,deal)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS forum_current ON forum_orders(group_id,chat)
            WHERE current=1;
        CREATE INDEX IF NOT EXISTS forum_dirty ON forum_orders(group_id,chat)
            WHERE dirty=1;
        CREATE TABLE IF NOT EXISTS forum_refresh(
            group_id INTEGER NOT NULL, deal TEXT NOT NULL, paid INTEGER NOT NULL,
            PRIMARY KEY(group_id,deal)
        );
        """)

    def latest(self, group, chat):
        return self.db.execute(
            "SELECT * FROM forum_orders WHERE group_id=? AND chat=? AND current=1",
            (group, chat),
        ).fetchone()

    def get(self, group, deal):
        return self.db.execute(
            "SELECT * FROM forum_orders WHERE group_id=? AND deal=?", (group, deal)
        ).fetchone()

    def save(self, group, order, *, paid=False, force=False):
        old = self.get(group, order.deal)
        details = json.dumps(asdict(order), ensure_ascii=False)
        with self.db:
            if old:
                previous = unpack(old)
                if old["chat"] != order.chat or (
                    previous.status != order.status
                    and (
                        previous.status in FINAL
                        or (previous.status == "SENT" and order.status == "PAID")
                    )
                ):
                    return False
                if old["details"] == details and not force:
                    return bool(old["dirty"])
                self.db.execute(
                    "UPDATE forum_orders SET details=?,dirty=1,token=? WHERE group_id=? AND deal=?",
                    (details, secrets.token_urlsafe(16), group, order.deal),
                )
                return True
            top = self.latest(group, order.chat)
            current = True
            mid = None
            if top:
                prior = unpack(top)
                current = (
                    order.created > prior.created
                    if order.created is not None
                    and prior.created is not None
                    and order.created != prior.created
                    else paid
                )
                if current:
                    # Move the original message to the new order, keeping the previous
                    # summary as a separate entry without any refund action.
                    mid = top["mid"]
                    self.db.execute(
                        "UPDATE forum_orders SET current=0,mid=NULL,dirty=1 WHERE group_id=? AND deal=?",
                        (group, prior.deal),
                    )
            self.db.execute(
                "INSERT INTO forum_orders VALUES(?,?,?,?,?,?,?,1)",
                (
                    group,
                    order.chat,
                    order.deal,
                    details,
                    current,
                    mid,
                    secrets.token_urlsafe(16),
                ),
            )
        return True

    def posted(self, group, deal, mid):
        with self.db:
            self.db.execute(
                "UPDATE forum_orders SET mid=?,dirty=0 WHERE group_id=? AND deal=?",
                (mid, group, deal),
            )

    def dirty(self, group, chat):
        return self.db.execute(
            "SELECT * FROM forum_orders WHERE group_id=? AND chat=? AND dirty=1 "
            "ORDER BY current DESC,rowid",
            (group, chat),
        ).fetchall()

    def next_chat(self, group):
        row = self.db.execute(
            "SELECT chat FROM forum_orders WHERE group_id=? AND dirty=1 LIMIT 1",
            (group,),
        ).fetchone()
        return row[0] if row else None

    def queue_lookup(self, group, deal, paid):
        with self.db:
            self.db.execute(
                "INSERT INTO forum_refresh VALUES(?,?,?) ON CONFLICT(group_id,deal) "
                "DO UPDATE SET paid=max(paid,excluded.paid)",
                (group, deal, paid),
            )

    def finish_lookup(self, group, deal):
        with self.db:
            self.db.execute(
                "DELETE FROM forum_refresh WHERE group_id=? AND deal=?", (group, deal)
            )

    def waiting(self, group):
        return [
            (r["deal"], bool(r["paid"]))
            for r in self.db.execute(
                "SELECT deal,paid FROM forum_refresh WHERE group_id=? ORDER BY rowid",
                (group,),
            )
        ]

    def pending_count(self, group):
        return self.db.execute(
            "SELECT count(*) FROM (SELECT deal FROM forum_orders WHERE group_id=? AND dirty=1 "
            "UNION SELECT deal FROM forum_refresh WHERE group_id=?)",
            (group, group),
        ).fetchone()[0]

    def replace_thread(self, group, chat):
        with self.db:
            self.db.execute(
                "UPDATE forum_orders SET mid=NULL,dirty=current,token=? "
                "WHERE group_id=? AND chat=?",
                (secrets.token_urlsafe(16), group, chat),
            )

    def forget_pending(self, group):
        with self.db:
            self.db.execute("DELETE FROM forum_refresh WHERE group_id=?", (group,))
            self.db.execute(
                "DELETE FROM forum_orders WHERE group_id=? AND mid IS NULL", (group,)
            )
            self.db.execute(
                "UPDATE forum_orders SET dirty=0 WHERE group_id=?", (group,)
            )
