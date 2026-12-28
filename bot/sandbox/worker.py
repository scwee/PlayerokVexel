"""Entrypoint inside an isolated Linux process. Never import this into Vexel."""

import ctypes
import errno
import json
import os
import resource
import sys
import time
import math
import re
import hashlib
import random
import socket


def restrict():
    # Allow only in-process computation and stdio. No opens, sockets, process
    # creation, signals to other processes, ptrace, or namespace changes.
    lib = ctypes.CDLL("libseccomp.so.2")
    ptr, uint = ctypes.c_void_p, ctypes.c_uint
    lib.seccomp_init.argtypes = [uint]
    lib.seccomp_init.restype = ptr
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add.argtypes = [ptr, uint, ctypes.c_int, uint]
    lib.seccomp_load.argtypes = [ptr]
    ctx = lib.seccomp_init(0x00050000 | errno.EPERM)
    if not ctx:
        raise RuntimeError
    for name in (
        "read write close fstat lseek brk mmap munmap mremap mprotect madvise "
        "futex getpid gettid clock_gettime gettimeofday getrandom "
        "rt_sigaction rt_sigprocmask rt_sigreturn sigaltstack "
        "exit exit_group"
    ).split():
        nr = lib.seccomp_syscall_resolve_name(name.encode())
        if nr < 0 or lib.seccomp_rule_add(ctx, 0x7FFF0000, nr, 0):
            raise RuntimeError
    if lib.seccomp_load(ctx):
        raise RuntimeError


def main():
    for key, limit in [
        (resource.RLIMIT_CPU, 2),
        (resource.RLIMIT_AS, 96 << 20),
        (resource.RLIMIT_CORE, 0),
        (resource.RLIMIT_FSIZE, 0),
    ]:
        resource.setrlimit(key, (limit, limit))
    os.environ.clear()
    sys.stdin.reconfigure(encoding="utf-8")
    request = json.loads(sys.stdin.buffer.read(256 * 1024))
    # Preload supported modules before denying all filesystem access.
    namespace = {
        "__name__": "plugin",
        "math": math,
        "re": re,
        "time": time,
        "hashlib": hashlib,
        "random": random,
        "json": json,
        "socket": socket,
    }
    restrict()
    exec(
        compile(request["source"].removeprefix("\ufeff"), "<plugin>", "exec"), namespace
    )
    result = namespace["on_event"](request["event"], request["settings"])
    print("ok" if result is None else result, flush=True)


def supervise():
    # Keep accounting out of plugin code. Only the parent owns the response pipe.
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read_fd)
        os.dup2(write_fd, 1)
        os.close(write_fd)
        main()
        os._exit(0)
    os.close(write_fd)
    with os.fdopen(read_fd, "rb") as stream:
        result = stream.read(17)
    _, status, usage = os.wait4(pid, 0)
    if status or result not in (b"ok\n", b"notify\n", b"deliver\n", b"hold\n"):
        sys.exit(1)
    # Linux reports high-water RSS in KiB.
    print(result.decode().strip(), usage.ru_maxrss, flush=True)


if __name__ == "__main__":
    supervise()
