"""Regression for legacy PG-1 board facts, strict search and cursor/dedup preservation."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sniffer.db import models
from sniffer.db.repositories import ListingRepository, PassportRepository, UserRepository
from sniffer.db.repositories.listing_enrichment import ListingEnrichmentRepository
from sniffer.db.repositories.public_catalog import PublicCatalogRepository
from sniffer.domain.listing_patch import ListingPatch
from sniffer.domain.motorbike_models import MODEL_SLUGS
from sniffer.domain.passport import Budget, Category, Currency, Intent, Passport, PricePeriod
from sniffer.domain.pg1_facts import SPEC_SOURCE, TEXT_SOURCE, TITLE_SOURCE, pg1_patch
from sniffer.domain.public_catalog import Filters
from sniffer.domain.records import Listing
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
    summary: str = "Xe đẹp",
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
    ],
)
def test_explicit_seller_cc_is_normalized_and_ambiguity_stays_unknown(
    text: str, expected: int | None
) -> None:
    card = _card(summary=text)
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
        text="Xe đẹp",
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
            attributes={
                "model": "pg-1",
                "engine_cc": None,
                "brand": "yamaha",
                "transmission": "semi",
            }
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
