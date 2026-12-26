import json
import sqlite3
import time
from decimal import Decimal
from hashlib import sha256


def cents(raw):
    n = Decimal(str(raw).replace(",", "."))
    if not n.is_finite() or n < 0 or n > 100000000 or n * 100 != int(n * 100):
        raise ValueError("amount")
    return int(n * 100)


def rub(amount):
    return f"{amount // 100},{amount % 100:02d} ₽"


class Store:
    def __init__(self, path, owner, account):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        PRAGMA journal_mode=WAL;
        PRAGMA secure_delete=ON;
        CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS stock(id INTEGER PRIMARY KEY, item TEXT NOT NULL, content TEXT, tag TEXT UNIQUE NOT NULL, deal TEXT UNIQUE);
        CREATE TABLE IF NOT EXISTS actions(k TEXT PRIMARY KEY, kind TEXT, item TEXT, state TEXT, cost INTEGER, ts INTEGER);
        CREATE INDEX IF NOT EXISTS stock_free ON stock(item,deal);
        CREATE INDEX IF NOT EXISTS actions_date ON actions(ts);
        """)
        if self.get("binding", [owner, account]) != [owner, account]:
            self.db.close()
            raise ValueError("different owner or account")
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
            if self.action("delivery:" + deal):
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

    def begin(self, key, kind, item="", cost=0, budget=None):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if budget is not None and self.spent() + cost > budget:
                return False
            return (
                self.db.execute(
                    "INSERT OR IGNORE INTO actions VALUES(?,?,?,'pending',?,?)",
                    (key, kind, item, cost, int(time.time())),
                ).rowcount
                == 1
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

    def pending(self):
        return self.db.execute(
            "SELECT * FROM actions WHERE state NOT IN ('done','checked') ORDER BY ts DESC LIMIT 20"
        ).fetchall()

    def blocked(self, kind, item):
        return bool(
            self.db.execute(
                "SELECT 1 FROM actions WHERE item=? AND kind=? AND state NOT IN ('done','checked') LIMIT 1",
                (item, kind),
            ).fetchone()
        )
