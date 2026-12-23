from __future__ import annotations

from datetime import UTC, datetime

import pytest

from sniffer.domain.passport import Category, Intent
from sniffer.domain.prices import MAX_PLAUSIBLE_VND, price_hint
from sniffer.domain.records import Chat, RawMessage
from sniffer.pipeline.archive import STAGE_REJECTED, classify, listing_from, offer_deal_type
from sniffer.search import vocabulary
from sniffer.search.intake_rules import parse_query

# Боевой путь: воркер внедряет детектор категорий из словаря поиска, поэтому
# лот, названный одной маркой или моделью, доходит до карточки. Гейт сам про них
# больше не знает.
DETECTOR = vocabulary.category_hints


@pytest.fixture
def chat() -> Chat:
    return Chat(tg_id=-1001234567890, username="nha_trang_flea", title="Flea", city="nha_trang")


def raw(text: str, *, identifier: int = 7) -> RawMessage:
    return RawMessage(
        id=identifier,
        chat_tg_id=-1001234567890,
        msg_id=88,
        text=text,
        text_hash="hash",
        posted_at=datetime(2026, 9, 1, tzinfo=UTC),
    )


def test_passing_archive_message_becomes_linked_listing(chat: Chat) -> None:
    message = raw("Продам Yamaha Nouvo, цена — 3.7tr, документы есть")

    listing = listing_from(message, chat, classify(message, category_hints=DETECTOR))

    assert listing.category == "motorbike"
    assert listing.city == "nha_trang"
    assert listing.price_amount == 3_700_000
    assert listing.tg_link == "https://t.me/nha_trang_flea/88"


def test_explicit_attributes_survive_the_archive_pipeline(chat: Chat) -> None:
    message = raw("Продам Honda Lead 125, автомат, 12 млн VND")
    parsed = parse_query(message.text, default_city=chat.city)
    listing = listing_from(
        message,
        chat,
        classify(message, category_hints=DETECTOR),
        deal_type="sell",
        attributes=dict(parsed.attributes),
    )

    assert listing.deal_type == "sell"
    assert listing.attributes["brand"] == "honda"
    assert listing.attributes["model"] == "lead"
    assert listing.attributes["transmission"] == "automatic"


@pytest.mark.parametrize(
    "text",
    [
        "АРЕНДА БАЙКОВ в Нячанге, большой выбор моделей",
        "D1 MOTO — АРЕНДА БАЙКОВ на любой срок",
        "Аренда доступных байков в центре Нячанга",
        "Возьми мотоцикл у нас в аренду на месяц",
        "Выбирай байки. Аренда на любой срок",
    ],
)
def test_rental_offer_wording_never_becomes_a_sale(text: str) -> None:
    parsed = parse_query(text, default_city="nha_trang")

    assert offer_deal_type(parsed.intent) == "rent_out"


@pytest.mark.parametrize(
    "text",
    ["Ищу скутер до 5 млн, подскажите", "Honda Vision 2021, состояние отличное"],
)
def test_demand_and_chatter_never_become_listings(text: str) -> None:
    result = classify(raw(text), category_hints=DETECTOR)

    assert not result.passed
    assert result.reason in {"demand_not_offer", "no_price_no_offer_verb"}
    assert STAGE_REJECTED == "rejected"


def test_private_chat_link_uses_internal_telegram_id() -> None:
    message = raw("Продам Honda Vision, цена 22 млн")
    chat = Chat(tg_id=-1001234567890, title="Private", city="nha_trang")

    listing = listing_from(message, chat, classify(message, category_hints=DETECTOR))

    assert listing.tg_link == "https://t.me/c/1234567890/88"


# ── правдоподобие цены ──────────────────────────────────────────────────────


def test_a_price_multiplied_into_the_trillions_is_no_price_at_all() -> None:
    """Живой отказ 01.09.2026, из-за которого встала вся воронка.

    Продавцы пишут «21.500.000 млн VND», имея в виду 21.5 млн. Умножение даёт
    21.5 триллиона, вставка падает на `NUMERIC(14,2)`, воркер уходит в цикл
    перезапуска. Обрезать до потолка нельзя: обрезанное число выглядит как
    настоящая цена и попадёт в фильтр по бюджету, то есть соврёт тише.
    """
    assert price_hint("Цена: 21.500.000 млн VND") == ("", None)


def test_a_normal_price_still_reads() -> None:
    """Порог не смеет отсекать настоящие цены нячангского рынка."""
    assert price_hint("Цена: 21.5 млн VND")[1] == 21_500_000
    assert price_hint("Цена: 15.000.000 VND")[1] == 15_000_000
    assert price_hint("Цена 22 мил")[1] == 22_000_000


def test_the_ceiling_is_where_the_column_ends() -> None:
    """Потолок правдоподобия закреплён и вмещается в колонку `NUMERIC(14,2)`."""
    assert MAX_PLAUSIBLE_VND == 100_000_000_000
    assert price_hint(f"Цена: {MAX_PLAUSIBLE_VND} VND")[1] == MAX_PLAUSIBLE_VND
    assert price_hint(f"Цена: {MAX_PLAUSIBLE_VND + 1} VND") == ("", None)


def test_a_lot_names_its_own_city_and_the_card_believes_the_lot(chat: Chat) -> None:
    """Город лота главнее города чата: иначе ханойская квартира станет нячангской.

    Пока в реестре были только нячангские группы, разница не проявлялась. Первая
    общевьетнамская барахолка её вскрывает: матчер фильтрует ровно по этому полю
    (`matching/rules.py`), значит город чата дошёл бы до выдачи как правда.
    """
    message = raw("Продам Honda Vision в Дананге, 15 млн VND")
    parsed = parse_query(message.text, default_city=chat.city)

    listing = listing_from(
        message,
        chat,
        classify(message, category_hints=DETECTOR),
        attributes=dict(parsed.attributes),
        city=parsed.city or "",
    )

    assert listing.city == "da_nang", "карточка поверила чату, а не объявлению"


def test_a_lot_without_a_city_falls_back_to_the_chat(chat: Chat) -> None:
    """Молчание объявления о городе — не «города нет», а «спроси у чата».

    Иначе большинство карточек осталось бы вовсе без города: в нячангской группе
    город в тексте не пишут, он и так понятен из места.
    """
    message = raw("Продам Honda Vision, 15 млн VND")
    parsed = parse_query(message.text, default_city=chat.city)

    listing = listing_from(
        message,
        chat,
        classify(message, category_hints=DETECTOR),
        city=parsed.city or "",
    )

    assert listing.city == "nha_trang"


def test_a_multi_city_chat_does_not_stamp_its_own_city_on_everything() -> None:
    """Общевьетнамская барахолка: город лота решает по каждому объявлению.

    Ровно тот чат, из-за которого правка и появилась (`@vietavito`, «все
    барахолки»): чат говорит «здесь торгуют», а не «здесь торгуют в Нячанге».
    """
    aggregator = Chat(
        tg_id=-1003986519874,
        username="vietavito",
        title="Vietavito | все барахолки",
        city="nha_trang",
    )
    lots = {
        "Сдам квартиру в Ханое, 8 млн донгов": "ha_noi",
        "Продам скутер, Фукуок, 12 млн": "phu_quoc",
        "Продам Honda Lead, Нячанг, 14 млн": "nha_trang",
        "Продам Honda Lead, 14 млн": "nha_trang",
    }

    for text, expected in lots.items():
        message = raw(text)
        parsed = parse_query(text, default_city=aggregator.city)
        listing = listing_from(
            message,
            aggregator,
            classify(message, category_hints=DETECTOR),
            city=parsed.city or "",
        )
        assert listing.city == expected, f"{text!r} → {listing.city}, ждали {expected}"


@pytest.mark.parametrize(
    ("intent", "category", "deal_type"),
    [
        (None, Category.APARTMENT, "rent_out"),
        (None, Category.ROOM, "rent_out"),
        (None, Category.HOUSE, "rent_out"),
        (None, Category.MOTORBIKE, "sell"),
        (Intent.RENT, Category.APARTMENT, "rent_out"),
        (Intent.SELL, Category.APARTMENT, "sell"),
        (Intent.RENT_OUT, Category.MOTORBIKE, "rent_out"),
        (Intent.BUY, Category.MOTORBIKE, "sell"),
    ],
)
def test_deal_side_comes_from_the_verb_or_from_the_category(
    intent: Intent | None, category: Category, deal_type: str
) -> None:
    """Жильё в Нячанге сдают, технику продают; названный глагол главнее умолчания.

    Замер 12.09.2026: 2707 из 3714 карточек жилья со стороной «sell» за 28 дней
    были про аренду — умолчание «продажа для всего» врало на большинстве.
    """
    assert offer_deal_type(intent, category) == deal_type


def test_housing_without_a_deal_verb_is_rented_out_monthly(chat: Chat) -> None:
    # «Цена» в тексте обязательна: число без явной метки ценой не считается
    # (`domain/prices.price_hint`), иначе год и «125cc» станут ложными донгами.
    message = raw("Студия у моря, Хон Шен, цена 10 млн ₫, длительно, с мебелью")
    result = classify(message, category_hints=DETECTOR)
    parsed = parse_query(message.text, default_city=chat.city)

    listing = listing_from(
        message,
        chat,
        result,
        deal_type=offer_deal_type(parsed.intent, result.categories[0]),
        attributes=dict(parsed.attributes),
    )

    assert listing.category == "apartment"
    assert listing.deal_type == "rent_out"
    assert listing.price_amount == 10_000_000
    assert listing.price_period == "month"


def test_a_sale_of_housing_named_by_its_verb_stays_a_sale(chat: Chat) -> None:
    message = raw("Продам квартиру 2 спальни в центре, цена 2500 млн VND, документы")
    result = classify(message, category_hints=DETECTOR)
    parsed = parse_query(message.text, default_city=chat.city)

    listing = listing_from(
        message, chat, result, deal_type=offer_deal_type(parsed.intent, result.categories[0])
    )

    assert listing.deal_type == "sell"
    assert listing.price_period == "once"


OCEANUS_POST = """🇷🇺 OCEANUS 🇻🇳

СДАЁТСЯ СТУДИЯ
СЕВЕР НЯЧАНГА  🌊🔥😍

➖Полностью меблирована и оснащена всей необходимой техникой

Арендная плата: 12.5 млн VND / месяц
-залог равен сумме аренды
-менеджмент 450 тысяч VND
-wifi 285 тысяч VND
-свет и вода по счетчикам

Договор от 1 месяца
"""


def test_the_post_whose_price_the_old_reader_missed_gets_its_price(chat: Chat) -> None:
    """Живая карточка 03.10.2026: «цена не указана» при строке «Арендная плата: …».

    Прежний разбор знал метки «цена/price/giá», а аренду — нет, и 56% карточек
    жилья в базе остались без цены. Рядом стоят менеджмент и wifi: взять первую
    сумму значило бы показать клиенту цену интернета.
    """
    message = raw(OCEANUS_POST)

    listing = listing_from(
        message, chat, classify(message, category_hints=DETECTOR), deal_type="rent_out"
    )

    assert listing.category == "apartment"
    assert listing.price_amount == 12_500_000
    assert (listing.price_currency, listing.price_period) == ("VND", "month")
