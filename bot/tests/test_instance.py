import errno
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from vexel import __main__ as app


class Instance(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        state = patch.object(app, "STATE", Path(directory.name))
        state.start()
        self.addCleanup(state.stop)

    def test_native_second_instance(self):
        with app.lock():
            with self.assertRaises(BlockingIOError):
                app.lock()
        with app.lock():
            pass

    def test_windows_message(self):
        crt = SimpleNamespace(
            locking=Mock(side_effect=OSError(errno.EACCES, "busy")), LK_NBLCK=2
        )
        with (
            patch.dict(sys.modules, msvcrt=crt),
            patch.object(
                app,
                "os",
                SimpleNamespace(
                    name="nt", umask=Mock(), getenv=Mock(return_value=None)
                ),
            ),
            patch.object(sys, "argv", ["vexel", "check"]),
            patch.object(app, "configure"),
            self.assertRaisesRegex(SystemExit, "уже запущен"),
        ):
            app.main()

    def test_other_io_failure_is_not_contention(self):
        crt = SimpleNamespace(
            locking=Mock(side_effect=OSError(errno.EIO, "I/O")), LK_NBLCK=2
        )
        with (
            patch.dict(sys.modules, msvcrt=crt),
            patch.object(app, "os", SimpleNamespace(name="nt")),
            self.assertRaises(OSError) as exc,
        ):
            app.lock()
        self.assertEqual(errno.EIO, exc.exception.errno)
