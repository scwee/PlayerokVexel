import asyncio
import json
import os

from .config import BINARY, STATE


class Failure(Exception):
    """Only public error tags from the bridge are propagated."""


class Bridge:
    def __init__(self):
        self.events = asyncio.Queue(256)
        self.lock = asyncio.Lock()
        self.pending = {}
        self.serial = 0
        self.proc = None
        self.reader = None

    async def open(self):
        env = {
            k: os.environ[k]
            for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "PATH", "HOME")
            if k in os.environ
        }
        env.update(
            VEXEL_COOKIES=str(STATE / "session.cookies"),
            VEXEL_DB=str(STATE / "stream.sqlite"),
        )
        self.proc = await asyncio.create_subprocess_exec(
            str(BINARY),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            limit=8 * 1024 * 1024,
            env=env,
        )
        hello = json.loads(await asyncio.wait_for(self.proc.stdout.readline(), 45))
        if not hello.get("account"):
            raise Failure(hello.get("fatal", "bridge"))
        self.account = hello["account"]
        self.reader = asyncio.create_task(self._read())
        return self

    async def _read(self):
        try:
            while line := await self.proc.stdout.readline():
                data = json.loads(line)
                if data.get("stopped"):
                    break
                if "id" not in data:
                    self.events.put_nowait(data)
                elif future := self.pending.get(data["id"]):
                    if not future.done():
                        future.set_result(data)
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(Failure("bridge"))
            await self.events.put(None)

    async def call(self, op, **args):
        async with self.lock:
            if self.reader.done():
                raise Failure("bridge")
            self.serial += 1
            key = self.serial
            future = self.pending[key] = asyncio.get_running_loop().create_future()
            try:
                line = json.dumps({"op": op, "id": key, **args}, ensure_ascii=False)
                self.proc.stdin.write((line + "\n").encode())
                await self.proc.stdin.drain()
                data = await asyncio.wait_for(future, 110)
                if "error" in data:
                    raise Failure(data["error"])
                return data["result"]
            except (asyncio.TimeoutError, ConnectionError) as exc:
                raise Failure("unknown") from exc
            finally:
                self.pending.pop(key, None)

    async def close(self):
        if self.proc and self.proc.returncode is None:
            self.proc.stdin.close()
            try:
                await asyncio.wait_for(self.proc.wait(), 6)
            except asyncio.TimeoutError:
                self.proc.kill()
                await self.proc.wait()
        if self.reader:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
