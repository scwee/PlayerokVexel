import os
import unittest
from unittest.mock import patch, AsyncMock
from types import SimpleNamespace
from panel_fixture import panel_for
from vexel import resources, sandbox


class Health(unittest.IsolatedAsyncioTestCase):
    async def test_real_panel_and_offline_bridge(self):
        panel = panel_for(self)
        panel.root = "."
        _, card, rows = await panel.route("health")
        fields = dict(card.fields)
        self.assertIn("МиБ", fields["Python"])
        self.assertEqual(fields["Rust SDK"], "остановлен")
        self.assertIn("из", fields["Свободно на диске"])
        self.assertIn("plugin_metrics", repr(rows))
        panel.api.worker = SimpleNamespace(
            proc=SimpleNamespace(pid=os.getpid(), returncode=None)
        )
        with patch(
            "vexel.resources.sample", return_value=(("Rust SDK", "5 МиБ"),)
        ) as read:
            await panel.route("health")
            read.assert_called_once_with(".", os.getpid())

    def test_cpu_and_memory(self):
        mb = 1024**2
        readings = [(42, 1, mb), (43, 2, mb), (42, 1.1, 2 * mb), (43, 2.4, mb)]
        with (
            patch.object(resources, "snapshot", side_effect=readings),
            patch.object(resources, "time") as clock,
        ):
            clock.monotonic.side_effect = [0, 1]
            data = dict(resources.sample(".", 42))
        self.assertEqual(data["CPU · 100% = 1 ядро"], "50.0%")
        self.assertEqual(data["RAM · Python + Rust"], "3.0 МиБ")

    def test_restarted_bridge_and_missing_disk(self):
        with (
            patch.object(
                resources,
                "snapshot",
                side_effect=[(1, 1, 1), (2, 2, 2), (1, 3, 3), (3, 4, 4)],
            ),
            patch.object(resources.time, "sleep"),
            patch.object(resources.shutil, "disk_usage", side_effect=OSError),
        ):
            data = dict(resources.sample(".", 7))
        for key in ["Rust SDK", "Свободно на диске", "CPU · 100% = 1 ядро"]:
            self.assertEqual(data[key], "нет данных")

    async def test_plugin_metrics(self):
        panel = panel_for(self)
        panel.db.set("sandbox_plugins", {"abc": {"name": "Sample"}})
        panel.engine.plugins.metrics["abc"] = (5 * 1024**2, 11)
        _, card, _ = await panel.route("plugin_metrics")
        self.assertEqual(card.fields, (("Sample", "5.0 МиБ · 11 мс"),))
        with patch.object(
            sandbox,
            "execute",
            new=AsyncMock(side_effect=[b"hold 5120\n", b"hold\n", b"deliver bogus\n"]),
        ):
            self.assertEqual(await sandbox.run("", {}, {}), ("hold", 5 * 1024**2))
            self.assertEqual(await sandbox.run("", {}, {}), ("hold", None))
            with self.assertRaises(ValueError):
                await sandbox.run("", {}, {})
