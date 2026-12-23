"""Цитата вокруг цены: сумма видна, контактов нет. Все контакты здесь вымышленные."""

from __future__ import annotations

import pytest

from sniffer.domain.price_quote import quote

CONTACTS = [
    "ivan@mail.ru",
    "ivan.petrov+sale@mail.example.com",
    "https://facebook.com/ivan.petrov",
    "http://example.org/a?b=1",
    "facebook.com/ivan.petrov",
    "www.facebook.com/profile.php?id=100000000000001",
    "fb.com/ivan",
    "m.me/ivan",
    "t.me/ivan_sale",
    "t.me / ivan_sale",
    "zalo.me/0900000001",
    "zalo.me/0900 000 001",
    "wa.me/84900000001",
    "instagram.com/ivan.petrov",
    "Instagram.com",
    "example.house/ivan",
    "@ivan_sale",
    "@ivan.petrov",
    "0900000001",
    "0900 000 001",
    "0900.000.001",
    "0900-000-001",
    "090 000 00 01",
    "+84 900 000 001",
    "+84 (0) 900-000-001",
    "(+84) 900.000.001",
    "+7 900 000-00-01",
    "8 (900) 000-00-01",
    "900 000 001",
    "0900 – 000 – 001",
]
SUMS = [
    "8.000.000",
    "15 500 000",
    "5000000🍋",
    "11500000",
    "10.473.526.786đ",
    "8 500 000 000 ₫",
    "8,5 tỷ",
    "3 tỷ 500 triệu",
    "Цена: 84 500 000",
    "Giá bán: 8 tỷ 500tr",
]


@pytest.mark.parametrize("contact", CONTACTS)
@pytest.mark.parametrize("line", ["{c} {p}", "{p} {c}", "байк, {c}, {p}, торг", "{p} | {c}"])
def test_a_contact_is_hidden_whole_and_the_price_stays(contact: str, line: str) -> None:
    for price in ("8.000.000", "Цена: 15 500 000"):
        shown = quote(line.format(c=contact, p=price), price)
        amount = price.rpartition(":")[2].strip()
        assert amount in shown
        rest = shown.replace(amount, "").casefold()
        assert not any(char.isdigit() for char in rest)
        for part in ("ivan", "petrov", "mail", ".com", ".me", "http", "www", "@", "profile"):
            assert part not in rest


@pytest.mark.parametrize("price", SUMS)
def test_a_price_is_not_taken_for_a_phone(price: str) -> None:
    assert quote(f"Продам дом\n{price}, торг\nещё строка", price) == f"{price}, торг"


def test_words_around_the_price_are_shown() -> None:
    text = "Bán nhà, P. Phước Hải. Giá 5 tỷ (có thương lượng)"
    assert quote(text, "Giá 5 tỷ") == "Bán nhà, P. Phước Hải. Giá 5 tỷ (có thương lượng)"


def test_a_contact_inside_the_price_label_is_hidden() -> None:
    raw = "Цена, тел 0900 000 001: 9 млн"
    assert quote(f"Байк. {raw}", raw) == "Байк. Цена, тел …: 9 млн"


def test_a_price_found_only_inside_a_link_is_shown_alone() -> None:
    assert quote("Байк example.com/lot/8.000.000/ivan", "8.000.000") == "8.000.000"
    assert quote("Байк", "Цена: 9 млн") == "9 млн"
    assert quote("Байк", "") == ""
