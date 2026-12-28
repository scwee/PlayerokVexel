"""Private installer output, separate from developer builds and the live bridge."""

import os
import shutil
from contextlib import contextmanager
from pathlib import Path

CACHE = Path(__file__).resolve().parents[2] / "target" / "vexel-install"
MARKER = ".vexel-build-v1"


@contextmanager
def locked(cache):
    if cache.resolve() != cache or (cache / ".lock").is_symlink():
        raise OSError("Invalid build cache")
    with (cache / ".lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


@contextmanager
def building(cache=CACHE):
    if cache.resolve() != cache:
        raise OSError("Invalid build cache")
    cache.mkdir(parents=True, exist_ok=True)
    with locked(cache):
        output = cache / "cargo"
        if output.resolve() != output:
            raise OSError("Invalid build output")
        owned = cache / ".owned"
        if not owned.exists():
            if output.exists():
                raise OSError("Unmanaged build directory")
            owned.touch(exist_ok=False)
        marker = cache / MARKER
        marker.unlink(missing_ok=True)
        yield output
        marker.touch(exist_ok=False)


def inspect_cache(root, binary, *, remove=False, cache=CACHE):
    marker = cache / MARKER
    output = cache / "cargo"
    if not marker.is_file() or marker.is_symlink() or not output.is_dir():
        return 0
    with locked(cache):
        if (
            not marker.is_file()
            or output.resolve() != output
            or any(path.resolve().is_relative_to(output) for path in (root, binary))
        ):
            return 0
        total = 0

        def fail(error):
            raise error

        for base, dirs, files in os.walk(output, onerror=fail):
            for name in dirs + files:
                child = Path(base) / name
                if child.is_symlink() or getattr(child, "is_junction", lambda: False)():
                    raise OSError("Unexpected link")
            for name in files:
                if name.endswith((".sqlite", ".cookies", ".sqlite-wal", ".sqlite-shm")):
                    raise OSError("Unexpected data")
                total += (Path(base) / name).stat().st_size
        if remove:
            shutil.rmtree(output)
            marker.unlink()
        return total
