"""Авторизация по email + коду из письма (альтернатива кукам — выбор пользователя).

Цепочка из бандла сайта (схема не выдумывается):
1. `getEmailAuthCode($email)` — отправляет код на почту;
2. `checkEmailAuthCode($input)` — проверяет код; объекта токена в ответе НЕТ, сессия
   выдаётся через HTTP-заголовок `Set-Cookie` (транспорт отдаёт его в `Response.headers`);
3. сессия подтверждается read-запросом `viewer`.

Форма `CheckEmailAuthCodeInput` = `{email, code}` подтверждена живым прогоном 01.11.2026
(как и выдача сессии через Set-Cookie; токен фактически кладётся в cookie-jar сессии —
`_extract_session_token` читает и заголовок, и jar).

Для MCP/ботов — два раздельных вызова: `request_email_code()` и `login_with_email_code()`.
Для интерактива — `EmailCodeAuth` (AuthStrategy): сам запрашивает код и берёт его из
`code_provider`. Капча/bot-check не обходится: `BotCheckError` означает, что проверку нужно
решить в реальном браузере, либо авторизоваться куками.
"""
from __future__ import annotations

import re
from collections.abc import Awaitable, Callable

from . import models as m
from .adapters.transport_curl import CurlTransport
from .core.errors import AuthenticationError, BotCheckError, ProtocolError
from .core.executor import Executor
from .core.transport import Operation, Response, Transport
from .graphql.registry import OPERATIONS

#: Async-колбэк, который доставляет код пользователю (ввод в терминале, форма на сайте и т.п.).
CodeProvider = Callable[[str], Awaitable[str]]

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_TOKEN_COOKIE_RE = re.compile(r"(?:^|;\s*)token=([^;\s]+)")


def _validate_email(email: str) -> str:
    if not isinstance(email, str) or not _EMAIL_RE.match(email.strip()):
        raise ValueError("Некорректный email")
    return email.strip()


def _validate_code(code: str) -> str:
    if not isinstance(code, str) or not code.strip():
        raise ValueError("Код не может быть пустым")
    return code.strip()


def _build_transport(*, proxy: str | None, user_agent: str | None,
                     transport: Transport | None) -> Transport:
    if transport is not None:
        return transport
    return CurlTransport(m.Credentials(cookies="", user_agent=user_agent), proxy=proxy)


async def _post(transport: Transport, op: Operation, variables: dict[str, object]) -> Response:
    """Мутация полным текстом без Executor: нужен доступ к заголовкам ответа (Set-Cookie)."""
    payload: dict[str, object] = {"operationName": op.name, "variables": variables, "query": op.text}
    response = await transport.send(op, payload, use_get=False, timeout=20)
    if response.bot_check:
        raise BotCheckError("Anti-bot response", operation=op.name)
    body = response.body
    errors = body.get("errors") if isinstance(body, dict) else None
    if errors:
        message = errors[0].get("message") if isinstance(errors[0], dict) else None
        raise AuthenticationError(f"Сервер отклонил запрос: {message or 'без описания'}",
                                  operation=op.name)
    if response.status != 200 or not isinstance(body, dict) or not isinstance(body.get("data"), dict):
        raise AuthenticationError("Сервер вернул некорректный ответ", operation=op.name,
                                  status_code=response.status)
    return response


def _extract_session_token(response: Response, transport: Transport) -> str:
    """Достаёт `token=...`: сначала из set-cookie (словарь заголовков схлопывает несколько
    Set-Cookie в один), затем из cookie-jar сессии — сервер кладёт куку именно туда."""
    header = response.headers.get("set-cookie", "")
    match = _TOKEN_COOKIE_RE.search(header)
    if match:
        return f"token={match.group(1)}"
    session_cookies = getattr(transport, "session_cookies", None)
    token = session_cookies().get("token") if callable(session_cookies) else None
    if token:
        return f"token={token}"
    raise ProtocolError("Сервер не выдал сессионную куку token", operation="checkEmailAuthCode")


async def request_email_code(email: str, *, proxy: str | None = None,
                             user_agent: str | None = None,
                             transport: Transport | None = None) -> None:
    """Шаг 1 (для MCP): отправить код авторизации на почту.

    Не использует Executor — неудача поднимает `AuthenticationError` с сообщением сервера
    (например, «пользователь не найден» или лимит отправки).
    """
    transport_ = _build_transport(proxy=proxy, user_agent=user_agent, transport=transport)
    try:
        await _post(transport_, OPERATIONS["getEmailAuthCode"], {"email": _validate_email(email)})
    finally:
        if transport is None:
            await transport_.close()


async def login_with_email_code(email: str, code: str, *, proxy: str | None = None,
                                user_agent: str | None = None,
                                transport: Transport | None = None) -> m.Credentials:
    """Шаг 2 (для MCP): проверить код и получить `Credentials` с сессионной кукой.

    Возвращает куки вида `token=...` — передавайте их в `AsyncPlayerokClient(Credentials(...))`
    или сохраняйте вне репозитория. Успешность подтверждается read-запросом `viewer`.
    """
    email = _validate_email(email)
    code = _validate_code(code)
    transport_ = _build_transport(proxy=proxy, user_agent=user_agent, transport=transport)
    try:
        response = await _post(transport_, OPERATIONS["checkEmailAuthCode"],
                               {"input": {"email": email, "code": code}})
        credentials = m.Credentials(cookies=_extract_session_token(response, transport_),
                                    user_agent=user_agent)
        executor = Executor(transport_, operations=OPERATIONS, attempts=1)
        await transport_.update_credentials(credentials)
        viewer = await executor.execute("viewer", {})
        if not isinstance(viewer.get("viewer"), dict) or not viewer["viewer"].get("id"):
            raise AuthenticationError("Сессия не подтверждена", operation="viewer")
        return credentials
    finally:
        if transport is None:
            await transport_.close()


class EmailCodeAuth:
    """AuthStrategy: при первом `get()` выполняет полный логин по email + коду.

    :param email: почта аккаунта playerok.
    :param code_provider: async-колбэк `(prompt: str) -> str` — доставляет код пользователя
        (ввод в терминале, форма сайта, вопрос через MCP и т.п.).
    :param proxy/user_agent/transport: параметры транспорта логина (по умолчанию — свой CurlTransport).
    """

    def __init__(self, email: str, *, code_provider: CodeProvider, proxy: str | None = None,
                 user_agent: str | None = None, transport: Transport | None = None):
        self._email = email
        self._code_provider = code_provider
        self._proxy = proxy
        self._user_agent = user_agent
        self._transport = transport
        self._credentials: m.Credentials | None = None

    async def get(self) -> m.Credentials:
        if self._credentials is None:
            await self.request_code()
            code = await self._code_provider(
                f"Код авторизации playerok отправлен на {self._email}. Введите код:")
            self._credentials = await self.verify(code)
        return self._credentials

    async def on_rejected(self, reason: str) -> bool:
        return False

    async def request_code(self) -> None:
        await request_email_code(self._email, proxy=self._proxy, user_agent=self._user_agent,
                                 transport=self._transport)

    async def verify(self, code: str) -> m.Credentials:
        self._credentials = await login_with_email_code(
            self._email, code, proxy=self._proxy, user_agent=self._user_agent,
            transport=self._transport)
        return self._credentials

    async def refresh(self) -> m.Credentials:
        """Повторный логин (например, после истечения сессии)."""
        self._credentials = None
        return await self.get()
