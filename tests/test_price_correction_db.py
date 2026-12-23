"""Неизвестная цена в отборе и правка цен на живом Postgres (нужен `TEST_DATABASE_URL`)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from sniffer.db import models
from sniffer.db.repositories.listings import ListingRepository
from sniffer.db.repositories.price_correction import PriceCorrectionRepository
from sniffer.db.repositories.raw_messages import RawMessageRepository
from sniffer.domain.records import Listing, MatchFilter
from sniffer.pipeline.correct_price import correct_price
from tests.test_price_roles import CBR300
from tests.test_primary_sources_db import chats, raw

NOW = datetime.now(UTC).replace(microsecond=0)


async def _bike(session: AsyncSession, number: int, price: int | None) -> Listing:
    (raw_id,) = await RawMessageRepository(session).add_many(
        [raw(-1001, number, 72, f"{CBR300}\n№ {number}")]
    )
    return await ListingRepository(session).add(
        Listing(
            raw_message_id=raw_id,
            deal_type="sell",
            category="motorbike",
            city="nha_trang",
            title="Honda CBR300R",
            summary="",
            tg_link=f"https://t.me/a_group/{number}",
            posted_at=NOW - timedelta(hours=72),
            price_amount=Decimal(price) if price is not None else None,
            price_currency="VND" if price is not None else None,
            price_period="once" if price is not None else None,
            attributes={"price_up_to": 59_000_000, "brand": "honda"},
            external_id=f"-1001:{number}",
        )
    )


async def test_an_unknown_price_passes_no_price_bound(db_session: AsyncSession) -> None:
    await chats(db_session)
    known = await _bike(db_session, 1, 20_000_000)
    unknown = await _bike(db_session, 2, None)
    await db_session.commit()

    async def found(**bounds: Any) -> set[int | None]:
        spec = MatchFilter(city="nha_trang", category="motorbike", **bounds)
        return {row.id for row in await ListingRepository(db_session).search_catalog(spec)}

    assert await found() == {known.id, unknown.id}
    assert await found(max_price_vnd=Decimal(30_000_000)) == {known.id}
    assert await found(min_price_vnd=Decimal(10_000_000)) == {known.id}


async def test_a_correction_keeps_the_text_and_history_and_sends_nothing(
    db_session: AsyncSession,
) -> None:
    await chats(db_session)
    stored = await _bike(db_session, 1, 23_500_000)
    await db_session.execute(
        text("INSERT INTO catalog_watch_credentials (tg_chat_id, token_hash) VALUES (7, :hash)"),
        {"hash": "a" * 64},
    )
    await db_session.execute(
        text("INSERT INTO catalog_watches (tg_chat_id, filters) VALUES (7, '{}')")
    )
    await db_session.commit()
    repo = PriceCorrectionRepository(db_session)
    (item,) = await repo.page("telegram_archive", after_id=0, limit=10)
    assert item.text is not None
    correction = correct_price(item.listing, item.text)
    assert correction is not None

    assert await repo.correct(item.listing, correction.patch, correction.role)
    # Второй раз по устаревшей строке — не запись и не второе событие.
    assert not await repo.correct(item.listing, correction.patch, correction.role)
    await db_session.commit()

    (after,) = await repo.page("telegram_archive", after_id=0, limit=10)
    assert after.text == item.text
    assert after.listing.id == stored.id and after.listing.posted_at == item.listing.posted_at
    assert after.listing.price_amount == Decimal(59_000_000)
    assert after.listing.attributes == {"brand": "honda"}
    (event,) = (await db_session.scalars(select(models.ListingCleanupEvent))).all()
    assert (event.listing_id, event.action) == (stored.id, "price_role")
    assert Decimal(event.before["price_amount"]) == 23_500_000
    assert event.before["attributes"] == {"price_up_to": 59_000_000}
    assert event.before["role"] == "spend"
    delivered = await db_session.execute(
        text("SELECT tg_chat_id, canonical_url FROM catalog_watch_delivered")
    )
    assert [tuple(row) for row in delivered] == [(7, "https://t.me/a_group/1")]
    assert await db_session.scalar(select(func.count()).select_from(models.Outbox)) == 0
