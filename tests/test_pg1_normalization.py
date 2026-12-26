"""Regression for legacy PG-1 board facts, strict search and cursor/dedup preservation."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from sniffer.db import models
from sniffer.db.models.catalog_watches import catalog_watch_delivered
from sniffer.db.repositories import ListingRepository, PassportRepository, UserRepository
from sniffer.db.repositories.catalog_watches import CatalogWatchRepository, DueWatch
from sniffer.db.repositories.corrected_publication import CORRECTED_POSTED_AT, PG1_CORRECTED
from sniffer.db.repositories.delivery import DeliveryRepository
from sniffer.db.repositories.listing_enrichment import ListingEnrichmentRepository
from sniffer.db.repositories.public_catalog import PublicCatalogRepository
from sniffer.domain.catalog_watches import WatchFilters
from sniffer.domain.listing_patch import ListingPatch
from sniffer.domain.motorbike_models import MODEL_SLUGS
from sniffer.domain.passport import Budget, Category, Currency, Intent, Passport, PricePeriod
from sniffer.domain.pg1_facts import SPEC_SOURCE, TEXT_SOURCE, TITLE_SOURCE, pg1_patch
from sniffer.domain.public_catalog import Filters
from sniffer.domain.records import Listing
from sniffer.matching.rules import filter_for
from sniffer.sources.base import RawItem
from sniffer.worker import monitor, normalize_pg1
from sniffer.worker.chotot_sync import listing_from_ad

CITY = "nha_trang"
FILTER = {
    "city": CITY,
    "category": "motorbike",
    "deal_type": "sell",
    "max_price_vnd": 30_000_000,
    "min_engine_cc": 110,
    "max_engine_cc": 350,
    "motorbike_body_types": ["con_tay"],
    "motorbike_body_model_exceptions": ["pg_1"],
}


def _card(
    title: str = "Yamaha PG-1 màu vàng",
    *,
    attributes: dict[str, Any] | None = None,
    summary: str = "Xe chính chủ, giấy tờ đầy đủ",
    number: int = 9101,
) -> Listing:
    # Synthetic source title/ids; no real customer's or seller's data.
    return Listing(
        raw_message_id=None,
        source="chotot",
        external_id=str(number),
        id=number,
        category="motorbike",
        deal_type="sell",
        city=CITY,
        title=title,
        summary=summary,
        tg_link=f"https://www.chotot.com/{number}.htm",
        posted_at=datetime.now(UTC),
        price_amount=Decimal(29_500_000),
        price_currency="VND",
        price_period="once",
        attributes=attributes
        if attributes is not None
        else {"brand": "yamaha", "transmission": "semi"},
    )


# Public product facts independently verified on the seller listing; no seller identity,
# contact information, or media. Synthetic IDs are used for every database test.
TARGET_TITLE = "Yamaha PG-1 2026 1.100 km màu Vàng"
TARGET_SUMMARY = (
    "Bán Yamaha PG-1 màu vàng tại Nha Trang. Đời 2026, odo 1100 km, xe gần như mới. "
    "Đã lắp baga, đèn trợ sáng, pô; thay dầu 500 km, còn bảo hành, có thể chạy thử."
)
ADVERSARIAL_TITLES = [
    "Cần bán pô Yamaha PG-1",
    "Phuộc sau Yamaha PG-1",
    "Mâm Yamaha PG-1",
    "Kính chắn gió Yamaha PG-1",
    "Đèn trợ sáng Yamaha PG-1",
    "Bộ ốp Yamaha PG-1",
    "Cặp gương Yamaha PG-1",
    "Thanh lý yên Yamaha PG-1",
    "Yamaha PG-1 pô độ",
    "Yamaha PG-1 запчасти",
    "Xe giống Yamaha PG-1",
    "Tìm mua Yamaha PG-1",
    "Yamaha PG-1 2026 bộ lạ mới",
]


def test_confirmed_real_offer_shape_with_accessories_in_description_stays_matchable() -> None:
    card = _card(
        TARGET_TITLE, summary=TARGET_SUMMARY, attributes={"brand": "yamaha", "transmission": "semi"}
    )
    fixed = pg1_patch(card).applied_to(card)
    assert (fixed.attributes["model"], fixed.attributes["engine_cc"]) == ("pg_1", 114)
    assert (
        fixed.attributes["model_source"] == TITLE_SOURCE
        and fixed.attributes["engine_cc_source"] == SPEC_SOURCE
    )
    assert pg1_patch(fixed).is_empty
    raw = RawItem(
        source="chotot",
        external_id="1",
        url="https://www.chotot.com/1.htm",
        title=TARGET_TITLE,
        text=TARGET_SUMMARY,
        price_vnd=29_500_000,
        posted_at=datetime.now(UTC),
        raw={"motorbiketype": 2},
    )
    ingested = listing_from_ad(raw, city=CITY, category=Category.MOTORBIKE)
    assert (ingested.attributes["model"], ingested.attributes["engine_cc"]) == ("pg_1", 114)


@pytest.mark.parametrize(
    "title",
    [
        "Yamaha PG-1 2024 như mới",
        "Yamaha PG-1 màu xám 2024",
        "Xe Yamaha PG-1 đẹp",
        "Cần bán xe PG-1 nâu",
        "Yamaha PG-1 nâu 2024 odo 5000km",
        "Yamaha PG-1 2024 chính chủ Nha Trang",
        "Yamaha PG-1 2024 28tr",
        "PG-1 2025 bstp",
    ],
)
def test_ordinary_titles_with_explicit_whole_bike_summary(title: str) -> None:
    summary = "Cần bán xe Yamaha PG-1 đời 2024, odo 3.000km, giấy tờ đầy đủ"
    card = _card(title, summary=summary, attributes={})
    fixed = pg1_patch(card).applied_to(card)
    assert fixed.attributes["model"] == "pg_1"
    assert fixed.attributes["engine_cc"] == 114
    assert pg1_patch(fixed).is_empty
    raw = RawItem(
        source="chotot",
        external_id="1",
        url="https://www.chotot.com/1.htm",
        title=title,
        text=summary,
        price_vnd=28_000_000,
        posted_at=datetime.now(UTC),
        raw={"motorbiketype": 2},
    )
    ingested = listing_from_ad(raw, city=CITY, category=Category.MOTORBIKE)
    assert ingested.attributes["model"] == "pg_1"
    assert ingested.attributes["engine_cc"] == 114


@pytest.mark.parametrize(
    ("title", "summary", "expected"),
    [
        ("Bán xe Yamaha PG-1 2024", "Phân khối: 113.7", 114),
        ("Yamaha PG-1 chính chủ", "Xe đời 2024 phân khối 114", 114),
        ("Bán xe Yamaha PG-1 2025", "Phân khối 150 độ", 150),
        ("Bán xe Yamaha PG-1 2025", "CC: 114", 114),
        ("Bán xe Yamaha PG-1 2025", "CC: 150.", 150),
        ("Bán xe Yamaha PG-1 2025", "phân khối: 2024", None),
        ("Bán xe Yamaha PG-1 2025", "Xe đời 2024 phân khối", None),
        ("Bán xe Yamaha PG-1 2025", "phan khoi: 150", 150),
        ("Bán xe Yamaha PG-1 2025", "Xe đời 2024 phan khoi 150", 150),
        ("Bán xe Yamaha PG-1 2025", "Phân khối: 110-150", None),
        ("Bán xe Yamaha PG-1 2025", "125cc / 150cc", None),
        ("Bán xe Yamaha PG-1 2025", "125 cc 150 cc", None),
    ],
)
def test_cc_label_owns_value_and_never_consumes_production_year(
    title: str, summary: str, expected: int | None
) -> None:
    card = _card(title, summary=summary)
    fixed = pg1_patch(card).applied_to(card)
    assert fixed.attributes["model"] == "pg_1"
    assert fixed.attributes.get("engine_cc") == expected
    if expected is not None:
        assert fixed.attributes["engine_cc_source"] == TEXT_SOURCE
    assert pg1_patch(fixed).is_empty
    raw = RawItem(
        source="chotot",
        external_id="1",
        url="https://www.chotot.com/1.htm",
        title=title,
        text=summary,
        price_vnd=28_000_000,
        posted_at=datetime.now(UTC),
        raw={"motorbiketype": 2},
    )
    ingested = listing_from_ad(raw, city=CITY, category=Category.MOTORBIKE)
    assert ingested.attributes["model"] == "pg_1"
    assert ingested.attributes.get("engine_cc") == expected


@pytest.mark.parametrize(
    "summary",
    [
        "Chỉ bán pô, không bán xe",
        "Cho thuê, xe chính chủ, giấy tờ đầy đủ",
        "Xe chính chủ, giấy tờ đầy đủ. Chỉ bán pô",
    ],
)
def test_contradictory_sale_intent_overrides_positive_title(summary: str) -> None:
    card = _card(TARGET_TITLE, summary=summary)
    assert pg1_patch(card).is_empty
    raw = RawItem(
        source="chotot",
        external_id="1",
        url="https://www.chotot.com/1.htm",
        title=TARGET_TITLE,
        text=summary,
        price_vnd=28_000_000,
        posted_at=datetime.now(UTC),
        raw={"motorbiketype": 2},
    )
    row = listing_from_ad(raw, city=CITY, category=Category.MOTORBIKE)
    assert row.attributes.get("model") != "pg_1"
    assert row.attributes.get("engine_cc_source") != SPEC_SOURCE


# Chợ Tốt public seller-title shapes, with synthetic summaries paraphrasing vehicle facts.
# URLs: .../136135344.htm, .../136396964.htm, .../136365553.htm, .../136071978.htm.
@pytest.mark.parametrize(
    ("title", "summary"),
    [
        (
            "Yamaha PG-1 Nâu Cát Xe Đẹp Chính Chủ BSTP Máy Zin",
            "Yamaha PG1 nâu cát, chính chủ, odo 16000 km.",
        ),
        (
            "Yamaha PG-1 2023 16.000km màu Be",
            "Yamaha PG1 2023, giấy tờ đầy đủ, odo 16.000km.",
        ),
        (
            "Yamaha PG-1 2024 900 km Xanh xám",
            "Xe Yamaha PG1 2024, đã đi 900 km.",
        ),
        ("PG1 2025 odo 8k xe như mới", "PG1 2025 chính chủ, xe đẹp, giá 28tr5."),
    ],
)
def test_public_seller_title_shapes(title: str, summary: str) -> None:
    fixed = pg1_patch(_card(title, summary=summary)).attributes
    assert fixed["model"] == "pg_1" and fixed["engine_cc"] == 114


@pytest.mark.parametrize("title", ADVERSARIAL_TITLES)
def test_adversarial_part_or_wanted_title_does_not_derive_facts(title: str) -> None:
    # A model-like description/registration claim must not rescue a non-whole-bike subject.
    card = _card(
        title, summary=TARGET_SUMMARY, attributes={"brand": "yamaha", "transmission": "semi"}
    )
    assert pg1_patch(card).is_empty
    raw = RawItem(
        source="chotot",
        external_id="1",
        url="https://www.chotot.com/1.htm",
        title=title,
        text=TARGET_SUMMARY,
        price_vnd=29_500_000,
        posted_at=datetime.now(UTC),
        raw={"motorbiketype": 2},
    )
    ingested = listing_from_ad(raw, city=CITY, category=Category.MOTORBIKE)
    assert ingested.attributes.get("model") != "pg_1"
    assert ingested.attributes.get("engine_cc_source") != SPEC_SOURCE


@pytest.mark.parametrize(
    "title", ["Yamaha PG-1", "Yamaha PG-1 màu vàng", "Yamaha PG-1 2026", "Yamaha PG-1 còn bảo hành"]
)
def test_bare_model_or_color_year_warranty_without_vehicle_proof_is_not_normalized(
    title: str,
) -> None:
    assert pg1_patch(_card(title, summary="Đẹp, giá tốt")).is_empty


@pytest.mark.parametrize("title", [TARGET_TITLE, "Yamaha PG-1 màu vàng"])
def test_wanted_description_cannot_supply_or_contradict_whole_bike_sale(title: str) -> None:
    wanted = "Tìm mua Yamaha PG-1. Xe chính chủ, giấy tờ đầy đủ, odo 1100 km."
    card = _card(title, summary=wanted, attributes={"brand": "yamaha", "transmission": "semi"})
    assert pg1_patch(card).is_empty
    raw = RawItem(
        source="chotot",
        external_id="1",
        url="https://www.chotot.com/1.htm",
        title=title,
        text=wanted,
        price_vnd=29_500_000,
        posted_at=datetime.now(UTC),
        raw={"motorbiketype": 2},
    )
    ingested = listing_from_ad(raw, city=CITY, category=Category.MOTORBIKE)
    assert ingested.attributes.get("model") != "pg_1"
    assert ingested.attributes.get("engine_cc_source") != SPEC_SOURCE


@pytest.mark.parametrize("stored", [None, "pg1", "pg-1", "pg_1", "PG 1", "pg", "yamaha_pg1"])
def test_legacy_title_and_alias_are_canonicalized_once(stored: str | None) -> None:
    card = _card(
        attributes={"brand": "yamaha", "model": stored, "engine_cc": None, "unknown_key": "keep"}
    )
    patch = pg1_patch(card)
    fixed = patch.applied_to(card)
    assert fixed.attributes == {
        **card.attributes,
        "model": "pg_1",
        "model_source": TITLE_SOURCE,
        "engine_cc": 114,
        "engine_cc_source": SPEC_SOURCE,
        "engine_cc_reported": "113.7",
    }
    assert replace(fixed, attributes=card.attributes) == card
    assert patch.columns == {} and not patch.remove
    assert pg1_patch(fixed).is_empty


@pytest.mark.parametrize(
    ("title", "attrs"),
    [
        ("Yamaha PG10 màu vàng", {"brand": "yamaha"}),
        ("Yamaha PG-10", {"brand": "yamaha"}),
        ("Bán xe đẹp", {"brand": "yamaha", "model": "pg_1"}),
        ("Yamaha NVX 155", {"brand": "yamaha", "model": "nvx"}),
        ("Honda CB250", {"brand": "honda", "engine_cc": 250, "body_type": "con_tay"}),
        ("Honda PG-1", {"brand": "honda"}),
        ("Yamaha PG-1 vs NVX", {"brand": "yamaha"}),
        ("Yamaha PG-1 / Sirius", {"brand": "yamaha"}),
        ("Phụ tùng cho Yamaha PG-1", {"brand": "yamaha"}),
        ("Phụ kiện Yamaha PG-1", {"brand": "yamaha"}),
        ("Yamaha PG-1 seat", {"brand": "yamaha"}),
        ("Yamaha PG-1", {"brand": "yamaha", "model": "nvx"}),
        ("Yamaha PG-1", {"brand": "yamaha", "body_type": "tay_ga"}),
        ("Yamaha PG-1", {"brand": "yamaha", "transmission": "automatic"}),
        ("Yamaha PG-1", {"brand": "yamaha", "power": "electric"}),
    ],
)
def test_no_inference_from_generic_or_conflicting_evidence(
    title: str, attrs: dict[str, Any]
) -> None:
    assert pg1_patch(_card(title, attributes=attrs)).is_empty


def test_placeholder_unknown_is_missing_only_for_confirmed_exact_model() -> None:
    item = _card(attributes={"brand": "unknown", "model": "unknown", "engine_cc": "unknown"})
    fixed = pg1_patch(item).applied_to(item)
    assert fixed.attributes["model"] == "pg_1" and fixed.attributes["engine_cc"] == 114
    assert pg1_patch(replace(item, title="Bán xe đẹp")).is_empty


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (125, 125),
        (113.7, 114),
        ("125.5", 126),
        ("113,7", 114),
        ("110-350", "110-350"),
        (False, False),
    ],
)
def test_measured_engine_is_not_overwritten_with_factory_spec(raw: Any, expected: Any) -> None:
    card = _card(attributes={"brand": "yamaha", "engine_cc": raw})
    normalized = pg1_patch(card).applied_to(card)
    assert normalized.attributes["engine_cc"] == expected
    assert normalized.attributes.get("engine_cc_source") != SPEC_SOURCE
    if raw in (113.7, "125.5", "113,7"):
        assert normalized.attributes["engine_cc_reported"] == str(raw).replace(",", ".")
    assert pg1_patch(normalized).is_empty


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Máy 113.7 cc", 114),
        ("125.5cc", 126),
        ("250cc", 250),
        ("110-125cc", None),
        ("125cc / 150cc", None),
        ("150 phân khối", 150),
        ("113,7 phân khối", 114),
        ("110-150 phân khối", None),
    ],
)
def test_explicit_seller_cc_is_normalized_and_ambiguity_stays_unknown(
    text: str, expected: int | None
) -> None:
    card = _card("Xe Yamaha PG-1", summary=text)
    fixed = pg1_patch(card).applied_to(card)
    assert fixed.attributes.get("engine_cc") == expected
    if expected is not None:
        assert fixed.attributes["engine_cc_source"] == TEXT_SOURCE
    assert pg1_patch(fixed).is_empty


@pytest.mark.parametrize(
    "title", ["Yamaha PG-1 màu vàng", "Yamaha PG1 màu vàng", "Yamaha PG‑1 màu vàng"]
)
def test_new_raw_offer_uses_same_grounded_normalizer(title: str) -> None:
    item = RawItem(
        source="chotot",
        external_id="1",
        url="https://www.chotot.com/1.htm",
        title=title,
        text="Xe chính chủ, giấy tờ đầy đủ",
        price_vnd=29_500_000,
        posted_at=datetime.now(UTC),
        raw={"motorbiketype": 2},
    )
    row = listing_from_ad(item, city=CITY, category=Category.MOTORBIKE)
    assert row.attributes["model"] == "pg_1" and row.attributes["engine_cc"] == 114
    assert row.attributes["engine_cc_source"] == SPEC_SOURCE
    assert pg1_patch(row).is_empty


def test_incidental_pg1_in_description_does_not_infer_factory_displacement() -> None:
    item = RawItem(
        source="chotot",
        external_id="1",
        url="https://www.chotot.com/1.htm",
        title="Bán xe đẹp",
        text="So với Yamaha PG-1",
        price_vnd=29_500_000,
        posted_at=datetime.now(UTC),
        raw={},
    )
    row = listing_from_ad(item, city=CITY, category=Category.MOTORBIKE)
    assert row.attributes.get("engine_cc") is None
    assert row.attributes.get("model") != "pg_1"


class _Memory:
    def __init__(self) -> None:
        self.row = _card()
        self.commits = 0
        self.writes = 0

    async def commit(self) -> None:
        self.commits += 1

    async def pg1_page(self, *, after_id: int, limit: int, listing_id: int | None) -> list[Listing]:
        assert self.row.id is not None
        return [self.row] if self.row.id > after_id and listing_id == self.row.id else []

    async def apply_pg1(self, row: Listing, patch: ListingPatch) -> bool:
        assert row == self.row
        self.row = patch.applied_to(row)
        self.writes += 1
        return True


async def test_cli_dry_run_then_apply_then_empty_repeat(monkeypatch: pytest.MonkeyPatch) -> None:
    memory = _Memory()

    @asynccontextmanager
    async def scope() -> AsyncIterator[_Memory]:
        yield memory

    monkeypatch.setattr(normalize_pg1, "session_scope", scope)
    monkeypatch.setattr(normalize_pg1, "ListingEnrichmentRepository", lambda session: memory)
    dry = await normalize_pg1.run(normalize_pg1._parse(["--listing-id", "9101"]))
    assert (dry.seen, dry.would_change, dry.changed, memory.commits, memory.writes) == (
        1,
        1,
        0,
        0,
        0,
    )
    assert dry.target_confirmed and dry.planned_model == "pg_1"
    assert dry.planned_engine_cc == 114 and dry.planned_engine_cc_source == SPEC_SOURCE
    applied = await normalize_pg1.run(normalize_pg1._parse(["--listing-id", "9101", "--apply"]))
    assert (applied.changed, memory.writes, memory.commits) == (1, 1, 1)
    repeated = await normalize_pg1.run(normalize_pg1._parse(["--listing-id", "9101", "--apply"]))
    assert repeated.would_change == repeated.changed == 0 and memory.writes == 1
    assert repeated.planned_engine_cc == 114 and repeated.planned_model == "pg_1"


async def test_legacy_catalog_and_monitor_keep_strict_filters_and_delivery_ledger(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    repo = ListingRepository(db_session)
    candidates = [
        _card(
            TARGET_TITLE,
            summary=TARGET_SUMMARY,
            attributes={
                "model": "pg-1",
                "engine_cc": None,
                "brand": "yamaha",
                "transmission": "semi",
            },
        ),
        _card(
            "Honda CB250",
            attributes={"model": "cb", "engine_cc": 250, "body_type": "con_tay"},
            number=9102,
        ),
        _card("Honda manual", attributes={"body_type": "con_tay"}, number=9103),
        _card(
            "Yamaha NVX 155",
            attributes={"model": "nvx", "engine_cc": 155, "body_type": "tay_ga"},
            number=9104,
        ),
    ]
    for row in candidates:
        assert await repo.upsert_external(row)
    for number, title in enumerate(ADVERSARIAL_TITLES, 9200):
        raw = RawItem(
            source="chotot",
            external_id=str(number),
            url=f"https://www.chotot.com/{number}.htm",
            title=title,
            text=TARGET_SUMMARY,
            price_vnd=29_500_000,
            posted_at=now,
            raw={"motorbiketype": 2},
        )
        assert await repo.upsert_external(
            listing_from_ad(raw, city=CITY, category=Category.MOTORBIKE)
        )
    stored = (await db_session.execute(select(models.Listing.id, models.Listing.external_id))).all()
    ids = {row.external_id: row.id for row in stored}
    pg1_id, cb_id = ids["9101"], ids["9102"]
    spec = Filters.model_validate(FILTER)
    assert await repo.strictly_matching(list(ids.values()), spec, model_slugs=MODEL_SLUGS) == {
        cb_id
    }
    catalog = PublicCatalogRepository(db_session, cities={CITY}, models=MODEL_SLUGS)
    no_cc = Filters.model_validate(
        {
            key: value
            for key, value in FILTER.items()
            if key not in ("min_engine_cc", "max_engine_cc")
        }
    )
    legacy = {row.id: row for row in (await catalog.page(no_cc, before_id=None, limit=50)).items}
    assert pg1_id in legacy and legacy[pg1_id].model is None and legacy[pg1_id].engine_cc is None

    user = await UserRepository(db_session).get_or_create(881_123)
    assert user.id is not None
    passport = await PassportRepository(db_session).save_new(
        user.id,
        Passport(
            intent=Intent.BUY,
            category=Category.MOTORBIKE,
            city=CITY,
            budget=Budget(max=30_000_000, currency=Currency.VND, period=PricePeriod.ONCE),
        ),
    )
    head = await repo.max_id()
    subscription = models.Subscription(
        user_id=user.id,
        passport_root=passport.root,
        hard_filter={"strict": FILTER},
        since_listing_id=head,
        scan_listing_id=head,
        max_per_day=50,
    )
    db_session.add(subscription)
    await db_session.flush()
    delivered = models.Notification(
        subscription_id=subscription.id, listing_id=pg1_id, score=1.0, sent_at=now
    )
    db_session.add(delivered)
    await db_session.commit()

    enrichment = ListingEnrichmentRepository(db_session)
    rows = await enrichment.pg1_page(after_id=0, limit=200, listing_id=pg1_id)
    assert len(rows) == 1
    patch = pg1_patch(rows[0])
    assert await enrichment.apply_pg1(rows[0], patch)
    await db_session.commit()
    repeated = await enrichment.pg1_page(after_id=0, limit=200, listing_id=pg1_id)
    assert pg1_patch(repeated[0]).is_empty
    assert await repo.strictly_matching(list(ids.values()), spec, model_slugs=MODEL_SLUGS) == {
        pg1_id,
        cb_id,
    }
    found = {row.id: row for row in (await catalog.page(spec, before_id=None, limit=50)).items}
    assert set(found) == {pg1_id, cb_id}
    assert (found[pg1_id].model, found[pg1_id].engine_cc) == ("pg_1", 114)
    assert found[cb_id].engine_cc == 250

    @asynccontextmanager
    async def borrowed() -> AsyncIterator[AsyncSession]:
        yield db_session

    monkeypatch.setattr(monitor, "session_scope", borrowed)
    agent = monitor.MonitorAgent()
    assert await agent.tick(now=now) == 0
    assert await agent.tick(now=now) == 0
    await db_session.refresh(subscription)
    assert (subscription.since_listing_id, subscription.scan_listing_id) == (head, head)
    assert subscription.hard_filter == {"strict": FILTER}
    queued = (
        await db_session.scalars(
            select(models.Notification).where(
                models.Notification.subscription_id == subscription.id
            )
        )
    ).all()
    assert len(queued) == 1 and queued[0].id == delivered.id and queued[0].sent_at == now
    assert not (
        await db_session.scalars(
            select(models.Outbox).where(models.Outbox.subscription_id == subscription.id)
        )
    ).all()


async def test_pg1_corrected_publication_is_not_news_for_mcp_or_lagging_monitor(
    db_session: AsyncSession,
) -> None:
    now = datetime.now(UTC)
    repo = ListingRepository(db_session)
    old = replace(
        _card(
            TARGET_TITLE, summary=TARGET_SUMMARY, attributes={"brand": "yamaha", "model": "pg-1"}
        ),
        posted_at=now - timedelta(hours=2),
    )
    assert await repo.upsert_external(old)
    stored = await db_session.scalar(
        select(models.Listing.id).where(models.Listing.external_id == old.external_id)
    )
    assert stored is not None
    # Watch predates this publication and has not scanned it yet: unchanged ID alone is no guard.
    watch = DueWatch(
        id=1,
        tg_chat_id=881_124,
        filters=WatchFilters.model_validate(FILTER),
        created_at=now - timedelta(days=1),
        after_id=0,
    )
    watches = CatalogWatchRepository(db_session)
    assert await watches.next_listing(watch, cities={CITY}, models=MODEL_SLUGS) is None
    enrichment = ListingEnrichmentRepository(db_session)
    (row,) = await enrichment.pg1_page(after_id=0, limit=1, listing_id=stored)
    patch = pg1_patch(row)
    assert await enrichment.apply_pg1(row, patch)
    # Same stale version cannot write a second event; fresh repeat is already normalized.
    assert not await enrichment.apply_pg1(row, patch)
    await db_session.commit()
    (fresh,) = await enrichment.pg1_page(after_id=0, limit=1, listing_id=stored)
    assert pg1_patch(fresh).is_empty
    (event,) = (await db_session.scalars(select(models.ListingCleanupEvent))).all()
    assert event.action == PG1_CORRECTED and event.listing_id == stored
    assert event.before[CORRECTED_POSTED_AT] == row.posted_at.isoformat()

    # Public search gains the corrected offer, but a pending MCP delivery does not.
    catalog = PublicCatalogRepository(db_session, cities={CITY}, models=MODEL_SLUGS)
    found = (await catalog.page(Filters.model_validate(FILTER), before_id=None, limit=50)).items
    assert [listing.id for listing in found] == [stored]
    assert await watches.next_listing(watch, cities={CITY}, models=MODEL_SLUGS) is None
    assert await db_session.scalar(select(func.count()).select_from(catalog_watch_delivered)) == 0
    lagging = filter_for(
        Passport(intent=Intent.BUY, category=Category.MOTORBIKE, city=CITY), now=now
    )
    assert lagging is not None
    assert not await repo.match(lagging, after_id=0)
    # A candidate already read before the correction must still be refused at actual enqueue.
    user = await UserRepository(db_session).get_or_create(881_124)
    assert user.id is not None
    passport = await PassportRepository(db_session).save_new(
        user.id, Passport(intent=Intent.BUY, category=Category.MOTORBIKE, city=CITY)
    )
    subscription = models.Subscription(
        user_id=user.id,
        passport_root=passport.root,
        hard_filter={"strict": FILTER},
        since_listing_id=0,
        scan_listing_id=0,
    )
    db_session.add(subscription)
    await db_session.flush()
    assert not await DeliveryRepository(db_session).enqueue(
        subscription_id=subscription.id,
        user_id=user.id,
        listing_id=stored,
        score=1.0,
        payload={},
        now=now,
    )
    assert subscription.since_listing_id == subscription.scan_listing_id == 0
    assert subscription.hard_filter == {"strict": FILTER}
    assert await db_session.scalar(select(func.count()).select_from(models.Notification)) == 0
    assert await db_session.scalar(select(func.count()).select_from(models.Outbox)) == 0

    # A genuinely later publication is news again. No blanket suppression or fake receipts.
    await db_session.execute(
        update(models.Listing).where(models.Listing.id == stored).values(posted_at=now)
    )
    next_offer = await watches.next_listing(watch, cities={CITY}, models=MODEL_SLUGS)
    assert next_offer is not None and next_offer.id == stored
    assert [row.id for row in await repo.match(lagging, after_id=0)] == [stored]

    # Fresh ingest is not a correction, so no suppression event is created for it.
    raw = RawItem(
        source="chotot",
        external_id="9399",
        url="https://www.chotot.com/9399.htm",
        title=TARGET_TITLE,
        text=TARGET_SUMMARY,
        price_vnd=29_500_000,
        posted_at=now,
        raw={"motorbiketype": 2},
    )
    assert await repo.upsert_external(listing_from_ad(raw, city=CITY, category=Category.MOTORBIKE))
    new_watch = replace(watch, after_id=stored)
    fresh_offer = await watches.next_listing(new_watch, cities={CITY}, models=MODEL_SLUGS)
    assert fresh_offer is not None and fresh_offer.id != stored
    assert (
        await db_session.scalar(select(func.count()).select_from(models.ListingCleanupEvent)) == 1
    )
