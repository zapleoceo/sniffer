"""Правка накопленных цен: что считается чужой суммой, сухой прогон и коды возврата."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

import sniffer.worker.price_roles as command
from sniffer.domain.listing_patch import ListingWithText
from sniffer.domain.records import Listing
from sniffer.pipeline.correct_price import Correction, correct_price
from tests.test_price_roles import CBR300

NOW = datetime(2026, 12, 24, 9, tzinfo=UTC)


def card(price: int | None, *, number: int = 1, hours: int = 72, **extra: Any) -> Listing:
    fields: dict[str, Any] = {
        "id": number,
        "raw_message_id": number,
        "deal_type": "sell",
        "category": "motorbike",
        "city": "nha_trang",
        "title": "Honda CBR300R",
        "summary": "",
        "tg_link": f"https://t.me/a_group/{number}",
        "posted_at": NOW - timedelta(hours=hours),
        "price_amount": Decimal(price) if price is not None else None,
        "price_currency": "VND" if price is not None else None,
        "price_period": "once" if price is not None else None,
        "attributes": {},
    }
    return Listing(**(fields | extra))


def test_a_spend_in_the_price_column_becomes_the_proven_price() -> None:
    stored = card(23_500_000, attributes={"price_up_to": 59_000_000, "brand": "honda"})
    found = correct_price(stored, CBR300)
    assert found is not None and found.role == "spend"
    fixed = found.patch.applied_to(stored)
    assert fixed.price_amount == Decimal(59_000_000)
    assert fixed.attributes == {"brand": "honda"}
    assert correct_price(fixed, CBR300) is None, "повтор ничего не меняет"


def test_without_a_proven_price_it_becomes_unknown() -> None:
    text = "Honda Vision, вложил 6 млн донг в запчасти, пишите"
    found = correct_price(card(6_000_000), text)
    assert found is not None
    fixed = found.patch.applied_to(card(6_000_000))
    assert (fixed.price_amount, fixed.price_currency, fixed.price_period) == (None, None, None)


@pytest.mark.parametrize(
    ("price", "text"),
    [
        (18_000_000, "Honda Vision. Вложено в ремонт 5 млн, цена 18 млн"),  # цена верна
        (5_000_000, "Honda Vision, ремонт 5 млн вложено. Цена 5 млн"),  # сумма названа и ценой
        (17_000_000, "Honda Vision. Вложено в ремонт 5 млн, цена 18 млн"),  # цена с репоста
        (None, "Honda Vision, вложил 6 млн донг в запчасти"),  # и так неизвестна
    ],
)
def test_a_price_the_text_does_not_disprove_is_left_alone(price: int | None, text: str) -> None:
    assert correct_price(card(price), text) is None


def run(report: command.Report, rows: list[ListingWithText]) -> list[int | None]:
    written: list[int | None] = []

    async def page(after_id: int) -> list[ListingWithText]:
        return [row for row in rows if (row.listing.id or 0) > after_id][:2]

    async def write(listing: Listing, correction: Correction) -> bool:
        written.append(listing.id)
        return True

    asyncio.run(command.run(report, now=NOW, page=page, write=write))
    return written


def rows() -> list[ListingWithText]:
    return [
        ListingWithText(card(23_500_000, number=1), CBR300),
        ListingWithText(card(23_500_000, number=2, hours=1), CBR300),
        ListingWithText(card(59_000_000, number=3), CBR300),
        ListingWithText(card(23_500_000, number=4), None),
    ]


def test_the_default_run_writes_nothing_and_reports() -> None:
    report = command.Report()
    assert run(report, rows()) == []
    body = json.loads(report.render())
    assert body["mode"] == "dry-run"
    assert body["counts"] == {
        "checked": 4,
        "no_text": 1,
        "to_correct": 1,
        "to_price": 1,
        "too_fresh": 1,
    }
    (sample,) = body["samples"]
    assert (sample["listing_id"], sample["role"]) == (1, "spend")
    assert (sample["before"], sample["after"]) == ("23500000", "59000000")


def test_apply_writes_only_old_disproved_cards() -> None:
    report = command.Report(apply=True)
    assert run(report, rows()) == [1]
    assert report.counts["written"] == 1


def test_writing_needs_the_explicit_flag() -> None:
    assert command.parse([]).apply is False
    assert command.parse(["--apply"]).apply is True
    for bad in (["--app"], ["--samples", "1001"]):
        with pytest.raises(SystemExit) as stop:
            command.main(bad)
        assert stop.value.code == command.EXIT_USAGE


class Boom(Exception):
    pass


@pytest.mark.parametrize(
    ("err", "code"),
    [
        (Boom(), command.EXIT_FAILURE),
        (BaseExceptionGroup("g", [Boom()]), command.EXIT_FAILURE),
        (KeyboardInterrupt(), command.EXIT_INTERRUPTED),
        (asyncio.CancelledError(), command.EXIT_INTERRUPTED),
    ],
)
def test_an_unknown_failure_is_a_documented_code(
    monkeypatch: pytest.MonkeyPatch, err: BaseException, code: int
) -> None:
    async def broken(*args: object, **kwargs: object) -> None:
        raise err

    monkeypatch.setattr(command, "run", broken)
    assert command.main([]) == code
