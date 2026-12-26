"""Stable, secret-free error taxonomy for the transport and protocol layers."""
from __future__ import annotations


class PlayerokError(Exception):
    def __init__(self, message: str = "Operation failed", *, operation: str | None = None,
                 status_code: int | None = None, code: str | None = None,
                 request_id: str | None = None):
        super().__init__(message)
        self.message = message
        self.retry_after: float | None = None
        self.uncertain = isinstance(self, UnknownMutationResultError)
        self.retryable = isinstance(self, (RateLimitError, TransportError))
        self.operation = operation
        self.status_code = status_code
        self.code = code
        self.request_id = request_id


class AuthenticationError(PlayerokError):
    pass


class NotFoundError(PlayerokError):
    pass


class PermissionDeniedError(PlayerokError):
    pass


class RateLimitError(PlayerokError):
    """Rate limit hit. `retry_after` (seconds) is part of the contract: packagers fill it
    when the marketplace says how long to wait; `None` means "back off on your own".

    SDK-specific subclasses may add `reset` or other fields; this base field keeps the
    polling layer and the HTTP edge from having to know which SDK raised the error.
    """

    def __init__(self, message: str = "Operation failed", *, operation: str | None = None,
                 status_code: int | None = None, code: str | None = None,
                 request_id: str | None = None, retry_after: float | None = None):
        super().__init__(message, operation=operation, status_code=status_code, code=code,
                         request_id=request_id)
        self.retry_after = retry_after


class BotCheckError(PlayerokError):
    pass


class TransportError(PlayerokError):
    pass


class ProtocolError(PlayerokError):
    pass


class UnknownMutationResultError(PlayerokError):
    """The server may have committed the mutation. Do not automatically replay it."""


class GraphQLError(PlayerokError):
    pass


class ClientClosedError(PlayerokError):
    pass
