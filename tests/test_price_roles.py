"""Роль суммы: цена предмета или чужие деньги (расход, новый, взнос, шлем…)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from sniffer.domain.listing_identity import identity_text
from sniffer.domain.price_facts import parse_prices, read_amounts
from sniffer.domain.prices import parse_price
from sniffer.pipeline.listing_price import price_columns

# Карточка 806414 (https://t.me/vietavito/206236), сокращено, без контактов.
CBR300 = """💰 23 500 000 ₫ + 59 000 000 ₫ = 82 500 000 ₫
🏍 Honda CBR300R · 📆 2015

🏍 Honda CBR300R 2015 · Repsol · Нячанг
Байк ухоженный: за последний год в обслуживание вложено ~23,5 млн ₫, все чеки сохранены.
💰 59 000 000 ₫"""

# (текст, роль суммы, цена продажи или None)
ROLES: list[tuple[str, str, int | None]] = [
    # расход на ремонт и обслуживание
    ("Honda Vision. Вложено в ремонт 5 млн, цена 18 млн", "spend", 18_000_000),
    ("Honda Vision, вложил более 6 млн донг в запчасти", "spend", None),
    ("Honda SH. Spent 12 million VND on repairs. Price: 60 million VND", "spend", 60_000_000),
    ("Xe SH đã đầu tư 12 triệu. Giá: 60 triệu", "spend", 60_000_000),
    # вещи к предмету
    ("Yamaha Nouvo, 9 200 000 VND\nЦена кофра: 2 000 000 VND", "accessory", 9_200_000),
    ("Honda Lead. Helmet costs 2 million VND", "accessory", None),
    ("Honda Lead. Mũ bảo hiểm trị giá 2 triệu. Giá: 15 triệu", "accessory", 15_000_000),
    # рассрочка
    ("Honda PCX. Первый взнос 10 млн. Цена: 45 млн", "instalment", 45_000_000),
    ("Honda PCX. Down payment: 10 million VND. Price: 45 million VND", "instalment", 45_000_000),
    ("Honda PCX trả trước 10 triệu", "instalment", None),
    # цена нового
    ("Honda Vision, новый стоит 35 млн, продаю за 20 млн", "new_price", 20_000_000),
    ("Honda Vision, bought for 35 million VND", "new_price", None),
    ("Honda Vision, giá xe mới 35 triệu. Giá: 20 triệu", "new_price", 20_000_000),
    # прежняя цена
    ("Yamaha Exciter. Цена снижена с 15.9 млн до 14 млн", "old_price", 14_000_000),
    ("Yamaha Exciter. Old price 16 million VND, now 14 million VND", "old_price", 14_000_000),
    ("Yamaha Exciter. Giá cũ 16 triệu, còn 14 triệu", "old_price", 14_000_000),
    # на сколько снизили
    ("Yamaha NVX. Reduced by 2 million VND. Price: 30 million VND", "discount", 30_000_000),
]


@pytest.mark.parametrize(("text", "role", "price"), ROLES)
def test_an_amount_with_another_role_is_not_the_price(
    text: str, role: str, price: int | None
) -> None:
    assert role in {fact.role for fact in read_amounts(text)}
    found = parse_price(text, category="motorbike", deal_type="sell")
    assert (found.amount if found else None) == price


@pytest.mark.parametrize(
    "text",
    [
        "Honda Vision. Залог 5 млн",
        "Honda Vision. Deposit: 5 million VND",
        "Honda Vision. Tiền cọc 5 triệu",
    ],
)
def test_a_deposit_alone_is_not_a_price(text: str) -> None:
    assert parse_price(text, category="motorbike", deal_type="sell") is None


@pytest.mark.parametrize(
    ("text", "amount", "currency"),
    [
        ("Honda Vision 23tr5", 23_500_000, "VND"),
        ("Honda Vision 23.5 triệu", 23_500_000, "VND"),
        ("Honda Vision, цена 23,5 млн", 23_500_000, "VND"),
        ("Honda Vision $900", 900, "USD"),
        ("Honda Vision, ремонт не нужен, отдам за 15 млн", 15_000_000, "VND"),
        ("Honda Vision с новым багажником 23 млн", 23_000_000, "VND"),
        ("Honda Vision и 2 шлема за 15 млн", 15_000_000, "VND"),
        ("Honda Lead, продаю за ту же цену что и брал: 4.8 млн", 4_800_000, "VND"),
    ],
)
def test_ordinary_ads_keep_their_price(text: str, amount: int, currency: str) -> None:
    found = parse_price(text, category="motorbike", deal_type="sell")
    assert found is not None and (found.amount, found.currency) == (amount, currency)


@pytest.mark.parametrize(
    ("text", "amount"),
    [
        ("Студия после ремонта 12 млн/мес", 12_000_000),
        ("Long-term lease: 15,800,000 VND / month", 15_800_000),
        ("Квартира, цена 9 млн в месяц, депозит 9 млн", 9_000_000),
    ],
)
def test_rent_keeps_its_price(text: str, amount: int) -> None:
    found = parse_price(text, category="apartment", deal_type="rent_out")
    assert found is not None and found.amount == amount


def test_the_public_example_costs_59_million() -> None:
    found = parse_price(CBR300, category="motorbike", deal_type="sell")
    columns = price_columns(found, "sell")
    assert columns.amount == Decimal(59_000_000)
    assert "price_up_to" not in columns.attributes


def test_a_bot_header_echoing_a_spend_proves_nothing() -> None:
    text = "💰 23 500 000 ₫\n🏍 Honda CBR300R\n\nВ обслуживание вложено 23,5 млн ₫, пишите"
    assert parse_prices(text) == []
    assert {fact.role for fact in read_amounts(text)} == {"bot_echo", "spend"}


def test_a_plain_bot_header_is_still_a_price() -> None:
    found = parse_price("💰 23 500 000 ₫\n🏍 Honda CBR", category="motorbike", deal_type="sell")
    assert found is not None and found.amount == 23_500_000


def test_the_identity_of_a_post_still_ignores_every_amount() -> None:
    """Репост с другой суммой расхода — то же объявление, как и до ролей."""
    text = "Honda Vision, вложено в ремонт {} млн, цена {} млн"
    assert identity_text(text.format(5, 18)) == identity_text(text.format(6, 17))
