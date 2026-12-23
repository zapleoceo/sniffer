"""Роль суммы: цена предмета или чужие деньги (расход, новый, взнос, шлем…)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from sniffer.domain.listing_identity import identity_text
from sniffer.domain.price_facts import parse_prices, quote, read_amounts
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


# Живые объявления, сокращены и без контактов: цену парсер терял или брал не ту.
SALES: list[tuple[str, str, int]] = [
    (  # 899825: прайс застройщика уступает цене, вынесенной отдельно
        "apartment",
        "💰 29 320 000 ₫ + 1 850 000 000 ₫ + 1 970 000 000 ₫ = 3 849 320 000 ₫\n"
        "Bán căn hộ studio 29,12m²\n💰 1,85 tỷ\n\n💰 Giá bán:\n\n* Giá niêm yết: 1,97 tỷ\n"
        "* Phương án vay: 2,17 tỷ\n* Thanh toán theo tiến độ: 1,97 tỷ\n* Thanh toán sớm: 1,85 tỷ",
        1_850_000_000,
    ),
    (  # 773642: «2,699 tỷ» — дробь
        "apartment",
        "💰 38 200 000 ₫ + 2 699 000 000 000 ₫ = 2 699 038 200 000 ₫\n"
        "Studio 38m² view rừng chỉ 2,699 tỷ\n💰 2,699 tỷ\n\n"
        "- Diện tích thông thuỷ 38,23m²\n- Giá 2,699 tỷ, tổng tiền thấp trong dự án",
        2_699_000_000,
    ),
    (  # 811986: дом дороже прежнего потолка в 10 млрд, рядом старая цена и размер скидки
        "house",
        "💰 197 200 000 ₫ + 11 800 000 000 ₫ + 12 800 000 000 ₫ = 24 797 200 000 ₫\n"
        "Biệt thự 197m² đất\n💰 11,8 tỷ\n\n"
        "Chủ nhà vừa giảm giá từ 12,8 tỷ xuống còn 11,8 tỷ (giảm 1 TỶ đồng) để giao dịch nhanh.",
        11_800_000_000,
    ),
    (  # 834974: точная цена с меткой главнее округлённой
        "house",
        "💰 55 200 000 ₫ + 10 470 000 000 ₫ + 10 473 526 786 ₫ = 20 998 726 786 ₫\n"
        "Shophouse đất 55m² sàn 197m² 10,47 tỷ\n💰 10,473 tỷ\n\n"
        "- Giá 10.473.526.786đ (chưa VAT + KPBT), khoảng 190,4 triệu/m² đất, "
        "khoảng 53,2 triệu/m² sàn\n- Nhóm giá mềm (17 căn, từ 9,77 đến 15,51 tỷ)",
        10_473_526_786,
    ),
    (  # 703034: лимонами считают деньги, а пробег относится к «28 тысяч»
        "motorbike",
        "💰 28 000 ₫ + 11 500 000 ₫ = 11 528 000 ₫\n"
        "Продам байк Yamaha Acruzo 125 2016 год 28 тысяч пробег 11.5🍋",
        11_500_000,
    ),
    (  # 781623: в заголовке 23 млн, но продавец ниже назвал сегодняшнюю цену
        "motorbike",
        "Vinfast Feliz Lite 2026, 13 тыс. км, 23 млн VND\n\nПробег 13к\n\nСегодня цена 20ml",
        20_000_000,
    ),
]


@pytest.mark.parametrize(("category", "text", "price"), SALES)
def test_a_live_sale_reads_its_exact_price(category: str, text: str, price: int) -> None:
    found = parse_price(text, category=category, deal_type="sell")
    assert found is not None and found.amount == price


def test_a_list_price_alone_is_still_the_price() -> None:
    found = parse_price("Căn hộ, giá niêm yết: 1,97 tỷ", category="apartment", deal_type="sell")
    assert found is not None and found.amount == 1_970_000_000


def test_only_billions_read_three_digits_as_a_fraction() -> None:
    found = parse_price("Căn hộ, giá: 2.500 triệu", category="apartment", deal_type="sell")
    assert found is not None and found.amount == 2_500_000_000


def test_a_billion_tail_need_not_be_round() -> None:
    found = parse_price("Nhà phố, giá bán 3 tỷ 999", category="house", deal_type="sell")
    assert found is not None and found.amount == 3_999_000_000


@pytest.mark.parametrize(
    "text",
    [
        "Honda Vision 2016 год, пробег 11.5 тыс",
        "Honda Vision, залог 5🍋",
        "Honda Vision, пробег 28к, депозит 5🍋",
    ],
)
def test_mileage_and_a_deposit_are_still_not_a_price(text: str) -> None:
    assert parse_price(text, category="motorbike", deal_type="sell") is None


# Формы записи с живой доски, пересказаны своими словами: (категория, сторона, текст, цена).
FORMS: list[tuple[str, str, str, int | None]] = [
    ("motorbike", "sell", "Скутер 125, цена 9.000 млн", 9_000_000),
    ("motorbike", "sell", "Скутер 125, цена 10.200 🍋", 10_200_000),
    ("motorbike", "sell", "Скутер 125\n10.000.000 млн", 10_000_000),
    ("motorbike", "sell", "Скутер 125\n5000000🍋", 5_000_000),
    ("bicycle", "sell", "Велосипед\n2.200 млн", 2_200_000),
    ("house", "rent_out", "Дом у моря. Стоимость 14.000.000 млн", 14_000_000),
    ("apartment", "sell", "Căn hộ, giá: 2.500 triệu", 2_500_000_000),
    ("motorbike", "sell", "Скутер 125, пробег 15к\n8.000.000, торг присутствует", 8_000_000),
    ("motorbike", "sell", "ПРОДАМ СКУТЕР — 50 КУБОВ\n10.500.000", 10_500_000),
    ("motorbike", "sell", "Скутер 125\n7.000.000 (возможен торг)", 7_000_000),
    ("motorbike", "sell", "Скутер, ремонт карбюратора ( 1.000.000 ), шины новые", None),
    ("motorbike", "sell", "Скутер, залог 5.000.000, документы на руках", None),
    ("motorbike", "sell", "Скутер 2.100.543, пробег 100.000", None),
    ("apartment", "rent_out", "1️⃣2️⃣🔣5️⃣0️⃣0️⃣🔣0️⃣0️⃣0️⃣/месяц", 12_500_000),
    ("motorbike", "sell", "Скутер 125\n1️⃣9️⃣🔣0️⃣0️⃣0️⃣🔣0️⃣0️⃣0️⃣", 19_000_000),
    ("house", "sell", "Bán nhà, giá chỉ 9,7 tỷ\n- Giá bán ban đầu: 11,5 tỷ", 9_700_000_000),
    ("house", "sell", "Giá bán cũ: 11,5 tỷ\nGiá bán mới: 11,9 tỷ", 11_900_000_000),
    # Рядом с обычной ценой новое чтение молчит, даже если его сумма меньше.
    ("apartment", "rent_out", "Квартира 15 млн. Phí dịch vụ 2.000.000.", 15_000_000),
    ("apartment", "rent_out", "Квартира 15 млн. 2.000.000, торг", 15_000_000),
    ("apartment", "rent_out", "Cho thuê 15 triệu/tháng hoặc bán 2.500 triệu", 15_000_000),
    ("apartment", "rent_out", "Cho thuê 15 triệu/tháng. Giá: 12.000 triệu", 15_000_000),
    ("apartment", "rent_out", "Cho thuê hoặc bán, giá: 2.500 triệu", None),
    ("house", "sell", "Bán nhà, giá: 150.000 triệu", None),
    ("motorbike", "sell", "Honda 15 млн\nYamaha, 8.000.000, торг", 15_000_000),
    ("motorbike", "sell", "Honda: цена 9.000 млн\nYamaha: цена 12.000 млн", 9_000_000),
    ("motorbike", "sell", "Скутер, цена 15 млн, пробег 1.200.000.", 15_000_000),
    # Конец фразы не делает сумму ценой: слова перед ней называют что угодно.
    ("apartment", "sell", "Bán căn hộ 2PN. Phí môi giới 100.000.000.", None),
    ("apartment", "sell", "Bán căn hộ 2PN. Phí môi giới 100.000.000, thương lượng", None),
    ("motorbike", "sell", "Куплю байк, бюджет 5.000.000.", None),
    ("motorbike", "sell", "Куплю байк, бюджет 9.000 млн.", None),
    ("motorbike", "sell", "Скутер. Задаток 5.000.000. Торг уместен", None),
    ("motorbike", "sell", "Скутер, кредит 5.000.000, взнос 2.000.000.", None),
    ("motorbike", "sell", "Скутер. Пробег 1.200.000. Штраф 3.000.000.", None),
    ("apartment", "rent_out", "Сдам студию. Коммуналка 2.000.000.", None),
    # Другая валюта.
    ("motorbike", "sell", "Скутер. 5.000.000 тенге, торг", None),
    ("motorbike", "sell", "Скутер. 5.000.000 IDR, торг", None),
    ("motorbike", "sell", "Скутер. 5.000.000 ₸, торг", None),
    ("motorbike", "sell", "Скутер, цена 9.000 млн тенге", None),
    ("motorbike", "sell", "Скутер, цена 9.000 млн ₸", None),
]


@pytest.mark.parametrize(("category", "deal", "text", "price"), FORMS)
def test_written_forms(category: str, deal: str, text: str, price: int | None) -> None:
    found = parse_price(text, category=category, deal_type=deal)
    assert (found.amount if found is not None else None) == price


@pytest.mark.parametrize(
    ("text", "price"),
    [
        ("💰 32 200 000 ₫\n32 м², балкон\n11.500.000/месяц", 11_500_000),
        ("💰 20 200 000 ₫  📉 32 200 000 ₫\n20м2\n10.500.000/месяц", 10_500_000),
        ("💰 30 200 000 ₫\nПлощадь: 30 м²\nВода: 150 000 донгов/человек", None),
        ("💰 32 200 000 ₫\n32 м², балкон\nЦена 32,2 млн", 32_200_000),  # совпало случайно
        ("💰 32 000 000 ₫\n32 м², балкон", 32_000_000),  # площадь бот пишет с «200 000»
    ],
)
def test_an_area_in_the_bot_header_is_not_a_price(text: str, price: int | None) -> None:
    found = parse_price(text, category="apartment", deal_type="rent_out")
    assert (found.amount if found is not None else None) == price


def test_new_written_forms_do_not_change_the_identity_of_stored_posts() -> None:
    about = "Скутер в хорошем состоянии, резина свежая, масло меняли, документы на руках"
    first, second = f"{about}\n8.000.000, торг", f"{about}\n7.000.000, торг"
    assert identity_text(first) != identity_text(second)


ABOUT = "Скутер в хорошем состоянии, резина свежая, масло меняли, документы на руках"


@pytest.mark.parametrize(
    ("price", "stripped"),
    [
        # Триллионы разбор раньше отбрасывал, и запись осталась в ключах собранных карточек.
        ("Цена: 21.500.000 млн", False),
        ("8.000.000, торг", False),
        # Девять миллиардов он читал и вырезал.
        ("Цена: 9.000 млн", True),
        ("Цена: 9 млн", True),
    ],
)
def test_a_new_reading_keeps_the_identity_key_of_stored_posts(price: str, stripped: bool) -> None:
    assert (identity_text(f"{ABOUT}\n{price}") == identity_text(ABOUT)) is stripped


def test_the_quote_shows_the_words_around_and_hides_contacts() -> None:
    text = "Продам дом\nТел 0905 123 456, цена 5 млрд, пишите @someone\nещё строка"
    assert quote(text, "цена 5 млрд") == "Тел …, цена 5 млрд, пишите …"
    assert quote(text, "нет такой") == "нет такой"
