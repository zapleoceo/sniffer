"""Строгий двусторонний фильтр: один контракт у поиска, личной рассылки и слежения владельца.

Таблица границ прогоняется через публичный поиск и через отбор слежения: разойдись они хоть на
одной карточке, «от 110 до 350 кубов» значило бы в уведомлении не то же, что в поиске.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sniffer.db import models
from sniffer.db.repositories import ListingRepository, PassportRepository, UserRepository
from sniffer.db.repositories.public_catalog import PublicCatalogRepository
from sniffer.domain.catalog_watches import WatchFilters
from sniffer.domain.hard_filter import HardFilter
from sniffer.domain.passport import Budget, Category, Currency, Intent, Passport, PricePeriod
from sniffer.domain.public_catalog import Filters
from sniffer.domain.records import Listing
from sniffer.sources.base import RawItem
from sniffer.worker.chotot_sync import listing_from_ad

CITY = "nha_trang"
BIKES: dict[str, Any] = {
    "city": CITY,
    "category": "motorbike",
    "deal_type": "sell",
    "min_engine_cc": 110,
    "max_engine_cc": 350,
    "max_price_vnd": 30_000_000,
}
CASES: list[tuple[str, dict[str, Any], bool]] = [
    ("109 cc", {"cc": 109}, False),
    ("110 cc", {"cc": 110}, True),
    ("350 cc", {"cc": 350}, True),
    ("351 cc", {"cc": 351}, False),
    ("30m", {"price": 30_000_000}, True),
    ("30m + 1", {"price": 30_000_001}, False),
    ("engine unknown", {"cc": None}, False),
    ("engine unreadable", {"cc": "110-350"}, False),
    ("engine implausible", {"cc": 0}, False),
    ("price unknown", {"price": None, "currency": None}, False),
    ("dollars are not dong", {"price": 1_000, "currency": "USD"}, False),
    ("currency unknown", {"currency": None}, False),
    ("rent", {"deal_type": "rent_out"}, False),
    ("wanted", {"deal_type": "wanted"}, False),
    ("housing", {"category": "apartment"}, False),
    ("another city", {"city": "da_nang"}, False),
]


MANUAL = "con_tay"
GEAR = {"transmission": "manual"}
BODY_CASES: list[tuple[str, dict[str, Any], bool]] = [
    ("manual body", {"attributes": {"body_type": "con_tay"}}, True),
    # The gearbox is read from prose ("serviced by a mechanic"), so alone it proves nothing.
    ("manual gearbox only", {"attributes": {"transmission": "manual"}}, False),
    ("manual gearbox and named", {"title": "Honda Winner X", "attributes": GEAR}, True),
    ("naked in title", {"title": "Suzuki GN125"}, True),
    ("cruiser", {"attributes": {"brand": "honda", "model": "rebel"}}, True),
    ("sport, free-form model", {"attributes": {"model": "r15v2"}}, True),
    ("classic, free-form model", {"attributes": {"model": "gz125hs"}}, True),
    ("enduro", {"attributes": {"model": "djebel"}}, True),
    ("Hayate called manual", {"attributes": GEAR | {"model": "hayate"}}, False),
    ("Impulse called manual", {"title": "Suzuki Impulse 125", "attributes": GEAR}, False),
    ("glued NVX called manual", {"attributes": GEAR | {"model": "nvx155"}}, False),
    ("NVX sold as manual body", {"title": "NVX 155", "attributes": {"body_type": MANUAL}}, False),
    ("maxi scooter", {"cc": 350, "title": "Honda ADV 350"}, False),
    ("350 cc SH", {"cc": 350, "title": "Honda SH 350i", "attributes": GEAR}, False),
    ("Vespa", {"cc": 300, "attributes": {"model": "vespa"}}, False),
    ("two kinds in title", {"title": "Exciter 150 / Air Blade 125"}, False),
    ("just a bike", {"title": "Bán xe, motorbike, bike"}, False),
    ("Dream", {"title": "Honda Dream"}, False),
    ("Exciter", {"attributes": {"model": "exciter"}}, True),
    ("PG-1 stored as pg-1", {"cc": 125, "attributes": {"model": "pg-1"}}, True),
    ("PG-1 called scooter", {"attributes": {"model": "pg_1", "body_type": "tay_ga"}}, False),
    ("known naked", {"attributes": {"model": "fz"}}, True),
    ("PG-1", {"cc": 114, "attributes": {"model": "pg_1"}}, True),
    ("PG-1 over price", {"cc": 114, "price": 30_000_001, "attributes": {"model": "pg_1"}}, False),
    ("PG-1 missing engine", {"cc": None, "attributes": {"model": "pg_1"}}, False),
    ("scooter body", {"attributes": {"body_type": "tay_ga"}}, False),
    ("automatic gearbox", {"attributes": {"transmission": "automatic"}}, False),
    ("NVX", {"attributes": {"model": "nvx"}}, False),
    ("PCX", {"attributes": {"model": "pcx"}}, False),
    ("ADV", {"attributes": {"model": "adv"}}, False),
    ("Attila", {"attributes": {"model": "attila"}}, False),
    ("Wave", {"attributes": {"model": "wave"}}, False),
    ("Sirius", {"attributes": {"model": "sirius"}}, False),
    ("generic underbone", {"attributes": {"body_type": "xe_so"}}, False),
    ("PG-1 semi", {"cc": 114, "attributes": {"model": "pg_1", "transmission": "semi"}}, True),
    ("contradictory model", {"attributes": {"model": "nvx", "transmission": "manual"}}, False),
    ("contradictory body", {"attributes": {"body_type": "tay_ga", "model": "pg_1"}}, False),
    ("unknown type", {"attributes": {}}, False),
    ("malformed body", {"attributes": {"body_type": "other", "model": "fz"}}, False),
    ("electric", {"attributes": {"power": "electric", "body_type": "con_tay"}}, False),
    ("another city", {"city": "da_nang", "attributes": {"model": "fz"}}, False),
    ("rental", {"deal_type": "rent_out", "attributes": {"model": "fz"}}, False),
]
MOTORCYCLES = BIKES | {
    "motorbike_body_types": ["con_tay"],
    "motorbike_body_model_exceptions": ["pg_1"],
}


def _raw_motorcycle_offers(moment: datetime) -> list[Listing]:
    """Use raw marketplace input and the real ingestion mapper, not pre-filled attributes."""
    offers = [
        RawItem(
            source="chotot",
            external_id="901",
            url="https://www.chotot.com/901.htm",
            title="Yamaha PG-1",
            text="Xe đẹp, giấy tờ đầy đủ",
            price_vnd=29_500_000,
            posted_at=moment,
            raw={"motorbiketype": 2},
        ),
        RawItem(
            source="chotot",
            external_id="902",
            url="https://www.chotot.com/902.htm",
            title="Yamaha NVX 155cc",
            text="Xe đẹp, giấy tờ đầy đủ",
            price_vnd=20_000_000,
            posted_at=moment,
            raw={"motorbiketype": 1},
        ),
    ]
    return [listing_from_ad(item, city=CITY, category=Category.MOTORBIKE) for item in offers]


def test_raw_offers_preserve_pg1_inferred_engine_and_scooter_type() -> None:
    pg1, scooter = _raw_motorcycle_offers(datetime.now(UTC))
    assert pg1.attributes["model"] == "pg_1"
    assert pg1.attributes["engine_cc"] == 114
    assert pg1.attributes["transmission"] == "semi"
    assert scooter.attributes["model"] == "nvx"
    assert scooter.attributes["engine_cc"] == 155
    assert scooter.attributes["body_type"] == "tay_ga"


async def test_raw_offers_ingest_and_match_strict_motorcycle_filter(
    db_session: AsyncSession,
) -> None:
    repo = ListingRepository(db_session)
    for listing in _raw_motorcycle_offers(datetime.now(UTC)):
        assert await repo.upsert_external(listing)
    rows = (await db_session.execute(select(models.Listing.id, models.Listing.external_id))).all()
    ids = {row.external_id: row.id for row in rows}
    assert set(ids) == {"901", "902"}
    spec = Filters.model_validate(MOTORCYCLES)
    assert await repo.strictly_matching(list(ids.values()), spec, model_slugs=()) == {ids["901"]}
    assert await _found(db_session, spec) == {ids["901"]}


async def test_non_scooter_filter_in_catalog_and_existing_monitor(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sniffer.worker import monitor as module

    monkeypatch.setattr(module, "session_scope", lambda: _borrowed(db_session))
    now = datetime.now(UTC).replace(microsecond=0)
    strict = await _monitor(db_session, 7003, {"strict": MOTORCYCLES})
    await db_session.commit()
    cards = {
        name: _bike(600 + n, moment=now, **facts) for n, (name, facts, _) in enumerate(BODY_CASES)
    }
    db_session.add_all(cards.values())
    await db_session.commit()
    expected = {cards[name].id for name, _, passes in BODY_CASES if passes}
    assert await _found(db_session, Filters.model_validate(MOTORCYCLES)) == expected
    agent = module.MonitorAgent()
    await agent.tick(now=now)
    assert await agent.tick(now=now) == 0
    queued = await db_session.scalars(
        select(models.Notification.listing_id).where(models.Notification.subscription_id == strict)
    )
    assert set(queued) == expected


@pytest.mark.parametrize("value", [[], ["scooter"], "con_tay"])
def test_invalid_body_types_fail_closed(value: object) -> None:
    with pytest.raises(ValueError):
        HardFilter.from_json({"strict": BIKES | {"motorbike_body_types": value}})


def test_body_filter_round_trips_without_changing_older_monitor() -> None:
    parsed = HardFilter.from_json({"strict": MOTORCYCLES})
    assert parsed is not None and parsed.to_json()["strict"] == MOTORCYCLES
    assert Filters.model_validate(BIKES).motorbike_body_types is None
    with pytest.raises(ValueError):
        Filters(category=Category.APARTMENT, motorbike_body_types=["con_tay"])
    with pytest.raises(ValueError):
        Filters(motorbike_body_model_exceptions=["pg_1"])


def _bike(number: int, *, moment: datetime | None = None, **facts: Any) -> models.Listing:
    fields: dict[str, Any] = {
        "cc": 150,
        "price": 20_000_000,
        "currency": "VND",
        "deal_type": "sell",
        "category": "motorbike",
        "city": CITY,
        "title": f"Bike {number}",
        "attributes": {},
    } | facts
    attributes = dict(fields["attributes"])
    if fields["cc"] is not None:
        attributes["engine_cc"] = fields["cc"]
    return models.Listing(
        source="chotot",
        external_id=str(number),
        tg_link=f"https://www.chotot.com/{number}.htm",
        deal_type=fields["deal_type"],
        category=fields["category"],
        city=fields["city"],
        title=fields["title"],
        summary="Synthetic test",
        price_amount=None if fields["price"] is None else Decimal(fields["price"]),
        price_currency=fields["currency"],
        price_period="once",
        attributes=attributes,
        posted_at=moment or datetime.now(UTC),
    )


async def _found(session: AsyncSession, spec: Filters) -> set[int]:
    repo = PublicCatalogRepository(session, cities={CITY, "da_nang"}, models=set())
    return {item.id for item in (await repo.page(spec, before_id=None, limit=50)).items}


async def test_search_and_monitor_agree_on_every_boundary(db_session: AsyncSession) -> None:
    cards = {name: _bike(100 + n, **facts) for n, (name, facts, _) in enumerate(CASES)}
    db_session.add_all(cards.values())
    await db_session.flush()
    spec = Filters.model_validate(BIKES)
    expected = {cards[name].id for name, _, passes in CASES if passes}

    ids = [card.id for card in cards.values()]
    monitored = await ListingRepository(db_session).strictly_matching(ids, spec, model_slugs=())

    assert monitored == expected
    assert await _found(db_session, spec) == expected


async def test_year_area_rooms_and_districts_are_two_sided(db_session: AsyncSession) -> None:
    def fact(number: int, **attributes: Any) -> models.Listing:
        return _bike(number, attributes=attributes)

    years = [fact(200 + n, year=year) for n, year in enumerate((2017, 2018, 2020, 2021))]
    areas = [fact(210 + n, area_m2=area) for n, area in enumerate((29.99, 30, 45.5, 50, 50.01))]
    rooms = [fact(220 + n, rooms=count) for n, count in enumerate((1, 2, 3, 4))]
    places = [_bike(230 + n) for n in range(3)]
    for card, district in zip(places, ("vinh_hai", "hon_xen", "phuoc_long"), strict=True):
        card.district = district
    db_session.add_all([*years, *areas, *rooms, *places])
    await db_session.flush()

    def ids(cards: list[models.Listing]) -> set[int]:
        return {card.id for card in cards}

    assert await _found(db_session, Filters(min_year=2018, max_year=2020)) == ids(years[1:3])
    assert await _found(db_session, Filters(min_area_m2=30, max_area_m2=50)) == ids(areas[1:4])
    assert await _found(db_session, Filters(min_rooms=2, max_rooms=3)) == ids(rooms[1:3])
    assert await _found(db_session, Filters(max_rooms=1)) == ids(rooms[:1])
    north = Filters(city=CITY, districts=["vinh_hai", "hon_xen"])
    assert await _found(db_session, north) == ids(places[:2])


@pytest.mark.parametrize("name", ["price_vnd", "engine_cc", "year", "area_m2", "rooms"])
def test_an_inverted_range_is_refused_by_both_contracts(name: str) -> None:
    low, high = (2020, 2019) if name == "year" else (9, 8)
    for contract in (Filters, WatchFilters):
        with pytest.raises(ValueError, match=f"min_{name} exceeds max_{name}"):
            contract.model_validate({f"min_{name}": low, f"max_{name}": high})


def test_search_and_watch_share_the_same_fields() -> None:
    assert set(WatchFilters.model_fields) == set(Filters.model_fields)


# ── фильтр на подписке ──────────────────────────────────────────────────────


def test_the_strict_key_round_trips_and_leaves_old_filters_untouched() -> None:
    old = {"require": ["balcony"], "districts": ["vinh_hoa"], "place_words": []}
    parsed = HardFilter.from_json(old)
    assert parsed is not None and parsed.strict is None and parsed.to_json() == old

    strict = HardFilter.from_json({"strict": BIKES})
    assert strict is not None and strict.strict == Filters.model_validate(BIKES)
    assert strict.to_json()["strict"] == BIKES
    assert HardFilter.from_json(strict.to_json()) == strict


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        [],
        {"min_engine": 110},
        {"min_engine_cc": 351, "max_engine_cc": 350},
        {"city": CITY, "source_reference_only": True},
    ],
)
def test_a_broken_strict_filter_is_an_error_not_a_free_pass(bad: object) -> None:
    with pytest.raises(ValueError):
        HardFilter.from_json({"strict": bad})


@asynccontextmanager
async def _borrowed(session: AsyncSession) -> AsyncIterator[AsyncSession]:
    yield session


async def _monitor(session: AsyncSession, tg_id: int, hard_filter: dict[str, Any] | None) -> int:
    """Слежение за байками, включённое сейчас: курсор стоит на последней карточке базы."""
    user = await UserRepository(session).get_or_create(tg_id)
    assert user.id is not None
    stored = await PassportRepository(session).save_new(
        user.id,
        Passport(
            intent=Intent.BUY,
            category=Category.MOTORBIKE,
            city=CITY,
            budget=Budget(max=30_000_000, currency=Currency.VND, period=PricePeriod.ONCE),
        ),
    )
    head = await ListingRepository(session).max_id()
    row = models.Subscription(
        user_id=user.id,
        passport_root=stored.id,
        hard_filter=hard_filter,
        since_listing_id=head,
        scan_listing_id=head,
        max_per_day=50,
    )
    session.add(row)
    await session.flush()
    return row.id


async def test_the_strict_monitor_sends_only_new_matches_and_each_once(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sniffer.worker import monitor as module

    monkeypatch.setattr(module, "session_scope", lambda: _borrowed(db_session))
    now = datetime.now(UTC).replace(microsecond=0)
    db_session.add(_bike(300, moment=now))
    await db_session.flush()
    strict = await _monitor(db_session, 7001, {"strict": BIKES})
    soft = await _monitor(db_session, 7002, None)
    await db_session.commit()
    agent = module.MonitorAgent()

    assert await agent.tick(now=now) == 0, "накопленное до включения не шлётся"

    cards = {name: _bike(400 + n, moment=now, **facts) for n, (name, facts, _) in enumerate(CASES)}
    db_session.add_all(cards.values())
    await db_session.commit()
    await agent.tick(now=now)
    assert await agent.tick(now=now) == 0, "второй проход ничего не повторяет"

    async def queued(subscription: int) -> set[int]:
        found = await db_session.scalars(
            select(models.Notification.listing_id).where(
                models.Notification.subscription_id == subscription
            )
        )
        return set(found)

    assert await queued(strict) == {cards[name].id for name, _, passes in CASES if passes}
    # Прежнее слежение без фильтра по-прежнему мягкое: неизвестный объём и малый объём проходят.
    assert {cards[name].id for name in ("109 cc", "351 cc", "engine unknown")} <= await queued(soft)
