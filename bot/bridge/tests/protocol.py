"""Drive the actual JSON lines bridge against a local, synthetic Playerok endpoint."""

import asyncio
import json
import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from vexel import bridge  # noqa: E402


def page(*rows):
    return {
        "edges": [{"node": row} for row in rows],
        "pageInfo": {"hasNextPage": False},
    }


class Fixture:
    polls = 0

    def __init__(self):
        self.writes = []

    def reply(self, op, v):
        key = v.get("id")
        if op == "viewer":
            return {"viewer": {"id": "seller"}}
        if op == "item":
            return {
                "item": {
                    "id": "different" if key == "mismatch" else key,
                    "price": "250",
                    "user": {"id": "other" if key == "foreign" else "seller"},
                }
            }
        if op == "deal":
            return {
                "deal": {
                    "id": key,
                    "direction": "IN" if key == "purchase" else "OUT",
                    "status": "SENT" if key == "sent" else "PAID",
                    "hasProblem": key == "dispute",
                    "chat": {"id": "chat"},
                    "user": {"id": "buyer"},
                    "item": {
                        "id": "book",
                        "user": {"id": "other" if key == "foreign" else "seller"},
                    },
                }
            }
        if op == "updateDeal":
            self.writes.append(v["input"])
            return {"updateDeal": v["input"]}
        if op == "deals":
            self.polls += 1
            return {
                "deals": page()
                if self.polls == 1
                else page({"id": "sale", "status": "PAID"})
            }
        if op == "userChats":
            return {"chats": page()}
        if op == "chatMessages":
            size = v["pagination"]["first"]
            return {
                "chatMessages": page(
                    *({"id": str(i), "text": "message"} for i in range(size))
                )
            }
        raise AssertionError(op)

    async def request(self, reader, writer):
        try:
            headers = (await reader.readuntil(b"\r\n\r\n")).decode().splitlines()
            verb, path, _ = headers[0].split()
            if verb == "GET":
                query = parse_qs(urlsplit(path).query)
                result = self.reply(
                    query["operationName"][0], json.loads(query["variables"][0])
                )
            else:
                size = next(
                    int(h.split(":")[1])
                    for h in headers
                    if h.lower().startswith("content-length:")
                )
                payload = json.loads(await reader.readexactly(size))
                result = self.reply(payload["operationName"], payload["variables"])
            data = json.dumps({"data": result}).encode()
            writer.write(
                f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode()
                + data
            )
            await writer.drain()
        finally:
            writer.close()


async def rejected(client, reason, op, **params):
    try:
        await client.call(op, **params)
    except bridge.Failure as exc:
        assert str(exc) == reason, (op, str(exc))
        return
    raise AssertionError(f"{op} unexpectedly succeeded")


async def exercise(client, fixture):
    assert client.account == "seller"
    assert (await client.call("item", key="book"))["id"] == "book"
    assert len((await client.call("messages", key="chat"))["items"]) == 12
    await rejected(client, "denied", "item", key="foreign")
    await rejected(
        client, "denied", "price", key="book", previous="300.00", price="150.00"
    )
    for changed in ("item", "buyer", "chat"):
        expected = {"item": "book", "buyer": "buyer", "chat": "chat"}
        expected[changed] = "changed"
        await rejected(client, "denied", "deliver", key="sale", text="test", **expected)
    for key in ("foreign", "purchase", "dispute", "sent"):
        await rejected(client, "denied", "sent", key=key)
    assert await client.call("sent", key="sale")
    assert fixture.writes == [{"id": "sale", "status": "SENT"}]
    assert await client.call("listen")
    await rejected(client, "invalid", "listen")
    assert (await client.events.get())["event"]["Synchronized"] is not None
    assert (await client.events.get())["event"] == "Ready"
    created = await client.events.get()
    assert "DealCreated" in created["event"]
    await rejected(client, "invalid", "ack", key="wrong-key")
    assert await client.call("ack", key=created["key"])
    paid = await client.events.get()
    assert "DealPaid" in paid["event"]
    assert await client.call("defer", key=paid["key"])
    assert await client.call("claimed") == [paid["key"]]
    assert await client.call("resolve", key=paid["key"])
    assert await client.call("claimed") == []
    await rejected(client, "invalid", "defer", key=paid["key"])
    await rejected(client, "denied", "item", key="mismatch")


async def main():
    fixture = Fixture()
    server = await asyncio.start_server(fixture.request, "127.0.0.1", 0)
    env = bridge.bridge_env()
    env["VEXEL_FIXTURE_PORT"] = str(server.sockets[0].getsockname()[1])
    async with server:
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(bridge, "BINARY", sys.argv[1]),
            patch.object(bridge, "bridge_env", return_value=env),
        ):
            root = Path(temp)
            (root / "session.cookies").write_text("# synthetic")
            # Start from the previous on-disk schema written with Python's SQLite.
            env["VEXEL_FIXTURE_DB"] = str(root / "stream.sqlite")
            db = sqlite3.connect(env["VEXEL_FIXTURE_DB"])
            try:
                db.executescript("""
                    CREATE TABLE sdk_snapshots(account TEXT PRIMARY KEY, state TEXT NOT NULL);
                    CREATE TABLE sdk_queue(account TEXT NOT NULL, key TEXT NOT NULL,
                        payload TEXT NOT NULL, claimed INTEGER DEFAULT 0, PRIMARY KEY(account,key));
                    INSERT INTO sdk_queue VALUES('other','unrelated','{}',1);
                """)
                legacy = dict(
                    initialized=False,
                    chats={},
                    deals={},
                    recent=[],
                    versions={},
                    sequence=0,
                )
                db.execute(
                    "INSERT INTO sdk_snapshots VALUES(?,?)",
                    ("seller", json.dumps(legacy)),
                )
                db.commit()
            finally:
                db.close()
            client = bridge.Bridge(root=root, directory=root)
            try:
                await client.open()
                await asyncio.wait_for(exercise(client, fixture), 15)
            finally:
                await client.close()
            db = sqlite3.connect(env["VEXEL_FIXTURE_DB"])
            try:
                assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                assert db.execute(
                    "SELECT key FROM sdk_queue WHERE account='other'"
                ).fetchall() == [("unrelated",)]
                updated = db.execute(
                    "SELECT state FROM sdk_snapshots WHERE account='seller'"
                ).fetchone()[0]
                assert json.loads(updated)["initialized"]
            finally:
                db.close()
    print("JSON lines contract OK")


if __name__ == "__main__":
    asyncio.run(main())
