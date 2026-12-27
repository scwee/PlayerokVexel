import json
import sqlite3
import time
from contextlib import contextmanager
from decimal import Decimal
from hashlib import sha256

from .config import HELPER_COUNT


class BindingError(ValueError):
    """This data directory belongs to another account or owner."""


def cents(raw):
    n = Decimal(str(raw).replace(",", "."))
    if not n.is_finite() or n < 0 or n > 100000000 or n * 100 != int(n * 100):
        raise ValueError("amount")
    return int(n * 100)


def rub(amount):
    return f"{amount // 100},{amount % 100:02d} ₽"


class Store:
    def __init__(self, path, owner, account):
        self.active = set()
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        PRAGMA journal_mode=WAL;
        PRAGMA secure_delete=ON;
        CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS stock(id INTEGER PRIMARY KEY, item TEXT NOT NULL, content TEXT, tag TEXT UNIQUE NOT NULL, deal TEXT UNIQUE);
        CREATE TABLE IF NOT EXISTS actions(k TEXT PRIMARY KEY, kind TEXT, item TEXT, state TEXT, cost INTEGER, ts INTEGER);
        CREATE TABLE IF NOT EXISTS inbox(
            chat TEXT PRIMARY KEY, latest TEXT NOT NULL, name TEXT NOT NULL,
            since INTEGER NOT NULL, total INTEGER NOT NULL,
            bot INTEGER, alert INTEGER, UNIQUE(bot, alert)
        );
        CREATE INDEX IF NOT EXISTS inbox_order ON inbox(since,chat);
        CREATE INDEX IF NOT EXISTS actions_pending ON actions(ts)
            WHERE state NOT IN ('done','checked');
        CREATE TABLE IF NOT EXISTS forum_topics(
            group_id INTEGER NOT NULL, chat TEXT NOT NULL, thread INTEGER NOT NULL,
            slot INTEGER NOT NULL, PRIMARY KEY(group_id,chat), UNIQUE(group_id,thread)
        );
        CREATE TABLE IF NOT EXISTS forum_seen(
            group_id INTEGER NOT NULL, chat TEXT NOT NULL, msg TEXT NOT NULL,
            ts INTEGER NOT NULL, PRIMARY KEY(group_id,chat,msg)
        );
        CREATE INDEX IF NOT EXISTS actions_sent ON actions(item) WHERE kind='sent';
        CREATE INDEX IF NOT EXISTS seen_time ON forum_seen(ts);
        CREATE INDEX IF NOT EXISTS stock_free ON stock(item,deal);
        CREATE INDEX IF NOT EXISTS actions_date ON actions(ts);
        """)
        if self.get("binding", [owner, account]) != [owner, account]:
            self.db.close()
            raise BindingError("different owner or account")
        self.set("binding", [owner, account])

    def get(self, key, default=None):
        row = self.db.execute("SELECT v FROM settings WHERE k=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO settings VALUES(?,?)",
                (key, json.dumps(value, ensure_ascii=False)),
            )

    def update(self, key, entry, value):
        data = self.get(key, {})
        if value is None:
            data.pop(entry, None)
        else:
            data[entry] = value
        self.set(key, data)

    def import_file(self, item, path):
        """Stream a one-shot command line import without holding the whole file."""
        with open(path, encoding="utf-8-sig") as file:
            return self.put(item, file)

    def put(self, item, lines):
        before = self.db.total_changes
        with self.db:
            for content in lines:
                content = content.strip()
                if not content:
                    continue
                if len(content) > 3000:
                    raise ValueError("length")
                tag = sha256((item + "\0" + content).encode()).hexdigest()
                self.db.execute(
                    "INSERT OR IGNORE INTO stock(item,content,tag) VALUES(?,?,?)",
                    (item, content, tag),
                )
        return self.db.total_changes - before

    def count(self, item):
        return self.db.execute(
            "SELECT count(*) FROM stock WHERE item=? AND deal IS NULL", (item,)
        ).fetchone()[0]

    def reserve(self, item, deal):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.action("delivery:" + deal) or self.action("refund:" + deal):
                return None
            row = self.db.execute(
                "SELECT id,content FROM stock WHERE item=? AND deal IS NULL ORDER BY id LIMIT 1",
                (item,),
            ).fetchone()
            if not row:
                return None
            self.db.execute("UPDATE stock SET deal=? WHERE id=?", (deal, row["id"]))
            self.db.execute(
                "INSERT INTO actions VALUES(?,?,?,'pending',0,?)",
                ("delivery:" + deal, "delivery", item, int(time.time())),
            )
            return row["content"]

    def action(self, key):
        return self.db.execute("SELECT * FROM actions WHERE k=?", (key,)).fetchone()

    def refund_blocked(self, deal):
        return bool(
            self.action("delivery:" + deal)
            or self.action("refund:" + deal)
            or self.db.execute(
                "SELECT 1 FROM actions WHERE kind='sent' AND item=? LIMIT 1", (deal,)
            ).fetchone()
        )

    def begin(self, key, kind, item="", cost=0, budget=None):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if kind == "refund" and (
                key != "refund:" + item or self.refund_blocked(item)
            ):
                return False
            if kind == "sent" and self.action("refund:" + item):
                return False
            if budget is not None and self.spent() + cost > budget:
                return False
            return (
                self.db.execute(
                    "INSERT OR IGNORE INTO actions VALUES(?,?,?,'pending',?,?)",
                    (key, kind, item, cost, int(time.time())),
                ).rowcount
                == 1
            )

    def link_draft(self, operation, item):
        if not isinstance(item, str) or not item:
            raise ValueError("draft")
        with self.db:
            self.db.execute(
                "UPDATE actions SET item=? WHERE k=? AND kind='draft' AND state='pending'",
                (item, operation),
            )

    def spent(self):
        day = int(time.time()) // 86400 * 86400
        return self.db.execute(
            "SELECT coalesce(sum(cost),0) FROM actions WHERE ts>=? AND kind='raise'",
            (day,),
        ).fetchone()[0]

    def finish(self, key, state="done"):
        with self.db:
            self.db.execute("UPDATE actions SET state=? WHERE k=?", (state, key))
            if key.startswith("delivery:") and state in ("done", "sent", "checked"):
                self.db.execute(
                    "UPDATE stock SET content=NULL WHERE deal=?", (key[9:],)
                )

    @contextmanager
    def performing(self, key):
        """Only live work is hidden. After a crash all unfinished rows need review."""
        self.active.add(key)
        try:
            yield
        except BaseException:
            if self.action(key)["state"] == "pending":
                self.finish(key, "check")
            raise
        else:
            self.finish(key)
        finally:
            self.active.discard(key)

    def checked(self, key):
        record = self.action(key)
        if (
            record
            and key not in self.active
            and record["state"] not in ("done", "checked")
        ):
            self.finish(key, "checked")

    def pending(self, limit=20, offset=0):
        exclude = (
            " AND k NOT IN (" + ",".join("?" for _ in self.active) + ")"
            if self.active
            else ""
        )
        return self.db.execute(
            "SELECT * FROM actions WHERE state NOT IN ('done','checked')"
            + exclude
            + " ORDER BY ts DESC, rowid DESC LIMIT ? OFFSET ?",
            (*self.active, limit, offset),
        ).fetchall()

    def history(self, limit, offset):
        return self.db.execute(
            "SELECT * FROM actions WHERE state IN ('done','checked') ORDER BY rowid DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()

    def blocked(self, kind, item):
        return bool(
            self.db.execute(
                "SELECT 1 FROM actions WHERE item=? AND kind=? AND state NOT IN ('done','checked') LIMIT 1",
                (item, kind),
            ).fetchone()
        )

    def incoming(self, chat, msg, name):
        """One queue entry per conversation. Never retain the message body."""
        with self.db:
            return (
                self.db.execute(
                    "INSERT INTO inbox(chat,latest,name,since,total) VALUES(?,?,?,?,1)"
                    " ON CONFLICT(chat) DO UPDATE SET latest=excluded.latest,"
                    " name=excluded.name, total=inbox.total+1, bot=NULL, alert=NULL"
                    " WHERE inbox.latest<>excluded.latest",
                    (chat, msg, " ".join(name.split())[:40], int(time.time())),
                ).rowcount
                == 1
            )

    def waiting(self, chat):
        return self.db.execute("SELECT * FROM inbox WHERE chat=?", (chat,)).fetchone()

    def latest_incoming(self, chat):
        row = self.waiting(chat)
        return row["latest"] if row else None

    def bind_alert(self, chat, latest, bot, mid):
        if type(bot) is not int or type(mid) is not int or mid <= 0:
            return
        with self.db:
            self.db.execute(
                "UPDATE inbox SET bot=NULL, alert=NULL WHERE bot=? AND alert=?",
                (bot, mid),
            )
            self.db.execute(
                "UPDATE inbox SET bot=?, alert=? WHERE chat=? AND latest=?",
                (bot, mid, chat, latest),
            )

    def unbind_alert(self, bot, mid):
        if type(bot) is int:
            with self.db:
                self.db.execute(
                    "UPDATE inbox SET bot=NULL, alert=NULL WHERE bot=? AND alert=?",
                    (bot, mid),
                )

    def alert_chat(self, bot, mid):
        row = self.db.execute(
            "SELECT chat FROM inbox WHERE bot=? AND alert=?", (bot, mid)
        ).fetchone()
        return row[0] if row else None

    def inbox_count(self):
        return self.db.execute("SELECT count(*) FROM inbox").fetchone()[0]

    def inbox_page(self, limit, offset=0):
        return self.db.execute(
            "SELECT * FROM inbox ORDER BY since,chat LIMIT ? OFFSET ?", (limit, offset)
        ).fetchall()

    def answered(self, chat, latest):
        # A buyer may write again while the seller is reading or sending.
        with self.db:
            return (
                self.db.execute(
                    "DELETE FROM inbox WHERE chat=? AND latest=?", (chat, latest)
                ).rowcount
                == 1
            )

    def topic(self, group, chat):
        return self.db.execute(
            "SELECT thread,slot FROM forum_topics WHERE group_id=? AND chat=?",
            (group, chat),
        ).fetchone()

    def topic_chat(self, group, thread):
        row = self.db.execute(
            "SELECT chat FROM forum_topics WHERE group_id=? AND thread=?",
            (group, thread),
        ).fetchone()
        return row[0] if row else None

    def link_topic(self, group, chat, thread, slot):
        if not chat or thread <= 1 or not 0 <= slot < HELPER_COUNT:
            raise ValueError("topic")
        with self.db:
            self.db.execute(
                "INSERT INTO forum_topics(group_id,chat,thread,slot) VALUES(?,?,?,?)"
                " ON CONFLICT(group_id,chat) DO UPDATE SET thread=excluded.thread,slot=excluded.slot",
                (group, chat, thread, slot),
            )

    def topic_count(self, group):
        return self.db.execute(
            "SELECT COUNT(*) FROM forum_topics WHERE group_id=?", (group,)
        ).fetchone()[0]

    def seen(self, group, chat, msg):
        return (
            self.db.execute(
                "SELECT 1 FROM forum_seen WHERE group_id=? AND chat=? AND msg=?",
                (group, chat, msg),
            ).fetchone()
            is not None
        )

    def mark_seen(self, group, chat, msg):
        now = int(time.time())
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO forum_seen VALUES(?,?,?,?)",
                (group, chat, msg, now),
            )
            self.db.execute("DELETE FROM forum_seen WHERE ts<?", (now - 7 * 86400,))

    def pending_count(self):
        return self.db.execute(
            "SELECT count(*) FROM actions WHERE state NOT IN ('done','checked')"
        ).fetchone()[0] - len(self.active)

    def inventory(self):
        counts = {key: 0 for key in self.get("products", {})}
        counts.update(
            self.db.execute(
                "SELECT item,count(*) FROM stock WHERE deal IS NULL GROUP BY item"
            )
        )
        return sorted(counts.items(), key=lambda row: (row[1], row[0]))

    def stock_total(self):
        return self.db.execute(
            "SELECT count(*) FROM stock WHERE deal IS NULL"
        ).fetchone()[0]
