"""Неофициальная Python-библиотека для работы с playerok.com по авторизации через cookie.

Слои: `core/` (провайдер-агностичный транспорт и контракты) → `graphql/` (декларативные
операции) → `models/` + `ports/` (домен и контракты) → `adapters/` (реализации) → `client`.
"""
from __future__ import annotations

__version__ = "1.0.0a1"

from .client import AsyncPlayerokClient, ClientBuilder, PlayerokClient
from .core.auth import AuthStrategy, RotatingAuth, StaticAuth
from .core.middleware import LoggingMiddleware
from .login import EmailCodeAuth, login_with_email_code, request_email_code
from .models import Credentials
from .session import CookieAuth
from .easy import AsyncPlayerok, Playerok, SQLiteCheckpointStore, ChatMessage

__all__ = ["Playerok", "AsyncPlayerok", "SQLiteCheckpointStore", "ChatMessage",
           "CookieAuth", "AsyncPlayerokClient", "ClientBuilder", "PlayerokClient", "Credentials", "__version__",
           "AuthStrategy", "RotatingAuth", "StaticAuth", "LoggingMiddleware",
           "EmailCodeAuth", "login_with_email_code", "request_email_code"]
