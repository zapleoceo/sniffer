"""Цена цифрами-эмодзи и шапка бота-агрегатора: настоящую цену называет сам текст.

Живые случаи 24.12.2026 сокращены и пересказаны без телефонов, имён и ссылок.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from sniffer.domain import price_roles as roles
from sniffer.domain.prices import parse_price, price_hint
from sniffer.domain.records import Listing
from sniffer.domain.text_clean import clean_text
from sniffer.pipeline.correct_price import correct_price

CITY_VIEW = """💰 35 200 000 ₫⠀\u200b⠀
1️⃣➖🅱️🔠🔠🔠
🏢 УЮТНАЯ 1 BR С ВИДОМ НА ГОРОД
📅 Свободна с 12.12
▫️ 35 м², 1 спальня, своя стиралка, 3 эт., лифт
7️⃣⚪️0️⃣0️⃣0️⃣⚪️0️⃣0️⃣0️⃣(деп 1, контракт 3–6 мес)
▫️ Э/э 4.500 | Вода 100k/чел
#booking"""
PET_STUDIO = """💰 30 200 000 ₫
🏢 СТУДИЯ С БАЛКОНОМ (PET-FRIENDLY)
▫️ 30 м², 4 эт., лифт
9️⃣⚪️5️⃣0️⃣0️⃣⚪️0️⃣0️⃣0️⃣(деп 1, оплата за 1, контракт 3–6 мес)
▫️ Э/э 4.500 | Вода 150k/чел | Сервис 350k/мес"""
CENTRE = """💰 0 ₫/мес
📐 Площадь: 40 м², отдельная стиральная машина
💰 Аренда: 8️⃣⚪️0️⃣0️⃣0️⃣⚪️0️⃣0️⃣0️⃣ VND/месяц
Залог: 1 месяц, оплата: 1 месяц
Вода: 150.000 VND/человек"""
HOUSE = """💰 38 000 000 ₫
🛏 11 спален
Giảm mạnh 2 tỷ bán nhanh nhà 5 tầng - dòng tiền 38 triệu/tháng - 8,5 tỷ
- Diện tích sàn: 396,4m
- 20 phòng trọ cho thuê, thu nhập 38 triệu/ tháng
- Giá bán : 8 tỷ 500tr (giá cũ 10 tỷ 500 tr)"""

LIVE = [
    ("apartment", "rent_out", CITY_VIEW, 35_200_000, 7_000_000, roles.BOT_AREA),
    ("apartment", "rent_out", PET_STUDIO, 30_200_000, 9_500_000, roles.BOT_AREA),
    ("house", "sell", HOUSE, 38_000_000, 8_500_000_000, roles.INCOME),
]


def read(text: str, category: str = "apartment", deal: str = "rent_out") -> int | None:
    found = parse_price(text, category=category, deal_type=deal)
    return found.amount if found is not None else None


def card(amount: int, category: str, deal: str) -> Listing:
    return Listing(
        id=1,
        raw_message_id=1,
        category=category,
        deal_type=deal,
        city="Nha Trang",
        tg_link="https://t.me/example/1",
        posted_at=datetime(2026, 12, 1, tzinfo=UTC),
        title="t",
        summary="s",
        price_amount=Decimal(amount),
        price_currency="VND",
        price_period="month" if deal == "rent_out" else "once",
    )


@pytest.mark.parametrize(("category", "deal", "text", "stored", "price", "role"), LIVE)
def test_live_posts_and_their_stored_cards(
    category: str, deal: str, text: str, stored: int, price: int, role: str
) -> None:
    assert read(text, category, deal) == price
    fix = correct_price(card(stored, category, deal), text)
    assert fix is not None
    assert (fix.role, fix.patch.columns["price_amount"]) == (role, Decimal(price))


def test_a_labelled_emoji_price_beats_an_empty_header() -> None:
    assert read(CENTRE) == 8_000_000


@pytest.mark.parametrize(
    ("written", "cleaned"),
    [
        ("7️⃣ ⚪️ 0️⃣0️⃣0️⃣ ⚪️ 0️⃣0️⃣0️⃣ (деп 1)", "7 000 000 (деп 1)"),
        ("1️⃣ 500 000 ₫", "1 · 500 000 ₫"),
        ("2️⃣➖500 000 ₫", "2 · 500 000 ₫"),
        ("3️⃣. 700 000 ₫", "3 · 700 000 ₫"),
        # Не разряды: за значком не три цифры-эмодзи, обычные цифры или новая строка.
        ("1️⃣ ⚪️ 2️⃣ ⚪️ 3️⃣", "1 ⚪️ 2 ⚪️ 3"),
        ("1️⃣ ⚪️ 0️⃣0️⃣0️⃣0️⃣", "1 ⚪️ 0000"),
        ("5 ⚪️ 100", "5 ⚪️ 100"),
        ("7️⃣\n⚪️ 0️⃣0️⃣0️⃣", "7\n⚪️ 000"),
        ("1️⃣\n2️⃣\n3️⃣", "1\n2\n3"),
        ("1️⃣5️⃣ 000 000", "15 000 000"),
        ("5️⃣🔣000🔣000", "5 000 000"),
    ],
)
def test_emoji_digits_join_only_inside_one_number(written: str, cleaned: str) -> None:
    assert clean_text(written) == cleaned


@pytest.mark.parametrize(
    ("text", "price"),
    [
        ("Studio near the beach\n8.500.000 (deposit 1 month, contract 6 months)", 8_500_000),
        ("Căn hộ gần biển\n9.500.000 (cọc 1 tháng, hợp đồng 6 tháng)", 9_500_000),
        ("Студия у моря\n8.500.000, договор от 3 мес", 8_500_000),
        ("Студия\n8️⃣⚪️0️⃣0️⃣0️⃣⚪️0️⃣0️⃣0️⃣ (залог 1-2 мес)", 8_000_000),
        # Сам залог, предоплата, телефон, номера пунктов — не аренда.
        ("Студия у моря\n8.500.000 (залог)", None),
        ("Студия у моря\n8.500.000 — депозит", None),
        ("Студия у моря\nзалог 8.500.000 (контракт 6 мес)", None),
        ("Студия\nДепозит\n10.000.000 (договор 6 мес)", None),
        ("Студия\nЗалог 1 мес\n9.000.000 (договор 6 мес)", 9_000_000),
        ("Сниму студию\nбюджет 8.500.000 (контракт 6 мес)", None),
        ("Студия\n0️⃣9️⃣0️⃣⚪️5️⃣1️⃣2️⃣⚪️3️⃣4️⃣5️⃣ (контракт 6 мес)", None),
        ("Студия\n1️⃣ 500 000 ₫ уборка\n2️⃣ 700 000 ₫ интернет", None),
    ],
)
def test_terms_after_a_sum_make_it_the_rent(text: str, price: int | None) -> None:
    assert read(text) == price


@pytest.mark.parametrize(
    ("category", "deal", "text", "price"),
    [
        # Пробег и расход попали в шапку, цена стоит в тексте слабее.
        ("motorbike", "sell", "💰 28 000 000 ₫\nСкутер, пробег 28к\nотдам за 15 млн", 15_000_000),
        ("motorbike", "sell", "💰 5 000 000 ₫\nScooter\n12.000.000, nego", 12_000_000),
        ("motorbike", "sell", "💰 5 000 000 ₫\nXe tay ga, giá 12tr5", 12_500_000),
        ("apartment", "rent_out", "💰 20 000 000 ₫/мес\nСтудия за 9 млн", 9_000_000),
        # Текст подтвердил сумму — шапка честная, и меньшая сумма без метки её не бьёт.
        ("motorbike", "sell", "💰 15 000 000 ₫\nСкутер 15 млн, есть второй 12 млн", 15_000_000),
        ("motorbike", "sell", "💰 19 500 000 ₫\nСкутер, цена 19.500", 19_500_000),
        # Своей цены нет: чужая сумма — неизвестно, неопровергнутая шапка остаётся.
        ("house", "sell", "💰 380 000 000 ₫\nBán nhà, thu nhập 380 triệu", None),
        ("house", "sell", "💰 380 000 000 ₫\nHouse for sale, cash flow 380 million", None),
        ("motorbike", "sell", "💰 15 000 000 ₫\nСкутер, пишите", 15_000_000),
    ],
)
def test_the_header_yields_to_the_text(
    category: str, deal: str, text: str, price: int | None
) -> None:
    assert read(text, category, deal) == price


@pytest.mark.parametrize(
    ("text", "price"),
    [
        ("💰 200 000 ₫\n\nПродам стул 200 донгов", 200_000),
        ("💰 600 000 ₫\n\nСтол складной 120/60\nСостояние отличное\n600 внд", 600_000),
        ("💰 60 000 ₫\n\nНовые шорты, дышащая ткань 60 донгов", 60_000),
        ("💰 70 000 ₫\n\nПродам:\n1) Весы - 70 донгов\n2) Кабель 10м - 70 донгов", 70_000),
    ],
)
def test_a_header_confirms_thousands_left_out_by_the_seller(text: str, price: int) -> None:
    assert price_hint(text)[1] == price


def test_a_header_confirms_a_sum_with_a_spare_unit() -> None:
    assert price_hint("💰 7 750 000 ₫\niPhone за 7.750 млн")[1] == 7_750_000


@pytest.mark.parametrize("header", ["2 500 000 000", "2 500 000"])
def test_a_flat_written_the_same_way_stays_in_billions(header: str) -> None:
    text = f"💰 {header} ₫\nBán căn hộ 2PN, 2.500 triệu"
    assert read(text, "apartment", "sell") == 2_500_000_000


RENT_IN_FULL = """💰 15 500 000 ₫/мес
Сдаётся квартира. За 15.500.000+залог 1 мес. К/у около 2,5 млн в месяц"""


def test_a_header_written_in_full_in_the_text_stays_the_rent() -> None:
    assert read(RENT_IN_FULL) == 15_500_000
    assert correct_price(card(15_500_000, "apartment", "rent_out"), RENT_IN_FULL) is None


@pytest.mark.parametrize("fee", ["залог 20.000.000", "20.000.000 — депозит"])
def test_a_fee_does_not_confirm_the_header(fee: str) -> None:
    assert read(f"💰 20 000 000 ₫/мес\nСтудия за 9 млн\n{fee}") == 9_000_000


@pytest.mark.parametrize(
    ("text", "price"),
    [
        ("Bán nhà 3ty2, thanh toán trước 900 triệu", 3_200_000_000),
        ("Bán nhà 3tỷ250, trả trước 900 triệu", 3_250_000_000),
        ("Bán nhà, thanh toán trước 900 triệu", None),
        ("Bán nhà 5tỷ2PN", None),
    ],
)
def test_a_down_payment_is_not_the_price_of_a_house(text: str, price: int | None) -> None:
    assert read(text, "house", "sell") == price


def test_a_stored_header_sum_gives_way_to_the_price_of_the_text() -> None:
    text = "💰 28 000 000 ₫\nСкутер, пробег 28к\nотдам за 15 млн"
    fix = correct_price(card(28_000_000, "motorbike", "sell"), text)
    assert fix is not None
    assert (fix.role, fix.patch.columns["price_amount"]) == (roles.BOT_ODD, Decimal(15_000_000))
    assert correct_price(card(15_000_000, "motorbike", "sell"), text) is None


@pytest.mark.parametrize(
    "text",
    [
        "💰 28 000 000 ₫\nСкутер, пишите",
        "💰 28 000 000 ₫\nСкутер, цена 28 млн",
        "💰 28 000 000 ₫\nСкутер, цена 600 $",  # донгов в тексте нет: решает человек
    ],
)
def test_a_header_the_text_does_not_refute_is_left_alone(text: str) -> None:
    assert correct_price(card(28_000_000, "motorbike", "sell"), text) is None


def test_a_size_of_the_discount_is_not_a_second_possible_price() -> None:
    text = "Giảm mạnh 2 tỷ, bán nhanh nhà 5 tầng\nGiá bán: 8,5 tỷ"
    fix = correct_price(card(38_000_000, "house", "sell"), text)
    assert fix is not None and fix.patch.columns["price_amount"] == Decimal(8_500_000_000)


def test_an_impossible_sale_price_ignores_the_odd_header() -> None:
    text = "💰 500 000 000 ₫\nBán nhà, giá bán 8,5 tỷ"
    fix = correct_price(card(38_000_000, "house", "sell"), text)
    assert fix is not None and fix.patch.columns["price_amount"] == Decimal(8_500_000_000)
