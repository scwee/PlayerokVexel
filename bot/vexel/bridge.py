import asyncio
import json
import logging

from .config import BINARY, STATE, private_write
from .credentials import LoginError, bridge_env, merge_update, saved_session
from .diagnostics import log


class Failure(Exception):
    """Only public error tags from the bridge are propagated."""


class Bridge:
    def __init__(self, *, owner=None, root=STATE, directory=STATE, expected=None):
        self.owner = owner
        self.expected = expected
        self.directory = directory
        self.session = root / "session.cookies"
        self.snapshot = None
        self.events = asyncio.Queue(256)
        self.lock = asyncio.Lock()
        self.pending = {}
        self.serial = 0
        self.proc = None
        self.reader = None
        self.closing = False
        self.stopped = False
        self.claims = None

    async def open(self):
        env = bridge_env()
        self.snapshot = self.session.read_text(encoding="utf-8-sig")
        env.update(
            VEXEL_COOKIES=str(self.session),
            VEXEL_DB=str(self.directory / "stream.sqlite"),
        )
        self.proc = await asyncio.create_subprocess_exec(
            str(BINARY),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=8 * 1024 * 1024,
            env=env,
        )
        hello = json.loads(await asyncio.wait_for(self.proc.stdout.readline(), 45))
        if not hello.get("account"):
            raise Failure(hello.get("fatal", "bridge"))
        self.account = hello["account"]
        if self.expected and self.expected != self.account:
            raise Failure("binding")
        if hello.get("sessionUpdate"):
            try:
                self._renew(hello)
            except (LoginError, OSError, ValueError):
                self.events.put_nowait({"warning": "renewal"})
        self.reader = asyncio.create_task(self._read())
        return self

    def _renew(self, data):
        # A late response from the previous worker must never undo a manual login.
        if not self.owner or data.get("account") != self.account:
            return
        if self.session.read_text(encoding="utf-8-sig") != self.snapshot:
            return
        new = merge_update(self.snapshot, data["sessionUpdate"])
        replacement = saved_session(self.owner, self.account, new)
        if replacement != self.snapshot:
            private_write(self.session, replacement)
            self.snapshot = replacement
            log("session_saved")

    async def _read(self):
        try:
            while line := await self.proc.stdout.readline():
                data = json.loads(line)
                if "sessionUpdate" in data:
                    try:
                        self._renew(data)
                        continue
                    except (LoginError, OSError, ValueError):
                        data = {"warning": "renewal"}
                if data.get("stopped") and self.closing:
                    continue
                if data.get("stopped"):
                    break
                if "id" not in data:
                    if (
                        "warning" in data
                        and self.events.qsize() >= self.events.maxsize - 4
                    ):
                        # Keep space for the next durable delivery and its shutdown signal.
                        continue
                    self.events.put_nowait(data)
                elif (future := self.pending.get(data["id"])) and not future.done():
                    future.set_result(data)
        finally:
            self.stopped = True
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(Failure("bridge"))
            if not self.closing:
                await self.events.put(None)

    async def call(self, op, **args):
        async with self.lock:
            if (
                self.stopped
                or self.closing
                or self.reader is None
                or self.reader.done()
            ):
                raise Failure("bridge")
            # The worker claims a delivery before exposing it to us. Only events
            # left over at startup or explicitly deferred can be reconciled by hand.
            if op == "listen" and self.claims is None:
                self.claims = dict.fromkeys(await self._exchange("claimed"))
            if op == "claimed" and self.claims is not None:
                return list(self.claims)
            if op == "resolve" and (not self.claims or args["key"] not in self.claims):
                raise Failure("invalid")
            result = await self._exchange(op, **args)
            if op == "defer" and self.claims is not None:
                self.claims[args["key"]] = None
            if op == "resolve":
                self.claims.pop(args["key"], None)
            return result

    async def _exchange(self, op, **args):
        self.serial += 1
        key = self.serial
        future = self.pending[key] = asyncio.get_running_loop().create_future()
        try:
            line = json.dumps({"op": op, "id": key, **args}, ensure_ascii=False)
            self.proc.stdin.write((line + "\n").encode())
            await self.proc.stdin.drain()
            data = await asyncio.wait_for(future, 110)
            if "error" in data:
                log("rpc_failure", level=logging.WARNING, reason=data["error"])
                raise Failure(data["error"])
            return data["result"]
        except (asyncio.TimeoutError, ConnectionError) as exc:
            log("rpc_failure", level=logging.ERROR, reason="unknown")
            raise Failure("unknown") from exc
        finally:
            self.pending.pop(key, None)

    async def close(self):
        self.closing = True
        if self.proc and self.proc.returncode is None:
            self.proc.stdin.close()
            try:
                await asyncio.wait_for(self.proc.wait(), 6)
            except asyncio.TimeoutError:
                self.proc.kill()
                await self.proc.wait()
        if self.reader:
            # EOF may follow a final cookie update. Drain the pipe before cancellation.
            if not self.reader.done() and not self.stopped:
                await asyncio.wait([self.reader], timeout=0.25)
            if not self.reader.done():
                self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)


class Connection:
    """Replace a stopped worker without replaying calls or changing seller."""

    def __init__(self, factory):
        self.factory = factory
        self.account = None
        self.worker = None
        self.offline = True

    async def open(self):
        if self.worker is not None:
            raise Failure("bridge")
        worker = self.factory()
        try:
            await worker.open()
            if self.account is not None and worker.account != self.account:
                raise Failure("binding")
        except BaseException:
            await worker.close()
            raise
        self.account = worker.account
        self.worker = worker
        self.offline = False

    @property
    def events(self):
        return self.worker.events

    @property
    def claims(self):
        return self.worker.claims if self.worker else None

    async def call(self, op, **args):
        if self.offline:
            raise Failure("offline")
        # A request already handed to a worker never crosses into a new session.
        return await self.worker.call(op, **args)

    async def close(self):
        self.offline = True
        if self.worker is not None:
            await self.worker.close()
            self.worker = None
