"""Неизвестная цена в отборе и правка цен на живом Postgres (нужен `TEST_DATABASE_URL`)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from sniffer.db import models
from sniffer.db.models import catalog_watch_delivered
from sniffer.db.repositories.catalog_watches import CatalogWatchRepository, DueWatch
from sniffer.db.repositories.listings import ListingRepository
from sniffer.db.repositories.price_correction import PriceCorrectionRepository
from sniffer.db.repositories.raw_messages import RawMessageRepository
from sniffer.domain.catalog_watches import WatchFilters
from sniffer.domain.listing_patch import ListingWithText
from sniffer.domain.passport import Category, Intent, Passport
from sniffer.domain.records import Listing, MatchFilter
from sniffer.matching.rules import worth_sending
from sniffer.pipeline.correct_price import Correction, correct_price
from tests.test_price_roles import CBR300
from tests.test_primary_sources_db import chats, raw

NOW = datetime.now(UTC).replace(microsecond=0)
DAY = timedelta(hours=24)


async def _bike(session: AsyncSession, number: int, price: int | None) -> Listing:
    """Пересланный пост: личный монитор берёт только ссылки на оригинал."""
    origin = {"origin_kind": "forward", "origin_chat_tg_id": -1002, "origin_msg_id": number}
    (raw_id,) = await RawMessageRepository(session).add_many(
        [raw(-1001, number, 72, f"{CBR300}\n№ {number}", **origin)]
    )
    return await ListingRepository(session).add(
        Listing(
            raw_message_id=raw_id,
            deal_type="sell",
            category="motorbike",
            city="nha_trang",
            title="Honda CBR300R",
            summary="",
            tg_link=f"https://t.me/b_group/{number}",
            posted_at=NOW - timedelta(hours=72),
            price_amount=Decimal(price) if price is not None else None,
            price_currency="VND" if price is not None else None,
            price_period="once" if price is not None else None,
            attributes={"price_up_to": 59_000_000, "brand": "honda"},
            external_id=f"-1002:{number}",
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
    await db_session.commit()
    repo = PriceCorrectionRepository(db_session)
    item = await repo.one("telegram_archive", stored.id or 0)
    assert item is not None and item.text is not None
    correction = correct_price(item.listing, item.text)
    assert correction is not None
    watch = DueWatch(
        id=1,
        tg_chat_id=7,
        filters=WatchFilters.model_validate(
            {"category": "motorbike", "min_price_vnd": 50_000_000, "max_price_vnd": 100_000_000}
        ),
        created_at=NOW - timedelta(days=30),
        after_id=0,
    )

    # Текст сменился после расчёта — ни правки, ни события.
    stale = replace(item, text=f"{item.text} торг")
    assert not await repo.correct(stale, correction.patch, correction.role, min_age=DAY)
    assert await repo.correct(item, correction.patch, correction.role, min_age=DAY)
    # Второй раз по устаревшей строке — не запись и не второе событие.
    assert not await repo.correct(item, correction.patch, correction.role, min_age=DAY)
    await db_session.commit()

    after = await repo.one("telegram_archive", stored.id or 0)
    assert after is not None and after.text == item.text
    assert after.listing.posted_at == item.listing.posted_at
    assert after.listing.price_amount == Decimal(59_000_000)
    assert after.listing.attributes == {"brand": "honda"}
    (event,) = (await db_session.scalars(select(models.ListingCleanupEvent))).all()
    assert (event.listing_id, event.action) == (stored.id, "price_role")
    assert Decimal(event.before["price_amount"]) == 23_500_000
    assert event.before["attributes"] == {"price_up_to": 59_000_000}
    assert event.before["role"] == "spend"

    # Чужой монитор: новой карточка не считается, а квитанции доставки никто не писал.
    watches = CatalogWatchRepository(db_session)
    assert await watches.next_listing(watch, cities=["nha_trang"], models=[]) is None
    receipts = await db_session.scalar(select(func.count()).select_from(catalog_watch_delivered))
    assert receipts == 0
    assert await db_session.scalar(select(func.count()).select_from(models.Outbox)) == 0
    wanted = Passport(intent=Intent.BUY, category=Category.MOTORBIKE, city="nha_trang")
    assert not worth_sending(after.listing, wanted, now=NOW)

    # Перепост снова новость, даже если он вышел до правки, а собран после неё.
    await db_session.execute(
        update(models.Listing).values(posted_at=NOW - timedelta(hours=1), is_active=True)
    )
    found = await watches.next_listing(watch, cities=["nha_trang"], models=[])
    assert found is not None and found.id == stored.id


async def _read(session: AsyncSession) -> tuple[ListingWithText, Correction]:
    """Карточка с чужой суммой и одобренная правка: момент между чтением и записью."""
    await chats(session)
    stored = await _bike(session, 1, 23_500_000)
    await session.commit()
    item = await PriceCorrectionRepository(session).one("telegram_archive", stored.id or 0)
    assert item is not None and item.text is not None
    correction = correct_price(item.listing, item.text)
    assert correction is not None
    return item, correction


async def _untouched(session: AsyncSession) -> None:
    assert await session.scalar(select(models.Listing.price_amount)) == Decimal(23_500_000)
    events = select(func.count()).select_from(models.ListingCleanupEvent)
    assert await session.scalar(events) == 0


async def test_a_repost_during_the_write_cancels_it_and_still_reaches_the_monitor(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    item, correction = await _read(db_session)
    reposted = NOW - timedelta(hours=1)
    async with AsyncSession(db_engine) as writer:
        # Перепост уже держит строку, но ещё не зафиксирован: правка встаёт за ним.
        await db_session.execute(update(models.Listing).values(posted_at=reposted))
        correcting = asyncio.create_task(
            PriceCorrectionRepository(writer).correct(
                item, correction.patch, correction.role, min_age=DAY
            )
        )
        await asyncio.sleep(0.3)
        assert not correcting.done()
        await db_session.commit()
        assert await correcting is False
        await writer.commit()

    await _untouched(db_session)
    watch = DueWatch(
        id=1,
        tg_chat_id=7,
        filters=WatchFilters.model_validate({"category": "motorbike"}),
        created_at=NOW - timedelta(hours=2),
        after_id=0,
    )
    found = await CatalogWatchRepository(db_session).next_listing(
        watch, cities=["nha_trang"], models=[]
    )
    assert found is not None and (found.id, found.posted_at) == (item.listing.id, reposted)


@pytest.mark.parametrize("changed", [{"is_active": False}, {"source": "archive"}])
async def test_a_hidden_or_moved_card_is_not_corrected(
    db_session: AsyncSession, changed: dict[str, Any]
) -> None:
    item, correction = await _read(db_session)
    await db_session.execute(update(models.Listing).values(**changed))
    repo = PriceCorrectionRepository(db_session)
    assert not await repo.correct(item, correction.patch, correction.role, min_age=DAY)
    await _untouched(db_session)


async def test_the_write_itself_refuses_a_fresh_card(db_session: AsyncSession) -> None:
    item, correction = await _read(db_session)
    repo = PriceCorrectionRepository(db_session)
    older = timedelta(hours=73)
    assert not await repo.correct(item, correction.patch, correction.role, min_age=older)
    await _untouched(db_session)
