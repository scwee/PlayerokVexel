import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from panel_fixture import panel_for, message
from test_payment import PAID
from vexel import plugins, sandbox

EXAMPLE = (Path(__file__).resolve().parents[1] / "plugins/example.py").read_bytes()


class PluginTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = patch.object(plugins, "STATE", Path(tmp.name))
        root.start()
        self.addCleanup(root.stop)
        self.panel = panel_for(self)
        self.db = self.panel.db
        self.engine = self.panel.engine
        self.db.set("plugins_on", True)

    async def install(self, name="demo"):
        data = EXAMPLE.replace(b"Order Helper", name.encode())
        filename = name + ".py"
        plugins.save_new(plugins.folder("plugin-inbox") / filename, data)
        pending = await self.panel.route("pending_plugin", filename)
        await self.panel.route(*pending[2][0][0][1])
        return list(plugins.installed(self.db))[-1]

    async def enable(self, ident, *rights):
        for right in rights:
            view = await self.panel.route("plugin_right", ident, right, True)
            await self.panel.route(*view[2][0][0][1])
        await self.panel.route("plugin_toggle", ident, True)

    async def test_old_code_ignored_and_permissions_start_empty(self):
        plugins.save_new(plugins.folder("plugins") / "old.py", b"raise AssertionError")
        self.db.set("plugins", {"old": True})
        ident = await self.install()
        self.assertFalse(plugins.get(self.db, ident)["enabled"])
        self.assertFalse(plugins.get(self.db, ident)["grants"])
        self.assertNotIn("old.py", repr(await self.panel.route("plugins")))
        with patch.object(sandbox, "run") as worker:
            await self.engine.plugins.dispatch("DealPaid", PAID, None)
            worker.assert_not_awaited()
        for source in [
            b"def on_event(): pass",
            b'# vexel: {"name":"demo","permissions":["shell"]}',
        ]:
            with self.assertRaises(plugins.PluginError):
                plugins.validate_source(source)

    async def test_panel_key_is_private_and_consumed_only_by_one_plugin(self):
        ident = await self.install()
        other = await self.install("another")
        await self.enable(ident, "messages")
        await self.enable(other, "messages", "user")
        detail = await self.panel.route("plugin", ident)
        self.assertIn("Выключить", repr(detail))
        await self.panel.open(("ask", "plugin_field", ident, "api_key"))
        msg = message("private-key")
        await self.panel.message(msg)
        msg.delete.assert_awaited_once()
        self.assertNotIn("private-key", repr(self.panel.ui.show.await_args_list))
        body = {
            "message": {
                "text": "Hello",
                "id": "secret",
                "user": {"id": "buyer", "username": "Bob", "token": "hidden"},
            }
        }
        with patch.object(sandbox, "run", return_value=("ok", 10485760)) as run:
            await self.engine.plugins.dispatch("Message", body, None)
            first, second = run.await_args_list
            self.assertEqual(first.args[1], dict(text="Hello", kind="Message"))
            self.assertEqual(first.args[2], {"api_key": "private-key"})
            self.assertEqual(second.args[1]["user"], dict(id="buyer", username="Bob"))
            self.assertEqual(second.args[2], {})
            body["message"]["user"]["id"] = "seller"
            await self.engine.plugins.dispatch("Message", body, None)
            self.assertEqual(run.await_count, 2)
        await self.panel.route("plugin_right", ident, "messages", False)
        self.assertEqual(plugins.get(self.db, ident)["grants"], [])
        delete = await self.panel.route("plugin_remove", ident)
        await self.panel.route(*delete[2][0][0][1])
        self.assertNotIn(ident, plugins.installed(self.db))
        self.assertIsNone(self.db.get("plugin_source:" + ident))
        self.assertNotIn("private-key", repr(plugins.installed(self.db)))

    async def prepare(self):
        ident = await self.install()
        await self.enable(ident, "delivery", "stock")
        self.db.set("delivery", True)
        self.db.set("products", {"book": "{product}"})
        self.db.put("book", ["stock-secret"])
        self.engine.api.call.return_value = PAID
        return ident

    async def test_delivery_is_scoped_and_only_once(self):
        await self.prepare()
        with patch.object(sandbox, "run", return_value=("deliver", 10485760)) as run:
            await self.engine.event({"DealPaid": PAID})
            self.assertEqual(
                run.await_args.args[1],
                dict(kind="DealPaid", item_id="book", stock=1, decision=True),
            )
            self.assertNotIn("stock-secret", repr(run.await_args))
            await self.engine.event({"DealPaid": PAID})
            self.assertEqual(
                [x.args[0] for x in self.engine.api.call.await_args_list],
                ["deal", "deliver", "sent"],
            )

    async def test_revocation_during_decision(self):
        ident = await self.prepare()

        async def revoke(*args):
            await self.panel.apply("plugin_grant", ident, "delivery", False)
            return "deliver", 10485760

        with patch.object(sandbox, "run", side_effect=revoke):
            await self.engine.event({"DealPaid": PAID})
        self.engine.api.call.assert_not_awaited()
        self.assertFalse(self.db.get("delivery"))

    async def test_worker_failure_never_falls_back_to_auto(self):
        ident = await self.prepare()
        with patch.object(sandbox, "run", side_effect=TimeoutError) as run:
            await self.engine.event({"DealPaid": PAID})
            await self.engine.event({"DealPaid": PAID})
            run.assert_awaited_once()
        self.assertFalse(plugins.get(self.db, ident)["enabled"])
        self.engine.api.call.assert_not_awaited()
        self.assertEqual(self.db.count("book"), 1)

    async def test_hold_defers_for_audit_and_no_second_decider(self):
        await self.prepare()
        other = await self.install("another")
        with self.assertRaises(plugins.PluginError):
            await self.enable(other, "delivery")
        with patch.object(sandbox, "run", return_value=("hold", 10485760)):
            await self.engine.handle_frame(
                {"event": {"DealPaid": PAID}, "key": "paid:order"}
            )
        self.engine.api.call.assert_awaited_once_with("defer", key="paid:order")
        self.assertEqual(self.db.count("book"), 1)

    async def test_modified_upload_or_missing_approval(self):
        path = plugins.folder("plugin-inbox") / "demo.py"
        plugins.save_new(path, EXAMPLE)
        pending = await self.panel.route("pending_plugin", "demo.py")
        path.write_bytes(EXAMPLE + b"\n")
        with self.assertRaises(plugins.PluginError):
            await self.panel.route(*pending[2][0][0][1])
        self.assertFalse(plugins.installed(self.db))

    async def test_key_not_saved_if_deletion_fails(self):
        ident = await self.install()
        await self.panel.open(("ask", "plugin_field", ident, "api_key"))
        msg = message("private-key")
        msg.delete.return_value = False
        await self.panel.message(msg)
        self.assertFalse(plugins.get(self.db, ident)["values"])

    async def test_unknown_backend_denied(self):
        with patch.dict(os.environ, {"VEXEL_SANDBOX": "unknown"}):
            with self.assertRaises(RuntimeError):
                await sandbox.run("pass", {}, {})


@unittest.skipUnless(os.getenv("VEXEL_TEST_ISOLATION"), "Linux integration only")
class SandboxTests(unittest.IsolatedAsyncioTestCase):
    async def test_worker(self):
        result, peak = await sandbox.run(EXAMPLE.decode(), {"decision": True}, {})
        self.assertEqual(result, "deliver")
        self.assertGreater(peak, 0)
        self.assertEqual(
            (await sandbox.run(EXAMPLE.decode(), {"decision": True}, {"pause": True}))[
                0
            ],
            "hold",
        )
        source = """
def on_event(event, settings):
    import os
    assert not os.environ
    for attempt in (lambda: open('/etc/passwd'),lambda: os.listdir('/'), lambda: os.fork(),lambda: socket.socket()):
        try:
            attempt()
        except PermissionError:
            continue
        raise AssertionError
    return 'ok'
"""
        self.assertEqual((await sandbox.run(source, {}, {}))[0], "ok")
        for code in ("return 'x'*5000", "while True: pass", "return 'grant'"):
            with self.assertRaises((ValueError, RuntimeError, TimeoutError)):
                await sandbox.run("def on_event(event,settings): " + code, {}, {})
