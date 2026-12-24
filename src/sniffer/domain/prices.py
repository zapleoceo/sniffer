"""Одна цена объявления из свободного текста.

Это вход живого Telegram-поиска и обработки архива. Что считать суммой, решает
`price_facts` (контекст и словарь письма в `price_vocab`); здесь — какая из
найденных сумм и есть цена объявления. Прежний вход ``price_hint`` остался:
он нужен живому поиску, где нужны только донги и написанная цена.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace

from sniffer.domain.price_bounds import price_bounds
from sniffer.domain.price_facts import HEADER, PriceFact, parse_prices
from sniffer.domain.price_numbers import MAX_PLAUSIBLE_VND, plausible
from sniffer.domain.price_vocab import RENT_LABEL_RE, SELL_LABEL_RE, TO_MONTH

__all__ = [
    "MAX_PLAUSIBLE_VND",
    "PriceFact",
    "choose_price",
    "fits_budget",
    "parse_price",
    "parse_prices",
    "possible_prices",
    "price_hint",
]

# Пометка сильнее: «Цена:» в начале фразы надёжнее значка денег и метки посреди
# фразы, а они надёжнее голой суммы. Итоговую строку агрегатора не читаем вовсе:
# она повторяет цену текста, а где расходится — ошибается она.
_RANK = {"label": 0, "weak": 1, "money": 1, "inline": 1, "text": 2, "digits": 3, HEADER: 4}
# Читаются по очереди и лишь когда более сильной цены в тексте нет.
_LATE = ("digits", HEADER)
# Только для проверки границ у сумм в долларах, не для показа клиенту.
_ROUGH_USD_VND = 25_000
# Если такое продают дороже, «2.500 triệu» — обычная запись миллиардов, а не лишняя единица.
_BILLION = 10**9

Bounds = tuple[int, int]


def _monthly(fact: PriceFact) -> float:
    return fact.amount * TO_MONTH.get(fact.period or "", 1)


def _vnd(fact: PriceFact, *, rent: bool) -> float:
    base = _monthly(fact) if rent else fact.amount
    return base * (_ROUGH_USD_VND if fact.currency == "USD" else 1)


def _resolved(fact: PriceFact, bounds: Bounds | None, *, rent: bool) -> PriceFact | None:
    """Факт внутри границ; сокращённое число получает тот масштаб, что в границы входит."""
    if bounds is None:
        return None if fact.bare else fact
    scales = (1_000, 1_000_000) if fact.bare else (1,)
    for scale in scales:
        candidate = (
            replace(fact, amount=round(fact.value * scale), bare=False) if fact.bare else fact
        )
        if bounds[0] <= _vnd(candidate, rent=rent) <= bounds[1]:
            return candidate
    return None


def _spared(fact: PriceFact, sale: Bounds | None, *, rent: bool) -> PriceFact | None:
    """Сумма без лишней единицы: «9.000 млн» → 9 млн; `None` — единица не лишняя.

    «Hoặc bán 2.500 triệu» в объявлении об аренде — цена продажи (`sale` — её границы), а не
    аренда за 2,5 миллиона. В продаже жилья и машин тысячи миллионов — всегда миллиарды.
    """
    if fact.spare is None or sale is None:
        return None
    ratio = fact.amount // fact.spare
    if sale[0] <= fact.amount <= sale[1] or (not rent and ratio == 1_000 and sale[1] >= _BILLION):
        return None
    up_to = fact.up_to // ratio if fact.up_to else None
    return replace(fact, amount=fact.spare, up_to=up_to, spare=None)


def _other_deal(fact: PriceFact, *, rent: bool) -> bool:
    """Метка суммы называет другую сделку: «Стоимость покупки 2 млн» в объявлении об аренде."""
    return (SELL_LABEL_RE if rent else RENT_LABEL_RE).search(fact.raw) is not None


def _same_side(pool: list[PriceFact], rent: bool | None) -> list[PriceFact]:
    """Суммы, которые могут быть ценой объявления этой стороны сделки.

    Аренде нужна помесячная цена, продаже — цена без срока, и суточную цену байка
    с месячной путать нельзя — это разница на порядок. Аренда без помесячной цены
    довольствуется посуточной или понедельной; продаже срок не идёт вовсе: «6 млн/мес»
    в объявлении о продаже дома — это доход от аренды соседнего, а не цена дома.

    Сторона неизвестна (живой Telegram-поиск видит только текст): ``price_vnd`` —
    это разовая или месячная цена, поэтому суточная, недельная и годовая не годятся.
    А если в тексте есть и разовая, и месячная («Bán căn hộ 4,39 tỷ, có HĐ thuê 13
    triệu/tháng»), по тексту не угадать, какая из них цена, — честнее не называть.
    """
    if rent is None:
        group = [fact for fact in pool if fact.period in (None, "month")]
        return [] if {fact.period for fact in group} == {None, "month"} else group
    pool = [fact for fact in pool if not _other_deal(fact, rent=rent)]
    fits = (None, "month") if rent else (None,)
    group = [fact for fact in pool if fact.period in fits]
    return group or (pool if rent else [])


def _tiers(
    facts: list[PriceFact], sale: Bounds | None, *, rent: bool | None
) -> Iterator[list[PriceFact]]:
    """Суммы по силе чтения: буквальные, без лишней единицы, голые миллионы, шапка бота.

    Следующий ряд нужен, только если в прежнем цены нет: новое чтение заполняет пустоту, но
    никогда не спорит с ценой, которую продавец написал обычным образом.
    """
    # «21.500.000 млн» буквально — триллионы: такой суммы нет, есть только второе чтение.
    yield [
        fact
        for fact in facts
        if fact.source not in _LATE and (fact.bare or plausible(fact.amount, fact.currency))
    ]
    yield [s for fact in facts if (s := _spared(fact, sale, rent=bool(rent))) is not None]
    for late in _LATE:
        yield [fact for fact in facts if fact.source == late]


def _fitting(
    facts: list[PriceFact], bounds: Bounds | None, *, rent: bool | None
) -> list[PriceFact]:
    """Суммы в границах категории и на нужной стороне сделки."""
    pool = [r for fact in facts if (r := _resolved(fact, bounds, rent=bool(rent))) is not None]
    return _same_side(pool, rent)


def choose_price(
    facts: list[PriceFact],
    *,
    rent: bool | None = None,
    bounds: Bounds | None = None,
    sale: Bounds | None = None,
) -> PriceFact | None:
    """Одна цена объявления из найденных сумм.

    Сначала границы правдоподобия (если известны), потом сторона сделки и срок
    (`_same_side`). Потом пометка и наименьшая: каталог цен по этажам и срокам
    сводится к «от 9 млн», остальные уходят в ``up_to``. Чтения послабее — `_tiers`.
    """
    for tier in _tiers(facts, sale, rent=rent):
        pool = [fact for fact in tier if fact.currency == "VND"] or tier
        if group := _fitting(pool, bounds, rent=rent):
            return _cheapest(group)
    return None


def _cheapest(group: list[PriceFact]) -> PriceFact:
    primary = min(group, key=lambda fact: (_RANK[fact.source], _monthly(fact)))
    peers = [
        fact
        for fact in group
        if (fact.currency, fact.period, fact.source)
        == (primary.currency, primary.period, primary.source)
    ]
    ceiling = max(max(fact.amount, fact.up_to or 0) for fact in peers)
    return replace(primary, up_to=ceiling if ceiling > primary.amount else None)


def _is_rent(deal_type: str | None) -> bool | None:
    """Сдают ли предмет; ``None`` — сторона неизвестна («buy», «wanted», пусто)."""
    return None if deal_type not in {"rent_out", "sell"} else deal_type == "rent_out"


def fits_budget(fact: PriceFact, *, rent: bool | None) -> bool:
    """Влезает ли цена в колонку бюджета: донги, а у аренды — за месяц или без срока.

    Суточная цена байка и сумма в долларах в колонку «донги за месяц» не идут: они
    прошли бы любой месячный бюджет (250 тысяч в сутки против потолка в 3 миллиона).
    """
    return fact.currency == "VND" and (not rent or fact.period in (None, "month"))


def parse_price(
    text: str, *, category: str | None = None, deal_type: str | None = None
) -> PriceFact | None:
    """Цена объявления; категория и сторона сделки уточняют срок и границы."""
    return choose_price(
        parse_prices(text),
        rent=_is_rent(deal_type),
        bounds=price_bounds(category, deal_type),
        sale=price_bounds(category, "sell"),
    )


def possible_prices(text: str, *, category: str, deal_type: str) -> set[tuple[str, int]]:
    """Все разные суммы текста, каждая из которых могла бы быть ценой: (валюта, значение).

    `parse_price` выбирает одну и при нескольких домах в посте или вилке. Там, где по тексту
    правят уже сохранённую карточку, выбор — повод ничего не трогать.
    """
    rent, sale = _is_rent(deal_type), price_bounds(category, "sell")
    bounds = price_bounds(category, deal_type)
    fitting = [
        fact
        for tier in _tiers(parse_prices(text), sale, rent=rent)
        for fact in _fitting(tier, bounds, rent=rent)
    ]
    # Шапка бота, которую текст не повторил, рядом с ценой текста — не вторая возможная цена.
    fitting = [fact for fact in fitting if fact.source != HEADER] or fitting
    return {(fact.currency, n) for fact in fitting for n in (fact.amount, fact.up_to) if n}


def price_hint(
    text: str, *, category: str | None = None, deal_type: str | None = None
) -> tuple[str, int | None]:
    """Вернуть написанную цену и её значение в VND либо честное ``None``.

    Вход живого Telegram-поиска: ему нужны только донги, потому что `price_vnd`
    по определению донги, и только то, что влезает в колонку бюджета (`fits_budget`).
    Категорию и сторону сделки план поиска знает — пусть передаёт: тогда границы
    категории отсеивают сборы («700 000 донгов в месяц» у квартиры за 17 млн), а срок
    читается по стороне. Без них разбор осторожен: суточную цену не называет вовсе.
    """
    fact = parse_price(text, category=category, deal_type=deal_type)
    if fact is None or not fits_budget(fact, rent=_is_rent(deal_type)):
        return "", None
    return fact.raw, fact.amount
