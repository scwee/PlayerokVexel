import getpass
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from vexel import config


class WizardTests(unittest.TestCase):
    def test_retry_invalid_fields(self):
        token = "123456:" + "x" * 35
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(config, "STATE", Path(folder)),
            patch("sys.stdin.isatty", return_value=True),
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
            patch(
                "builtins.input",
                side_effect=[
                    "",
                    "-1",
                    "12 34",
                    "\u200e1234567890\u200b",
                    "",
                    "2",
                    "missing",
                    "",
                ],
            ),
            patch(
                "getpass.getpass",
                side_effect=[
                    "",
                    "bad-token",
                    token,
                    "token=first",
                    "token=second; refresh=third",
                ],
            ) as hidden,
        ):
            config.wizard()
            cfg = config.load()
            self.assertEqual(cfg, {"owner": 1234567890, "token": token})
            self.assertEqual(hidden.call_count, 5)
            self.assertIn("second", (config.STATE / "session.cookies").read_text())
            for secret in [token, "bad-token", "first", "second", "third"]:
                self.assertNotIn(secret, stdout.getvalue())

    def test_no_terminal(self):
        with patch("sys.stdin.isatty", return_value=False):
            with self.assertRaises(config.SetupError):
                config.wizard()

    def test_no_echo_fallback(self):
        with patch("getpass.getpass", side_effect=getpass.GetPassWarning):
            with self.assertRaises(config.SetupError):
                config.hidden("Token: ")
