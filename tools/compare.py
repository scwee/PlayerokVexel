"""Run after cargo build --release --example measure. Linux or macOS."""
import os
from pathlib import Path
import sys

root = Path(__file__).resolve().parents[1]
os.chdir(root)
for name, command in [
    ("Python", [sys.executable, "tools/measure.py"]),
    ("Rust", ["target/release/examples/measure"]),
]:
    print(name, flush=True)
    pid = os.posix_spawn(command[0], command, os.environ)
    _, status, usage = os.wait4(pid, 0)
    if status:
        raise SystemExit(os.waitstatus_to_exitcode(status))
    scale = 1024**2 if sys.platform == "darwin" else 1024
    print(f"peak_rss_mib={usage.ru_maxrss / scale:.2f}", flush=True)
