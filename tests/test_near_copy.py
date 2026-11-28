"""Перепост с мелкой правкой не приходит подписке второй раз.

Тексты — три копии одного дома из разных чатов, 28.11.2026 ушедшие подписке
трижды за минуту (ник автора убран).
"""

from __future__ import annotations

from sniffer.domain.near_copy import drop_near_copies, is_near_copy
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
    assert drop_near_copies([1, 2, 3], [FIRST, SECOND, THIRD], []) == [1]
    assert drop_near_copies([2, 3], [SECOND, THIRD], [FIRST]) == []


def test_a_template_flat_with_other_numbers_is_another_card() -> None:
    other = FIRST.replace("72 м²", "65 м²")
    assert not is_near_copy(FIRST, other), "шаблон агентства, но другая квартира"
    repriced = FIRST.replace("11.000.000", "10.000.000")
    assert not is_near_copy(FIRST, repriced), "новая цена — новость"


def test_unrelated_and_empty_texts_are_not_copies() -> None:
    assert not is_near_copy(FIRST, "Продам Honda Vision 2021, 18 млн")
    assert not is_near_copy("", "")
    assert drop_near_copies(["a"], [FIRST], ["Продам Honda Vision"]) == ["a"]


def test_a_dash_listed_monthly_amount_is_the_price() -> None:
    """«-11.000.000 мес» в списке платежей — аренда за месяц, а не счёт месяцев."""
    facts = parse_prices(FIRST)
    assert [(f.amount, f.currency, f.period) for f in facts] == [(11_000_000, "VND", "month")]
    assert parse_prices("контракт от 6 мес") == [], "небольшое число перед «мес» — срок"
