import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from panel_fixture import panel_for
from vexel.build_cache import building, inspect_cache, MARKER
from vexel.cleanup import DAY
from vexel.store import Store


class CleanupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.panel = panel_for(self)
        self.panel.root = self.root
        self.db = self.panel.db
        self.job = self.panel.cleanup
        mock = patch("vexel.cleanup.inspect_cache", return_value=0)
        self.inspect = mock.start()
        self.addCleanup(mock.stop)

    async def test_confirmation_retention_and_dedup(self):
        db = self.db
        db.put("book", ["reserve", "free"])
        db.reserve("book", "order")
        for kind in [
            "read",
            "reply",
            "refund",
            "sent",
            "raise",
            "delivery",
            "restore",
            "publish",
        ]:
            key = kind + ":previous"
            self.assertTrue(
                db.begin(key, kind, "other" if kind == "sent" else "previous")
            )
            db.finish(key)
        db.begin("reading", "read")
        db.db.execute("UPDATE actions SET ts=1")
        db.db.execute("INSERT INTO notifications(recipient,topic) VALUES(1,'stock')")
        db.db.commit()
        db.set("cooldown:sample", 2)
        db.set("cooldown:new", int(time.time()) + 600)
        db.set("commands", {"ping": "pong"})
        self.panel.ui.actions = {
            "old": (1, ("home",)),
            "live": (time.monotonic() + 500, ("home",)),
        }
        preview = await self.panel.route("cleanup_preview")
        self.assertTrue(db.action("reply:previous"))
        self.assertEqual(preview[2][0][0][1], ("apply", "cleanup_run", "standard"))
        await self.panel.route(*preview[2][0][0][1])
        self.assertIsNone(db.action("reply:previous"))
        self.assertFalse(db.begin("reply:previous", "reply"))
        self.assertEqual(db.get("commands"), {"ping": "pong"})
        self.assertTrue(db.get("cooldown:new"))
        self.assertIsNone(db.get("cooldown:sample"))
        self.assertEqual(set(self.panel.ui.actions), {"live"})
        for kind in ["refund", "sent", "raise", "delivery", "restore", "publish"]:
            self.assertTrue(db.action(kind + ":previous"))
        self.assertEqual(db.pending_count(), 2)
        self.assertEqual(db.count("book"), 1)
        self.assertEqual(
            db.db.execute("SELECT content FROM stock WHERE deal='order'").fetchone()[0],
            "reserve",
        )
        self.assertEqual(
            db.db.execute("SELECT count(*) FROM notifications").fetchone()[0], 1
        )

    async def test_schedule_and_history(self):
        self.db.set("profile_utc_offset", 300)
        now = 20000 * DAY + 22 * 3600
        await self.job.tick(now - 1)
        self.assertIsNone(self.db.get("cleanup_history"))
        await self.job.tick(now)
        await self.job.tick(now + 60)
        self.assertEqual(len(self.db.get("cleanup_history")), 1)
        await self.panel.route("cleanup_enable", False)
        await self.job.tick(now + DAY)
        self.assertEqual(len(self.db.get("cleanup_history")), 1)
        self.assertIn("03:00", repr(await self.panel.route("cleanup_history")))

    async def test_safe_and_economy(self):
        self.db.begin("read:old", "read")
        self.db.finish("read:old")
        with self.db.db:
            self.db.db.execute("UPDATE actions SET ts=1")
        await self.panel.apply("cleanup_set", "safe")
        for name in [
            ".vexel-write-old.tmp",
            "session.cookies",
            "stock.txt",
            "notes.tmp",
        ]:
            f = self.root / name
            f.write_bytes(b"sample")
            os.utime(f, (1, 1))
        (self.root / ".vexel-write-new.tmp").touch()
        await self.panel.apply("cleanup_run", "safe")
        self.assertTrue(self.db.action("read:old"))
        self.assertFalse((self.root / ".vexel-write-old.tmp").exists())
        self.assertEqual(len(list(self.root.iterdir())), 4)
        self.inspect.assert_not_called()
        await self.panel.apply("cleanup_set", "economy")
        await self.panel.apply("cleanup_run", "standard")
        self.inspect.assert_not_called()
        await self.panel.apply("cleanup_run", "economy")
        self.assertFalse(self.db.action("read:old"))
        self.assertTrue(self.inspect.call_args.kwargs["remove"])

    async def test_disk_maintenance(self):
        path = self.root / "panel.sqlite"
        other = Store(path, 1, "seller")
        self.addCleanup(other.db.close)
        other.set("cooldown:test", 1)
        self.job.path = path
        result = await self.job.run(int(time.time()), True)
        self.assertNotIn("error", result)
        self.assertIsNone(other.get("cooldown:test"))
        self.assertEqual(other.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        with patch("vexel.cleanup.disk_db", side_effect=sqlite3.OperationalError):
            result = await self.job.run(int(time.time()), True)
            self.assertTrue(result["error"])

    def test_build_cache_guard(self):
        cache = self.root / "install"
        bridge = self.root / "vexel-bridge"
        bridge.write_bytes(b"live")
        with building(cache) as output:
            output.mkdir()
            (output / "x").write_bytes(b"abc")
            self.assertEqual(
                inspect_cache(self.root, bridge, cache=cache, remove=True), 0
            )
        self.assertEqual(inspect_cache(output, bridge, cache=cache, remove=True), 0)
        self.assertEqual(
            inspect_cache(self.root, output / "x", cache=cache, remove=True), 0
        )
        self.assertEqual(inspect_cache(self.root, bridge, cache=cache), 3)
        self.assertTrue((cache / MARKER).exists())
        self.assertEqual(inspect_cache(self.root, bridge, cache=cache, remove=True), 3)
        self.assertFalse(output.exists())
        self.assertEqual(bridge.read_bytes(), b"live")
