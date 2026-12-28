from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from vexel.panel import Panel
from vexel.store import Store


def panel_for(case):
    db = Store(":memory:", 1, "seller")
    case.addCleanup(db.db.close)
    api = NS(account="seller", call=AsyncMock(), claims=[])
    bot = NS(id=42, download=AsyncMock())
    panel = Panel(bot, 1, db, api)
    panel.ui.show = AsyncMock(return_value=NS(message_id=7))
    return panel


def message(text=None, *, doc=None, reply=None, owner=1):
    return NS(
        text=text,
        caption=None,
        document=doc,
        photo=None,
        chat=NS(type="private", id=owner),
        from_user=NS(id=owner, is_bot=False),
        sender_chat=None,
        via_bot=None,
        forward_origin=None,
        is_automatic_forward=False,
        chat_shared=None,
        reply_to_message=reply,
        delete=AsyncMock(),
    )
