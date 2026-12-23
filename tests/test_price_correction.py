"""Правка накопленных цен: что считается чужой суммой, сухой прогон и коды возврата."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

import sniffer.worker.price_roles as command
from sniffer.domain import price_roles as roles
from sniffer.domain.listing_patch import ListingWithText
from sniffer.domain.records import Listing
from sniffer.pipeline.correct_price import (
    MISSING,
    OUT_OF_BOUNDS,
    Correction,
    approval,
    correct_price,
)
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


class Base:
    """Карточки в памяти: чтение как у репозитория, запись меняет строку."""

    def __init__(self) -> None:
        self.items = {
            1: ListingWithText(card(23_500_000, number=1), CBR300),
            2: ListingWithText(card(23_500_000, number=2, hours=1), CBR300),
            3: ListingWithText(card(59_000_000, number=3), CBR300),
            4: ListingWithText(card(23_500_000, number=4), None),
            5: ListingWithText(card(23_500_000, number=5), CBR300),
        }
        self.written: list[int] = []

    async def page(self, after_id: int) -> list[ListingWithText]:
        return [item for number, item in self.items.items() if number > after_id][:2]

    async def one(self, listing_id: int) -> ListingWithText | None:
        return self.items.get(listing_id)

    async def write(self, item: ListingWithText, correction: Correction) -> bool:
        assert item.listing.id is not None
        self.written.append(item.listing.id)
        fixed = correction.patch.applied_to(item.listing)
        self.items[item.listing.id] = ListingWithText(fixed, item.text)
        return True

    def dry_run(self) -> command.Report:
        report = command.Report()
        asyncio.run(command.dry_run(report, now=NOW, page=self.page))
        return report

    def apply(self, *approved: str) -> dict[int, str]:
        report = command.Report(mode="apply")
        asyncio.run(command.apply(report, approved, now=NOW, one=self.one, write=self.write))
        return {row["listing_id"]: row["status"] for row in report.rows}

    def approvals(self) -> dict[int, str]:
        return {row["listing_id"]: row["approve"] for row in self.dry_run().rows}


def test_the_dry_run_prints_every_change_and_writes_nothing() -> None:
    base = Base()
    head, *rows = [json.loads(line) for line in base.dry_run().render().splitlines()]
    assert base.written == []
    assert head == {
        "mode": "dry-run",
        "counts": {"checked": 5, "no_text": 1, "to_correct": 2, "too_fresh": 1},
    }
    assert [(row["listing_id"], row["status"]) for row in rows] == [
        (1, "to_correct"),
        (2, "too_fresh"),
        (5, "to_correct"),
    ]
    assert (rows[0]["before"], rows[0]["after"]) == ("23500000", "59000000")
    assert rows[0]["reason"] == "потрачено на ремонт и обслуживание"


def test_only_the_named_cards_are_written_and_a_repeat_changes_nothing() -> None:
    base = Base()
    approved = base.approvals()
    assert base.apply(approved[1]) == {1: "written"}
    assert base.written == [1], "карточку 5 никто не называл"
    assert base.apply(approved[1]) == {1: "nothing_to_correct"}
    assert base.written == [1]


def test_a_card_changed_since_the_dry_run_is_skipped_and_reported() -> None:
    base = Base()
    approved = base.approvals()
    base.items[1] = ListingWithText(base.items[1].listing, f"{CBR300}\nторг")
    priced = replace(base.items[5].listing, attributes={"price_up_to": 59_000_000})
    base.items[5] = ListingWithText(priced, CBR300)
    assert base.apply(approved[1], approved[5]) == {1: "changed", 5: "changed"}
    assert base.written == []


def test_fresh_and_missing_cards_are_reported_not_written() -> None:
    base = Base()
    fresh = base.approvals()[2]
    missing = "99:" + "a" * 12
    assert base.apply(fresh, missing) == {2: "too_fresh", 99: "not_found"}
    assert base.written == []


def test_the_approval_covers_the_price_and_the_text() -> None:
    stored = card(23_500_000)
    correction = correct_price(stored, CBR300)
    assert correction is not None
    same = approval(stored, CBR300, correction)
    assert same == approval(card(23_500_000), CBR300, correction)
    assert same != approval(card(24_000_000), CBR300, correction)
    assert same != approval(stored, CBR300 + " ", correction)
    reposted = replace(stored, posted_at=stored.posted_at + timedelta(seconds=1))
    for other in (reposted, replace(stored, source="archive"), replace(stored, is_active=False)):
        assert same != approval(other, CBR300, correction)


@pytest.mark.parametrize(
    "argv",
    [
        ["--apply"],
        ["--apply", "--ids", ""],
        ["--apply", "--ids", "1"],
        ["--apply", "--ids", "1:aaaaaaaaaaaa,1:bbbbbbbbbbbb"],
        ["--ids", "1:aaaaaaaaaaaa"],
        ["--app", "--ids", "1:aaaaaaaaaaaa"],
    ],
)
def test_nothing_runs_without_an_explicit_list(
    monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("команда не должна была начаться")

    monkeypatch.setattr(command, "apply", forbidden)
    monkeypatch.setattr(command, "dry_run", forbidden)
    with pytest.raises(SystemExit) as stop:
        command.main(argv)
    assert stop.value.code == command.EXIT_USAGE


def test_every_role_has_a_reason() -> None:
    names = {value for name, value in vars(roles).items() if name.isupper() and name[0] != "_"}
    expected = {value for value in names if isinstance(value, str)} | {MISSING, OUT_OF_BOUNDS}
    assert expected == set(command.REASONS)


SOLD = "Bán căn hộ 60m2 gần biển\nĐang cho thuê 8 triệu/tháng\n- Giá bán: 2,43 tỷ"


@pytest.mark.parametrize(("price", "reason"), [(None, MISSING), (8_000_000, OUT_OF_BOUNDS)])
def test_a_sale_without_a_possible_price_takes_the_proven_one(
    price: int | None, reason: str
) -> None:
    stored = card(price, category="apartment")
    found = correct_price(stored, SOLD)
    assert found is not None and (found.role, found.evidence) == (reason, "- Giá bán: 2,43 tỷ")
    fixed = found.patch.applied_to(stored)
    assert (fixed.price_amount, fixed.price_period) == (Decimal(2_430_000_000), "once")
    assert correct_price(fixed, SOLD) is None


@pytest.mark.parametrize(
    ("stored", "text"),
    [
        (card(None, category="apartment"), "Bán căn hộ, cho thuê được 8 triệu/tháng"),
        (card(8_000_000, category="apartment"), "Bán căn hộ, cho thuê được 8 triệu/tháng"),
        (card(2_500_000_000, category="apartment"), SOLD),  # обе в границах: выбор человека
        (card(None, category="apartment", deal_type="rent_out"), "Сдам студию, 8 млн в месяц"),
        # Несколько возможных цен: два дома, вилка, ранняя оплата, доллары с пересчётом.
        (card(None, category="house"), "Nhà 1 giá: 45 tỷ\nNhà 2 giá: 40 tỷ"),
        (card(8_000_000, category="apartment"), "Bán căn hộ, giá: 1,8–2 tỷ"),
        (card(None, category="house"), "Giá 12,43 tỷ thanh toán sớm\nGiá có vay 14,62 tỷ"),
        (card(None, category="apartment"), "Цена: 80 000 $\nпримерно 2,1 млрд VND"),
        (card(None, category="apartment"), "Bán căn hộ. Phí môi giới 100.000.000."),
    ],
)
def test_a_sale_without_proof_and_a_rent_are_left_alone(stored: Listing, text: str) -> None:
    assert correct_price(stored, text) is None


def test_the_report_shows_an_unknown_price_the_category_and_the_words() -> None:
    base = Base()
    base.items = {1: ListingWithText(card(None, category="apartment"), SOLD)}
    (row,) = base.dry_run().rows
    assert (row["before"], row["after"]) == ("неизвестно", "2430000000")
    assert (row["category"], row["evidence"]) == ("apartment", "- Giá bán: 2,43 tỷ")
    assert base.apply(row["approve"]) == {1: "written"}


def test_an_area_read_as_money_gives_way_to_the_real_rent() -> None:
    stored = card(32_200_000, category="apartment", deal_type="rent_out", price_period="month")
    found = correct_price(stored, "💰 32 200 000 ₫\n32 м², балкон\n1️⃣1️⃣⚪️5️⃣0️⃣0️⃣⚪️0️⃣0️⃣0️⃣")
    assert found is not None and found.role == roles.BOT_AREA
    assert found.patch.columns["price_amount"] == Decimal(11_500_000)


class Boom(Exception):
    pass


@pytest.mark.parametrize("step", ["dry_run", "apply"])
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
    monkeypatch: pytest.MonkeyPatch, step: str, err: BaseException, code: int
) -> None:
    async def broken(*args: object, **kwargs: object) -> None:
        raise err

    monkeypatch.setattr(command, step, broken)
    argv = [] if step == "dry_run" else ["--apply", "--ids", "1:" + "a" * 12]
    assert command.main(argv) == code
