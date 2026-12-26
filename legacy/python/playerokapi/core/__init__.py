"""Provider-agnostic core: transport contracts, executor, strategies.

Nothing in this package may know about playerok.com — no endpoints, no GraphQL
operation names, no site-specific models. Knowledge about the site lives in
`playerokapi/graphql/` (operations) and `playerokapi/adapters/` (implementations).
"""
from .auth import AuthStrategy, StaticAuth
from .errors import (AuthenticationError, BotCheckError, ClientClosedError, GraphQLError,
                     PermissionDeniedError, PlayerokError, ProtocolError, RateLimitError,
                     TransportError, UnknownMutationResultError)
from .executor import Executor
from .middleware import (CallContext, FixedExponentialBackoff, LocalRateLimiter, Middleware,
                         MiddlewareChain, RetryPolicy)
from .transport import (CredentialProvider, FileUpload, Operation, RateLimiter, Response,
                        Transport, encode_json)

__all__ = [
    "AuthStrategy", "StaticAuth",
    "AuthenticationError", "BotCheckError", "ClientClosedError",
    "GraphQLError", "PermissionDeniedError", "PlayerokError", "ProtocolError",
    "RateLimitError", "TransportError", "UnknownMutationResultError",
    "Executor", "CallContext", "FixedExponentialBackoff", "LocalRateLimiter",
    "Middleware", "MiddlewareChain", "RetryPolicy",
    "CredentialProvider", "FileUpload", "Operation", "RateLimiter", "Response",
    "Transport", "encode_json",
]
