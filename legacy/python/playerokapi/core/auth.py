"""Стратегии аутентификации: статические креды и ротация пула.

Поставщик-независимый уровень: стратегии лишь поставляют учётные данные
и реагируют на отказ сервера, ничего не зная о конкретном сайте.
"""
from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from ..models import Credentials


class AuthStrategy(Protocol):
    """Supplies credentials and reacts to rejections (401/UNAUTHENTICATED, bot-check)."""

    async def get(self) -> Credentials: ...

    async def on_rejected(self, reason: str) -> bool:
        """Called when the server rejected an operation (reason: "auth" or "bot_check").
        Returns True if a DIFFERENT credential set is available for one retry."""
        ...


class StaticAuth:
    """Фиксированный набор учётных данных."""

    def __init__(self, credentials: Credentials):
        self._credentials = credentials

    async def get(self) -> Credentials:
        """Возвращает текущие учётные данные."""
        return self._credentials

    def update(self, credentials: Credentials) -> None:
        """Заменяет сохранённые учётные данные."""
        self._credentials = credentials

    async def on_rejected(self, reason: str) -> bool:
        """Альтернативных кредов нет — повтор невозможен."""
        return False


class RotatingAuth:
    """Пул учётных данных с ротацией при отказе сервера."""

    def __init__(self, credentials: Sequence[Credentials]):
        if not credentials:
            raise ValueError("RotatingAuth needs at least one credential")
        self._credentials: tuple[Credentials, ...] = tuple(credentials)
        self._index = 0

    async def get(self) -> Credentials:
        """Возвращает текущий элемент пула."""
        return self._credentials[self._index]

    async def on_rejected(self, reason: str) -> bool:
        """Переходит к следующему пулу кредов; False, если пул исчерпан."""
        if self._index + 1 >= len(self._credentials):
            return False
        self._index += 1
        return True

    @property
    def current_index(self) -> int:
        """Индекс текущего элемента пула."""
        return self._index
