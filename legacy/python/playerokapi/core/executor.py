"""GraphQL executor: APQ, retries and mutation-safety over an injected registry.

The executor is provider-agnostic: the operation registry, rate limiter, retry
policy and middlewares are all injected. Mutations are never replayed
automatically — uncertain outcomes surface as UnknownMutationResultError.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Mapping, Sequence

from .auth import AuthStrategy
from .errors import (AuthenticationError, BotCheckError, ClientClosedError, GraphQLError,
                     PermissionDeniedError, ProtocolError, RateLimitError, TransportError,
                     UnknownMutationResultError)
from .middleware import CallContext, FixedExponentialBackoff, LocalRateLimiter, Middleware, \
    MiddlewareChain, RetryPolicy, retry_seconds
from .transport import FileUpload, Operation, RateLimiter, Response, Transport


class Executor:
    def __init__(self, transport: Transport, *, operations: Mapping[str, Operation],
                 timeout: float = 30, attempts: int = 3, limiter: RateLimiter | None = None,
                 retry_policy: RetryPolicy | None = None,
                 middlewares: Sequence[Middleware] = (),
                 auth: AuthStrategy | None = None):
        if timeout <= 0 or attempts < 1:
            raise ValueError("timeout and attempts must be positive")
        self.transport = transport
        self._operations = dict(operations)
        self.timeout = timeout
        self.attempts = attempts
        self.limiter = limiter or LocalRateLimiter()
        self._retry = retry_policy or FixedExponentialBackoff()
        self._chain = MiddlewareChain(middlewares, handler=self._send)
        self._auth = auth
        self._mutations = asyncio.Lock()
        self.closed = False
        self._limited_until = 0.0

    def operation(self, name: str) -> Operation:
        try:
            return self._operations[name]
        except KeyError:
            raise ValueError(f"Unknown operation: {name}") from None

    async def execute(self, name: str, variables: dict[str, object] | None = None, *,
                      uploads: dict[str, FileUpload] | None = None) -> dict[str, object]:
        if self.closed:
            raise ClientClosedError("Client is closed")
        op = self.operation(name)
        if op.kind == "subscription":
            raise ValueError("Use events for subscriptions")
        values = dict(variables or {})
        for field, default in (("hasSupportAccess", False), ("showForbiddenImage", True)):
            if field in op.variables:
                values.setdefault(field, default)
        if values.keys() - op.variables:
            raise ValueError(f"Unknown variables for {name}")
        sent = [False]
        async def run() -> dict[str, object]:
            if op.kind == "mutation":
                async with self._mutations:
                    return await self._run(op, values, uploads, sent)
            return await self._run(op, values, uploads, sent)
        try:
            return await asyncio.wait_for(run(), self.timeout)
        except asyncio.TimeoutError:
            error = UnknownMutationResultError if op.kind == "mutation" and sent[0] else TransportError
            raise error("Operation deadline exceeded", operation=name) from None
        except asyncio.CancelledError:
            # Cancellation propagates. A durable caller records `sending` before awaiting us.
            raise

    async def _send(self, context: CallContext) -> Response:
        return await self.transport.send(context.operation, context.payload,
                                         use_get=context.use_get, timeout=context.timeout,
                                         uploads=context.uploads)

    async def _run(self, op: Operation, values: dict[str, object],
                   uploads: dict[str, FileUpload] | None, sent: list[bool]) -> dict[str, object]:
        full_text = op.kind == "mutation"
        apq_fallback = False
        attempt = 0
        recovered = False

        async def recover_once(reason: str) -> bool:
            """One-shot identity recovery on 401/bot-check for READ operations only.

            Mutations are never retried: an uncertain outcome may have been committed.
            """
            nonlocal recovered
            if recovered or op.kind == "mutation" or self._auth is None:
                return False
            recovered = True
            if not await self._auth.on_rejected(reason):
                return False
            await self.transport.update_credentials(await self._auth.get())
            rotate = getattr(self.transport, "rotate", None)
            if rotate is not None:
                await rotate()
            return True

        while True:
            await self.limiter.acquire()
            remaining = self._limited_until - time.monotonic()
            if remaining > 0:
                raise RateLimitError("Requests paused by server", operation=op.name, status_code=429,
                                     retry_after=remaining)
            payload: dict[str, object] = {"operationName": op.name, "variables": values}
            if full_text:
                payload["query"] = op.text
            if op.kind == "query":
                payload["extensions"] = {"persistedQuery": {"version": 1, "sha256Hash": op.sha256}}
            request_id = str(uuid.uuid4())
            meta = {"operation": op.name, "request_id": request_id}
            try:
                sent[0] = True
                response = await self._chain(CallContext(
                    operation=op, payload=payload, use_get=not full_text,
                    timeout=self.timeout, uploads=uploads))
            except asyncio.CancelledError:
                raise
            except (AuthenticationError, BotCheckError, ClientClosedError, RateLimitError):
                raise
            except Exception:
                if op.kind == "mutation":
                    raise UnknownMutationResultError("Mutation transport outcome is unknown", **meta) from None
                attempt += 1
                if attempt >= self.attempts:
                    raise TransportError("Request could not be completed", **meta) from None
                await asyncio.sleep(self._retry.delay(attempt, None))
                continue
            meta["status_code"] = response.status
            meta["request_id"] = response.headers.get("x-request-id", request_id)
            body = response.body
            errors = body.get("errors") if isinstance(body, dict) else None
            code = None
            if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                extensions = errors[0].get("extensions")
                code = extensions.get("code") if isinstance(extensions, dict) else None
            if code == "PERSISTED_QUERY_NOT_FOUND" and op.kind == "query" and not apq_fallback:
                full_text, apq_fallback = True, True
                continue
            meta["code"] = code
            if response.bot_check:
                if await recover_once("bot_check"):
                    continue
                error = UnknownMutationResultError if op.kind == "mutation" else BotCheckError
                raise error("Anti-bot response", **meta)
            if response.status == 401 or code == "UNAUTHENTICATED":
                if await recover_once("auth"):
                    continue
                raise AuthenticationError("Authentication rejected", **meta)
            if response.status == 403 or code == "FORBIDDEN":
                raise PermissionDeniedError("Operation is not permitted", **meta)
            if response.status == 429 or response.status >= 500:
                delay = retry_seconds(response.headers.get("retry-after"))
                if response.status == 429 and delay is not None:
                    self._limited_until = max(self._limited_until, time.monotonic() + delay)
                if op.kind == "mutation":
                    raise UnknownMutationResultError("Mutation outcome is unconfirmed", **meta)
                attempt += 1
                if attempt >= self.attempts:
                    if response.status == 429:
                        raise RateLimitError("Retry budget exhausted", retry_after=delay, **meta)
                    raise TransportError("Retry budget exhausted", **meta)
                if response.status == 429 and delay is not None and delay >= self.timeout:
                    raise RateLimitError("Server delay exceeds deadline", retry_after=delay, **meta)
                await asyncio.sleep(self._retry.delay(attempt, response.headers.get("retry-after")))
                continue
            if errors:
                if op.kind == "mutation" and isinstance(body, dict) and body.get("data"):
                    raise UnknownMutationResultError("Partial mutation response", **meta)
                raise GraphQLError("GraphQL operation rejected", **meta)
            if response.status != 200 or not isinstance(body, dict) or not isinstance(body.get("data"), dict):
                error = UnknownMutationResultError if op.kind == "mutation" else ProtocolError
                raise error("Invalid GraphQL response", **meta)
            return body["data"]
