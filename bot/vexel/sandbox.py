"""Only bytes cross the plugin boundary. No fallback to a local interpreter."""

import asyncio
import json
import os
from pathlib import Path
import secrets
import shutil
import sys

IMAGE = "vexel-python-sandbox:1"
SOCKET = "/ipc/run/runner.sock"


def backend():
    return os.environ.get("VEXEL_SANDBOX") or (
        "bubblewrap" if sys.platform == "linux" and shutil.which("bwrap") else "docker"
    )


def command(mode, name):
    if mode == "docker":
        return [
            "docker",
            "run",
            "--pull=never",
            "--rm",
            "-i",
            "--name",
            name,
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--user=65534:65534",
            "--memory=128m",
            "--memory-swap=128m",
            "--pids-limit=8",
            "--cpus=1",
            "--log-driver=none",
            IMAGE,
            "python",
            "-ISB",
            "/worker.py",
        ]
    if mode == "bubblewrap" and sys.platform == "linux" and os.getuid() != 0:
        args = [
            "bwrap",
            "--unshare-all",
            "--die-with-parent",
            "--new-session",
            "--clearenv",
            "--cap-drop",
            "ALL",
            "--ro-bind",
            "/usr",
            "/usr",
        ]
        for directory in ("/lib", "/lib64"):
            if Path(directory).exists():
                args.extend(["--ro-bind", directory, directory])
        worker = Path(__file__).resolve().parents[1] / "sandbox" / "worker.py"
        return args + [
            "--ro-bind",
            str(worker),
            "/worker.py",
            "--",
            "/usr/bin/python3",
            "-ISB",
            "/worker.py",
        ]
    raise RuntimeError("sandbox unavailable")


async def execute(data):
    mode = backend()
    if mode == "compose":
        reader, writer = await asyncio.open_unix_connection(SOCKET, limit=64)
        try:
            writer.write(data)
            await writer.drain()
            return await reader.readexactly(32)
        except asyncio.IncompleteReadError as exc:
            return exc.partial
        finally:
            writer.close()
    name = "vexel-" + secrets.token_hex(16)
    process = await asyncio.create_subprocess_exec(
        *command(mode, name),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=64,
    )
    try:
        process.stdin.write(data)
        await process.stdin.drain()
        process.stdin.close()
        try:
            output = await process.stdout.readexactly(33)
        except asyncio.IncompleteReadError as exc:
            output = exc.partial
        if len(output) > 32 or await process.wait():
            raise RuntimeError("plugin failed")
        return output
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            if mode == "docker":
                cleanup = await asyncio.create_subprocess_exec(
                    "docker",
                    "rm",
                    "-f",
                    name,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                try:
                    await asyncio.wait_for(cleanup.wait(), 2)
                except asyncio.TimeoutError:
                    cleanup.kill()
            # Drain only after killing the producer.
            await process.communicate()


async def run(source, event, settings):
    data = (
        json.dumps(
            dict(source=source, event=event, settings=settings), ensure_ascii=False
        ).encode()
        + b"\n"
    )
    if len(data) > 256 * 1024:
        raise ValueError
    output = await asyncio.wait_for(execute(data), 6)
    result, space, peak = output.rstrip(b"\n").partition(b" ")
    if result not in (b"ok", b"deliver", b"hold", b"notify"):
        raise ValueError
    # A previously built sandbox image emits only the result.
    if not space:
        return result.decode(), None
    if not peak.isdigit():
        raise ValueError
    return result.decode(), int(peak) * 1024
