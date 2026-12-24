"""Перепост с мелкой правкой не приходит подписке второй раз.

Тексты — три копии одного дома из разных чатов, 28.11.2026 ушедшие подписке
трижды за минуту (ник автора убран). Тексты мотоциклов ниже выдуманы: они повторяют только
устройство двух повторов 24.12.2026 — шапку агрегатора, её отступ и хэштег.
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from sniffer.domain.near_copy import Offer, drop_near_copies, is_near_copy, is_reprint
from sniffer.domain.price_facts import parse_prices

_HEAD = (
    "Пересдадим видовой Дом на севере Нячанга, у подножия горы, живописное место, вид на море, "
    "город и горы🏝⛰️🌃 Пересдаем контракт, действителен до 1 июня 2027. - 2 этажа - 2 санузла, "
    "2 душа с водонагревателями - 2 комнаты - Кухня - Своя территория, сад 2 минуты на байке до "
    "моря. Платежи: -11.000.000 мес -100т. вода/ч - 250т. высокоскоростной интернет (540мбит/с) "
    "- 4.500 электричество - 50т. мусор. 🐕 Можно с животными 🐶 Площадь 72 м² Большой "
    "холодильник, что редкость. "
)
_TAIL = (
    " Тихий район, тихая улица. Хорошие соседи. Пишите в TG, чтобы посмотреть Заехать можно "
    "сразу и до 3го декабря, после, возможно, уже будет неактуально."
)
FIRST = _HEAD + "Есть стол и стул для работы." + _TAIL + " Телеграм @author"
SECOND = _HEAD + "Стол и стул для работы." + _TAIL
THIRD = _HEAD + "Стол и стул для работы." + _TAIL + " Телеграм @author"


def test_reposts_with_small_edits_are_one_card() -> None:
    assert is_near_copy(FIRST, SECOND) and is_near_copy(SECOND, THIRD)
    first, second, third = (Offer("Дом", text) for text in (FIRST, SECOND, THIRD))
    assert drop_near_copies([1, 2, 3], [first, second, third], []) == [1]
    assert drop_near_copies([2, 3], [second, third], [first]) == []


def test_a_template_flat_with_other_numbers_is_another_card() -> None:
    other = FIRST.replace("72 м²", "65 м²")
    assert not is_near_copy(FIRST, other), "шаблон агентства, но другая квартира"
    repriced = FIRST.replace("11.000.000", "10.000.000")
    assert not is_near_copy(FIRST, repriced), "новая цена — новость"


def test_unrelated_and_empty_texts_are_not_copies() -> None:
    assert not is_near_copy(FIRST, "Продам Honda Vision 2021, 18 млн")
    assert not is_near_copy("", "")
    shown = [Offer("Honda Vision", "Продам Honda Vision")]
    assert drop_near_copies(["a"], [Offer("Дом", FIRST)], shown) == ["a"]


def test_a_dash_listed_monthly_amount_is_the_price() -> None:
    """«-11.000.000 мес» в списке платежей — аренда за месяц, а не счёт месяцев."""
    facts = parse_prices(FIRST)
    assert [(f.amount, f.currency, f.period) for f in facts] == [(11_000_000, "VND", "month")]
    assert parse_prices("контракт от 6 мес") == [], "небольшое число перед «мес» — срок"


# ── перепечатка агрегатора ────────────────────────────────────────────────────────────────

_GAP = "\u2800\u200b" * 26
BOARD = Offer(
    "Yamaha Janus 2017 125cc Xanh rêu",
    "Xe gia đình đi kỹ .\nMáy êm, thắng ăn, đèn còi đầy đủ .\nVỏ mới thay cả hai bánh .",
    Decimal("10800000"),
    "VND",
    {"model": "janus", "year": 2017, "engine_cc": 125, "body_type": "tay_ga"},
)
BOARD_REPRINT = Offer(
    "Yamaha Janus · 2017 · б/у",
    f"💰 10\u00a0800\u00a0000 ₫ 🏍 Yamaha Janus · 📆 2017 · 🔧 б/у{_GAP} "
    "Yamaha Janus 2017 125cc Xanh rêu 💰 10.800.000 đ Xe gia đình đi kỹ . Máy êm, thắng ăn, "
    "đèn còi đầy đủ . Vỏ mới thay cả hai bánh . 📍 Thành phố Nha Trang #motorbikes",
    Decimal("10800000.00"),
    "VND",
    {"model": "janus", "year": 2017, "engine_cc": 125},
)
_LEAD = (
    "Honda Lead, 2010 год, 110 кубов. Скутер пожилой, но бодрый: 14 лет возил рыбу на рынок. "
    "Сиденье перетянуто, зеркало одно, зато Хонда заводится с первого раза. 4 500 000 VND"
)
CHAT = Offer(
    "Honda Lead, 2010 год, 110 кубов",
    _LEAD,
    Decimal("4500000"),
    "VND",
    {"model": "lead", "year": 2010, "engine_cc": 110},
)
CHAT_REPRINT = replace(
    CHAT,
    title="Honda Lead · 2010 · 110cc",
    summary=f"💰 4\u00a0500\u00a0000 ₫ 🏍 Honda Lead · 📆 2010 · ⚙️ 110cc{_GAP} "
    f"{_LEAD} #motorbikes 🔗",
)
PAIRS = pytest.mark.parametrize(
    ("original", "reprint"), [(BOARD, BOARD_REPRINT), (CHAT, CHAT_REPRINT)], ids=["board", "chat"]
)


@PAIRS
def test_an_aggregator_reprint_is_the_same_offer(original: Offer, reprint: Offer) -> None:
    assert not is_near_copy(original.text, reprint.text), "прежнее правило пару не видело"
    assert drop_near_copies([1, 2], [original, reprint], []) == [1]
    assert drop_near_copies([1], [original], [reprint]) == [], "порядок прихода не важен"


@PAIRS
def test_a_new_price_or_other_facts_are_not_a_reprint(original: Offer, reprint: Offer) -> None:
    assert not is_reprint(original, replace(reprint, amount=Decimal("4000000")))
    assert not is_reprint(original, replace(reprint, currency="USD"))
    assert not is_reprint(replace(original, amount=None), replace(reprint, amount=None))
    for key, other in (("model", "vision"), ("year", 2015), ("engine_cc", 150)):
        changed = replace(reprint, attributes={**reprint.attributes, key: other})
        assert not is_reprint(original, changed), key


def test_another_bike_of_the_same_model_and_price_is_news() -> None:
    red = replace(BOARD, title="Yamaha Janus 2017 125cc Đỏ đen")
    assert not is_reprint(red, BOARD_REPRINT), "шаблон продавца тот же, цвет другой"
    driven = replace(CHAT_REPRINT, summary=CHAT_REPRINT.summary + " Пробег 45000 км")
    assert not is_reprint(CHAT, driven), "новое число — другой байк"
    other = replace(CHAT, summary="Honda Lead 2010, 110 кубов, хозяин один, всё работает, " * 2)
    assert not is_reprint(other, CHAT_REPRINT)


def test_a_one_liner_is_too_short_to_prove_a_reprint() -> None:
    short = replace(CHAT, title="Honda Lead", summary="Honda Lead 2010, 4 500 000 VND")
    assert not is_reprint(short, CHAT_REPRINT)
