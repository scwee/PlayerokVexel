"""Compose only. A fresh restricted child per invocation, no Vexel volume."""

import os
import socket
import subprocess
import sys
from pathlib import Path

path = Path("/ipc/run/runner.sock")
path.unlink(missing_ok=True)
with socket.socket(socket.AF_UNIX) as server:
    server.bind(str(path))
    os.chmod(path, 0o666)
    server.listen(4)
    while True:
        conn, _ = server.accept()
        with conn:
            conn.settimeout(4)
            try:
                payload = conn.makefile("rb").readline(256 * 1024 + 1)
                if len(payload) > 256 * 1024 or not payload.endswith(b"\n"):
                    continue
                # A socket exposes only the first 32 bytes to the caller.
                # A child flooding stdout blocks and times out.
                with subprocess.Popen(
                    [sys.executable, "-ISB", "/worker.py"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    env={},
                ) as child:
                    try:
                        child.stdin.write(payload)
                        child.stdin.close()
                        if child.wait(timeout=3) == 0:
                            conn.sendall(child.stdout.read(32))
                    finally:
                        if child.poll() is None:
                            child.kill()
            except (OSError, subprocess.TimeoutExpired):
                continue
