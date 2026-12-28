import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from vexel import __main__ as app


class Startup(unittest.TestCase):
    def test_incomplete_service_configuration_has_permanent_exit_code(self):
        with (
            tempfile.TemporaryDirectory() as root,
            patch.object(app, "STATE", Path(root)),
            patch.object(
                app,
                "wizard",
                side_effect=AssertionError("interactive prompt in systemd"),
            ),
            patch.dict(os.environ, VEXEL_SERVICE="1", VEXEL_BANNER_SHOWN="1"),
            patch.object(app, "configure"),
            patch.object(app.os, "umask"),
            patch.object(sys, "argv", ["vexel", "run"]),
            patch.object(sys, "stderr", io.StringIO()) as stderr,
            self.assertRaises(SystemExit) as result,
        ):
            app.main()
        self.assertEqual(78, result.exception.code)
        self.assertIn("setup", stderr.getvalue())

    def test_existing_database_migration_is_idempotent(self):
        import json
        import sqlite3
        from vexel.store import Store

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "panel.sqlite"
            old = sqlite3.connect(path)
            old.executescript("""
              CREATE TABLE settings(k TEXT PRIMARY KEY, v TEXT NOT NULL);
              CREATE TABLE stock(id INTEGER PRIMARY KEY, item TEXT NOT NULL, content TEXT, tag TEXT UNIQUE NOT NULL, deal TEXT UNIQUE);
              CREATE TABLE actions(k TEXT PRIMARY KEY, kind TEXT, item TEXT, state TEXT, cost INTEGER, ts INTEGER);
              INSERT INTO stock VALUES(1,'book','fixture-content','tag','order');
              INSERT INTO actions VALUES('delivery:order','delivery','book','pending',0,1);
            """)
            old.execute(
                "INSERT INTO settings VALUES('binding',?)", (json.dumps([1, "seller"]),)
            )
            old.commit()
            old.close()
            for _ in range(2):
                db = Store(path, 1, "seller")
                try:
                    self.assertEqual(1, db.pending_count())
                    self.assertEqual(0, db.count("book"))
                    self.assertEqual(
                        0,
                        db.db.execute("SELECT COUNT(*) FROM notifications").fetchone()[
                            0
                        ],
                    )
                    self.assertFalse(db.get("delivery"))
                    self.assertEqual(
                        "ok", db.db.execute("PRAGMA integrity_check").fetchone()[0]
                    )
                finally:
                    db.db.close()
