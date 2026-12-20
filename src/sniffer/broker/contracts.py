"""Контракты брокера, не зависящие от хранения.

Клиент AIbroker обязан быть пригоден для маленьких утилит и тестов без
Postgres. Поэтому тип приёмника учёта живёт в модуле-листе: импорт клиента не
должен загружать ``broker.usage``, а тот — SQLAlchemy и репозитории.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, TypeGuard

if TYPE_CHECKING:
    from sniffer.broker.client import BrokerResult


def valid_tool_call_id(value: object, *, max_chars: int = 4096) -> TypeGuard[str]:
    """Correlation IDs are opaque; some API providers embed continuation metadata."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= max_chars
        and all("!" <= char <= "~" for char in value)
    )


class UsageSink(Protocol):
    """Куда клиент сообщает о завершившемся платном вызове."""

    async def __call__(self, capability: str, result: BrokerResult) -> None: ...
