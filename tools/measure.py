"""Offline baseline using the preserved SDK's page decoder and snapshot routine."""
import asyncio
import json
from pathlib import Path
from statistics import median
import sys
import time

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "legacy/python"))
from playerokapi.adapters.services import _parse_page
from playerokapi.eventstream import EventStream
from playerokapi.models import Chat

page = (root / "benches/chats.json").read_text()
pages = [page.replace('"id":"', f'"id":"{i}-') for i in range(50)]


def decode(raw):
    return _parse_page(json.loads(raw), Chat, "userChats")


class Chats:
    async def iter(self, *, limit):
        for raw in pages:
            for chat in decode(raw).items:
                yield chat


class Client:
    chats = Chats()


async def main():
    stream = EventStream(Client())
    baseline = await stream._chat_snapshot("test", {}, [])
    assert len(baseline) == 5000
    previous = {"initialized": True, "chats": baseline}
    parsing, snapshots = [], []
    for _ in range(11):
        start = time.perf_counter_ns()
        decode(page)
        parsing.append(time.perf_counter_ns() - start)
        events = []
        start = time.perf_counter_ns()
        await stream._chat_snapshot("test", previous, events)
        snapshots.append(time.perf_counter_ns() - start)
        assert not events
    print("page_ns=", median(parsing))
    print("snapshot_ns=", median(snapshots))


asyncio.run(main())
