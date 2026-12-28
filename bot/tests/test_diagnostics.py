import io
import json
import logging
import os
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from vexel import diagnostics


class DiagnosticLog(unittest.TestCase):
    def setUp(self):
        root = logging.getLogger()
        previous = root.handlers[:]
        root.handlers.clear()
        self.addCleanup(setattr, root, "handlers", previous)
        self.addCleanup(root.setLevel, root.level)
        self.addCleanup(logging.disable, root.manager.disable)
        self.addCleanup(setattr, logging, "raiseExceptions", logging.raiseExceptions)

    def test_logs_only_approved_structured_fields(self):
        output = io.StringIO()
        with patch.dict(os.environ, VEXEL_LOG_LEVEL="WARNING"), redirect_stderr(output):
            diagnostics.configure()
            diagnostics.log("ready")
            diagnostics.log("delivery_failed", level=logging.ERROR, reason="network")
            try:
                raise RuntimeError("private-stock")
            except RuntimeError:
                logging.getLogger("aiogram").exception(
                    "message=%s token=%s", "private-text", "private-token"
                )
            diagnostics.log(
                "other private-stock",
                level=logging.WARNING,
                reason="refresh=private-cookie",
            )
        lines = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0]["event"], "delivery_failed")
        self.assertEqual(lines[0]["reason"], "network")
        self.assertEqual(lines[0]["level"], "ERROR")
        self.assertNotIn("private", output.getvalue())
        self.assertNotIn("Traceback", output.getvalue())
        self.assertNotIn("refresh=", output.getvalue())
