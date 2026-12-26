"""Transport contracts: wire types and the replaceable send/subscribe interface."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Literal, Protocol

from ..models import Credentials, FileUpload


def encode_json(value: object) -> str:
    """Preserve Decimal as a JSON numeric literal (not float or a quoted string)."""
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("Non-finite decimal")
        return str(value)
    if isinstance(value, Enum):
        return encode_json(value.value)
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(k) + ":" + encode_json(v) for k, v in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(encode_json(v) for v in value) + "]"
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


@dataclass(frozen=True)
class Operation:
    name: str
    text: str
    kind: str
    variables: frozenset[str]
    sha256: str


@dataclass(frozen=True)
class SubscriptionFrame:
    """A connection notification or a response routed to its original operation."""
    kind: Literal["connected", "next", "error", "complete"]
    operation: str = ""
    payload: dict[str, object] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class Response:
    status: int
    body: object
    headers: dict[str, str]
    bot_check: bool = False
    set_cookies: tuple[str, ...] = field(default=(), repr=False)


class Transport(Protocol):
    async def send(self, operation: Operation, payload: dict[str, object], *,
                   use_get: bool, timeout: float,
                   uploads: dict[str, FileUpload] | None = None) -> Response: ...
    async def close(self) -> None: ...
    async def update_credentials(self, credentials: Credentials) -> None: ...


class RateLimiter(Protocol):
    async def acquire(self) -> None: ...


class CredentialProvider(Protocol):
    async def get(self) -> Credentials: ...
