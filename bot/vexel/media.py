"""Bounded transfers between Telegram and Playerok. Files never enter the database."""

import asyncio
import base64
import io
from urllib.parse import urlsplit

import aiohttp
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BufferedInputFile

from .login import looks_sensitive

LIMIT = 5 * 1024 * 1024
STOCK_LIMIT = 1024 * 1024
FORMATS = {
    "image/jpeg": "photo.jpg",
    "image/png": "photo.png",
    "image/webp": "photo.webp",
    "application/pdf": "document.pdf",
    "text/plain": "document.txt",
}
HELP = "Пришлите JPEG, PNG, WebP, PDF или TXT до 5 МиБ."
ERRORS = (
    ValueError,
    TelegramAPIError,
    OSError,
    asyncio.TimeoutError,
    aiohttp.ClientError,
)


class Buffer(io.BytesIO):
    def __init__(self, limit=LIMIT):
        super().__init__()
        self.limit = limit

    def write(self, data):
        if self.tell() + len(data) > self.limit:
            raise ValueError("size")
        return super().write(data)


async def stock_text(bot, document):
    if not (document.file_name or "").casefold().endswith(".txt"):
        raise ValueError("type")
    if document.file_size is not None and not 0 < document.file_size <= STOCK_LIMIT:
        raise ValueError("size")
    with Buffer(STOCK_LIMIT) as buf:
        await asyncio.wait_for(
            bot.download(document.file_id, destination=buf), timeout=20
        )
        text = buf.getvalue().decode("utf-8-sig")
    if not text.strip() or "\0" in text or looks_sensitive(text):
        raise ValueError("content")
    return text


def source(msg, image=False):
    doc = msg.photo[-1] if msg.photo else msg.document
    mime = "image/jpeg" if msg.photo else getattr(doc, "mime_type", None)
    if not doc or mime not in FORMATS or (image and not mime.startswith("image/")):
        raise ValueError("type")
    if doc.file_size is not None and not 0 < doc.file_size <= LIMIT:
        raise ValueError("size")
    return doc.file_id, mime


def detect(data, hint):
    if not data or len(data) > LIMIT:
        raise ValueError("size")
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if hint == "text/plain" and b"\0" not in data:
        if not looks_sensitive(data.decode("utf-8-sig")):
            return hint
    raise ValueError("type")


async def telegram(bot, ref):
    file_id, mime = ref
    with Buffer() as buf:
        await asyncio.wait_for(bot.download(file_id, destination=buf), timeout=20)
        data = buf.getvalue()
    if detect(data, mime) != mime:
        raise ValueError("mime")
    return {"file": base64.b64encode(data).decode("ascii"), "mime": mime}


def links(message):
    files = [message.get("file"), *(message.get("images") or [])]
    urls = [f.get("url") for f in files if isinstance(f, dict)]
    urls.extend(message.get("imageLinks") or [])
    return list(dict.fromkeys(u for u in urls if isinstance(u, str) and u))[:10]


def attachments(message):
    """Public format labels only. Download still validates the host and actual bytes."""
    doc = message.get("file") or {}
    items = []
    for url in links(message):
        if url != doc.get("url"):
            kind = "Фото"
        else:
            mime = (doc.get("mime") or "").casefold()
            name = (
                doc.get("filename") or url.partition("?")[0].partition("#")[0]
            ).casefold()
            if mime.startswith("image/") or name.endswith(
                (".png", ".jpg", ".jpeg", ".webp")
            ):
                kind = "Фото"
            elif mime == "application/pdf" or name.endswith(".pdf"):
                kind = "PDF"
            elif mime == "text/plain" or name.endswith(".txt"):
                kind = "Текстовый файл"
            else:
                kind = "Файл"
        items.append((kind, url))
    return items


def summary(files):
    labels = [kind for kind, _ in files]
    return (
        "📎 "
        + " · ".join(
            kind if labels.count(kind) == 1 else f"{kind} × {labels.count(kind)}"
            for kind in dict.fromkeys(labels)
        )
        if labels
        else ""
    )


async def download(url):
    # Never send the seller's cookies to a CDN or follow a redirect from a chat.
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc.lower() not in {
        "i.playerok.com",
        "playerok.com",
        "cdn.playerok.com",
        "files.playerok.com",
    }:
        raise ValueError("url")
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=12), auto_decompress=False
    ) as session:
        async with session.get(url, allow_redirects=False) as response:
            if response.status != 200 or (response.content_length or 0) > LIMIT:
                raise ValueError("file")
            with Buffer() as buf:
                async for part in response.content.iter_chunked(65536):
                    buf.write(part)
                data = buf.getvalue()
            return data, detect(data, response.content_type)


async def forward(bot, target, url, *, thread=None, caption=None, allowed=None):
    data, mime = await download(url)
    if allowed and not await allowed():
        raise ValueError("access")
    upload = BufferedInputFile(data, filename=FORMATS[mime])
    options = dict(message_thread_id=thread, caption=caption, protect_content=True)
    if mime in ("image/jpeg", "image/png"):
        return await bot.send_photo(target, upload, **options)
    return await bot.send_document(target, upload, **options)
