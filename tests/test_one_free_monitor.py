"""One active free monitor per account: replacing, stopping, history and concurrent calls."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from sniffer.catalog_mcp import watch_tools
from sniffer.dashboard import app as dashboard
from sniffer.dashboard.app import create_app
from sniffer.db.models import Listing, catalog_watch_history
from sniffer.db.repositories.catalog_watches import CatalogWatchRepository
from sniffer.domain.catalog_watches import WatchFilters
from sniffer.notifier import catalog_watches

FIRST, SECOND = 254321, 254322
BIKE: dict[str, Any] = {
    "city": "nha_trang",
    "category": "motorbike",
    "deal_type": "sell",
    "min_engine_cc": 110,
    "max_engine_cc": 350,
    "max_price_vnd": 30_000_000,
}
Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture
async def sessions(db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> Sessions:
    maker = async_sessionmaker(db_engine, expire_on_commit=False)

    @asynccontextmanager
    async def isolated() -> AsyncIterator[AsyncSession]:
        async with maker() as session:
            yield session

    for module in (dashboard, watch_tools, catalog_watches):
        monkeypatch.setattr(module, "session_scope", isolated)
    return maker


async def _key(sessions: Sessions, chat: int) -> str:
    async with sessions.begin() as session:
        return await CatalogWatchRepository(session).issue(chat)


async def _start(sessions: Sessions, chat: int, **changes: Any) -> int:
    async with sessions.begin() as session:
        watch = await CatalogWatchRepository(session).start(
            chat, WatchFilters.model_validate(BIKE | changes)
        )
        return watch.id


async def _running(sessions: Sessions, chat: int) -> list[WatchFilters]:
    async with sessions() as session:
        return [watch.filters for watch in await CatalogWatchRepository(session).active(chat)]


async def _history(sessions: Sessions, chat: int) -> list[tuple[str, int]]:
    table = catalog_watch_history
    async with sessions() as session:
        rows = await session.execute(
            select(table.c.reason, table.c.filters).where(table.c.tg_chat_id == chat)
        )
        return sorted((row.reason, row.filters["max_engine_cc"]) for row in rows)


async def test_concurrent_calls_leave_one_monitor_per_account(sessions: Sessions) -> None:
    keys = {chat: await _key(sessions, chat) for chat in (FIRST, SECOND)}
    app = create_app()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://lbot.zapleo.com"
        ) as client,
    ):

        async def create(chat: int, max_cc: int) -> dict[str, Any]:
            response = await client.post(
                "/mcp/personal",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "create_watch",
                        "arguments": {"filters": BIKE | {"max_engine_cc": max_cc}},
                    },
                },
                headers={
                    "accept": "application/json, text/event-stream",
                    "Authorization": f"Bearer {keys[chat]}",
                },
            )
            result: dict[str, Any] = response.json()["result"]
            return result

        results = await asyncio.gather(
            create(FIRST, 150), create(FIRST, 200), create(SECOND, 250), create(SECOND, 250)
        )

    assert not any(result.get("isError") for result in results), results
    [kept] = await _running(sessions, FIRST)
    assert kept.max_engine_cc in (150, 200)
    replaced = {150: 200, 200: 150}[kept.max_engine_cc]
    assert await _history(sessions, FIRST) == [("replaced", replaced)]
    [other] = await _running(sessions, SECOND)
    assert other.max_engine_cc == 250, "another account keeps its own monitor"
    assert await _history(sessions, SECOND) == [], "the same filter twice is one monitor"


async def test_replacing_and_stopping_are_repeatable_and_kept_in_history(
    sessions: Sessions,
) -> None:
    await _key(sessions, FIRST)
    watch = await _start(sessions, FIRST)
    assert await _start(sessions, FIRST, max_engine_cc=200) == watch
    assert await _start(sessions, FIRST, max_engine_cc=200) == watch
    assert await _history(sessions, FIRST) == [("replaced", 350)]

    for expected in (True, False):
        async with sessions.begin() as session:
            assert await CatalogWatchRepository(session).stop(FIRST, watch) is expected
    assert await _running(sessions, FIRST) == []
    assert await _history(sessions, FIRST) == [("replaced", 350), ("stopped", 200)]
    assert await _start(sessions, FIRST, max_engine_cc=200) != watch, "it can be started again"


async def test_several_old_monitors_are_reported_and_left_alone(sessions: Sessions) -> None:
    await _key(sessions, FIRST)
    await _start(sessions, FIRST)
    async with sessions.begin() as session:
        await session.execute(
            text(
                """INSERT INTO catalog_watches (tg_chat_id, filters)
                SELECT tg_chat_id, filters || '{"max_engine_cc": 300}' FROM catalog_watches"""
            )
        )
    with pytest.raises(ValueError, match="You have 2 monitors"):
        await _start(sessions, FIRST, max_engine_cc=200)
    assert len(await _running(sessions, FIRST)) == 2
    assert await _history(sessions, FIRST) == []


async def test_a_replaced_filter_sends_new_matches_only(sessions: Sessions) -> None:
    def bike(number: int, engine_cc: int) -> Listing:
        return Listing(
            source="chotot",
            external_id=str(number),
            tg_link=f"https://www.chotot.com/{number}.htm",
            deal_type="sell",
            category="motorbike",
            city="nha_trang",
            title="Bike",
            summary="Synthetic test",
            price_amount=Decimal(20_000_000),
            price_currency="VND",
            price_period="once",
            attributes={"engine_cc": engine_cc},
            posted_at=datetime.now(UTC),
        )

    sent: list[str] = []

    async def send(chat: int, message: str) -> None:
        assert chat == FIRST
        sent.append(message)

    await _key(sessions, FIRST)
    await _start(sessions, FIRST, max_engine_cc=125)
    async with sessions.begin() as session:
        session.add(bike(501, 200))
    await _start(sessions, FIRST)
    assert await catalog_watches.tick(send)
    assert sent == [], "what was posted before the new filter is not a new match for it"

    async with sessions.begin() as session:
        session.add_all([bike(502, 109), bike(503, 350), bike(504, 351)])
        await session.execute(text("UPDATE catalog_watches SET next_check_at = now()"))
    assert await catalog_watches.tick(send)
    assert len(sent) == 1 and "/503.htm" in sent[0]
