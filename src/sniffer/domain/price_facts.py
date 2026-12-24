"""Суммы объявления: что в тексте похоже на цену предмета и чем это подтверждено.

Это не источник и не extractor: одно и то же знание нужно живому Telegram
поиску и обработке накопленного архива. Число признаём ценой только в
подходящем контексте, иначе год, пробег, ``125cc``, телефон и, главное, соседние
суммы становятся ложными донгами.

Сумм в объявлении о жилье много, и почти все они не арендная плата: залог,
электричество за кВт, вода с человека, управление, интернет, парковка, надбавка
за питомца. Замер 03.10.2026 на 700 квартирах без извлечённой цены: чаще всего
рядом с метками стояли именно такие суммы, а сама аренда — на отдельной строке
или в итоговой строке агрегатора. Взять «первую сумму» или «наименьшую из всех»
значило бы показать клиенту цену воды. Поэтому у каждой суммы смотрим контекст
и записываем, чем она подтверждена; выбирает между ними `prices.choose_price`.

Метка не обязательна: «14M VND/month» после значка денег, «36 млн.» отдельной
строкой и «Honda Vision за 15 млн» — всё это цены. Метка нужна лишь числу без
единицы и валюты («Цена 7 500 000»): без неё это год, пробег или код объявления.

Цена контекста ограничена: окно слева 200 знаков, справа 60, не больше 60 сумм
на строку и 6000 знаков на текст. Без этого строка из тысячи чисел считалась
секунды, а воронка обрабатывает сообщения по одному.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from itertools import islice

from sniffer.domain.price_numbers import (
    MIN_PLAUSIBLE_VND,
    REDUNDANT_UNIT_FROM,
    currency_code,
    expand_compact,
    factor,
    is_round_millions,
    numbers,
    plausible,
    scale,
)
from sniffer.domain.price_roles import (
    BOT_AREA,
    BOT_ECHO,
    BOT_HEADER_RE,
    BOT_SUM,
    BOT_SUM_RE,
    areas_as_money,
    is_reduced_to,
    role_of,
)
from sniffer.domain.price_vocab import (
    AGGREGATOR_LINE_RE,
    AMOUNT_RE,
    BOUNDARY_RE,
    COUNT_AFTER_RE,
    DIRECT_LABEL_RE,
    FEATURE_BEFORE_RE,
    HEADER_LABEL_RE,
    INCLUDED_RE,
    LABEL_FIELD_RE,
    LABEL_LEAD_RE,
    LABEL_RE,
    LIST_PRICE_RE,
    MILEAGE_END_RE,
    MONEY,
    MONEY_ONLY_UNIT,
    NEUTRAL_AFTER_RE,
    OTHER_AFTER_RE,
    OTHER_BEFORE_RE,
    PERIOD_AFTER,
    PERIOD_BEFORE,
    PERIOD_LABELLED,
    SURCHARGE_RE,
    UPTO_RE,
    WEAK_LABEL_RE,
    WEAK_UNITS,
    WORD_AFTER_RE,
)
from sniffer.domain.text_clean import clean_text

_WINDOW = 200
_MAX_TEXT = 6_000
_MAX_PER_LINE = 60
HEADER = "header"
_LETTERS_RE = re.compile(r"[^\W\d_]")
_NOISE_RE = re.compile(r"#\w+|<[^>]*>")
_HASHTAG_RE = re.compile(r"#[\w-]+")
_DIGIT_RE = re.compile(r"\d")
# «8.000.000, торг», «5.000.000 (возможен торг)»: торгуются только о цене.
_BARGAIN_RE = re.compile(
    r"\s*[,(—–-]?\s*(?:(?:возможен|уместен|небольшой|разумный|есть|без|có|slightly)\s+)?"
    r"(?:торг[ау]?(?!\w)|thương\s+lượng|nego)",
    re.IGNORECASE,
)
_FOREIGN_SIGN_RE = re.compile(r"\s*[\U000020a0-\U000020bf]")
# «7 000 000 (деп 1, контракт 3–6 мес)»: сразу за суммой идут условия аренды — залог в
# месяцах или срок договора. Залог суммой («залог 5 млн») и слово без числа ничего не
# доказывают: «5.000.000 (залог)» — сам залог.
_COUNT = r"\s*[:—–-]?\s*(?:(?:от|на|min|from|for|từ)\s+)?\d{1,2}(?:\s*[-–—]\s*\d{1,2})?"
_TERMS_RE = re.compile(
    r"\s*[(,|—–-]\s*(?:деп(?:озит)?|залог|deposit|cọc|контракт|договор|contract|hợp\s+đồng)"
    rf"{_COUNT}\s*(?:мес|month|tháng|[,;)|]|$)",
    re.IGNORECASE,
)
_LABELED = frozenset({"label", "weak", "inline"})


@dataclass(frozen=True, slots=True)
class PriceFact:
    """Цена из текста: сколько, в чём, за какой срок и чем подтверждена.

    ``source`` — сила пометки: ``label`` («Цена:», «Аренда» в начале фразы),
    ``weak`` (метка и слова без двоеточия), ``inline`` (метка в середине фразы:
    «Прошёл ТО стоимостью 4,2 млн»), ``money`` (значок денег перед суммой),
    ``text`` (сумма без пометки), ``digits`` (миллионы цифрами, а за ними торг или условия
    аренды, см. `_bare_number`), ``header`` (шапка бота, которую текст не повторил).
    ``bare`` — число без единицы и валюты, слишком малое для донгов («Цена 19.500»):
    ``value`` хранит его как написано, а масштаб выбирают границы правдоподобия.

    ``role`` — чья это сумма, если не предмета (`price_roles`): такая сумма ценой не
    бывает, но видна в `read_amounts`. Пустой ``raw`` у неё значит, что её отсеял бы и
    словарь сборов: отпечаток личности такие суммы из текста не вырезает.

    ``spare`` — вторая трактовка записи с лишней единицей: «Цена 9.000 млн» у байка — это
    9 миллионов, а «2.500 triệu» у квартиры — 2,5 миллиарда. Берётся, лишь когда
    буквальной цены в тексте нет (`prices.choose_price`); без категории выбирать нечем, и
    «21.500.000 млн» — не цена.

    ``keyed`` — вырезать ли сумму из отпечатка личности: формы, которые разбор научился читать
    позже, не вырезаются, иначе ключ собранных объявлений сменился бы.
    """

    raw: str
    amount: int
    currency: str
    period: str | None
    source: str
    up_to: int | None = None
    value: float = 0.0
    bare: bool = False
    role: str | None = None
    spare: int | None = None
    keyed: bool = True


@dataclass(frozen=True, slots=True)
class _Around:
    """Окрестность суммы в строке: что стоит до неё и после, чем она подтверждена."""

    before: str
    lead: str
    segment: str
    post: str
    source: str
    alone: bool
    period: str | None
    under_fee: bool = False


def _split(before: str) -> tuple[str, str]:
    """Значок-граница перед суммой и текст между ним и суммой."""
    last = None
    for last in BOUNDARY_RE.finditer(before):  # noqa: B007 -- нужен последний
        pass
    return (last.group(0)[0], before[last.end() :]) if last else ("", before)


def _period(segment: str, post: str) -> str | None:
    for name, pattern in PERIOD_AFTER:
        if pattern.search(post):
            return name
    for name, pattern in (*PERIOD_BEFORE, *PERIOD_LABELLED):
        if pattern.search(segment):
            return name
    return None


def _source(lead: str, segment: str, *, carried: bool) -> str:
    bare = not segment.strip(" :—–-")
    if LABEL_RE.search(segment):
        if LIST_PRICE_RE.search(segment):
            return "weak"
        field = LABEL_LEAD_RE.match(segment) or LABEL_FIELD_RE.search(segment)
        return "label" if field else "inline"
    if bare and carried:
        return "label"
    if WEAK_LABEL_RE.search(segment):
        return "weak"
    return "money" if bare and lead in MONEY else "text"


def _is_alone(line: str, match: re.Match[str]) -> bool:
    """Строка — одна сумма и ничего, кроме значков, хэштегов и ссылок."""
    if len(line) > _WINDOW:
        return False
    rest = _NOISE_RE.sub("", line[: match.start()] + line[match.end() :])
    return _LETTERS_RE.search(rest) is None


def _around(
    line: str, match: re.Match[str], end: int, *, carried: bool, under_fee: bool = False
) -> _Around:
    before = line[max(0, match.start() - _WINDOW) : match.start()]
    lead, segment = _split(before)
    post = line[end : end + 60]
    source = _source(lead, segment, carried=carried)
    return _Around(
        before,
        lead,
        segment,
        post,
        source,
        _is_alone(line, match),
        _period(segment, post),
        under_fee,
    )


def _names_a_fee(segment: str, unit: str | None) -> bool:
    """Слово вплотную перед суммой называет сбор («Залог: 10 млн»), а не свойство предмета.

    Слова до суммы смотрим лишь после последней метки цены: в строке без знаков
    препинания «…пробег 21к цена 21млн» пробег относится к «21к», а не к цене. А
    «без комиссии 12 млн» и «с парковкой 15 млн» слово называет то, что в цену
    входит или не входит, — сама сумма остаётся ценой.
    """
    label = LABEL_RE.search(segment)
    nearby = segment[label.start() :] if label else segment[-80:]
    if unit == MONEY_ONLY_UNIT:
        nearby = MILEAGE_END_RE.sub("", nearby)
    named = OTHER_BEFORE_RE.search(nearby)
    return named is not None and FEATURE_BEFORE_RE.search(nearby[: named.start()]) is None


def _rejected(ctx: _Around, unit: str | None, code: str | None) -> bool:
    """Контекст говорит, что это не цена предмета: сбор, залог, надбавка, потолок запроса."""
    return (
        code == "OTHER"
        or _names_a_fee(ctx.segment, unit)
        or OTHER_AFTER_RE.match(ctx.post) is not None
        or SURCHARGE_RE.search(ctx.before) is not None
        or (UPTO_RE.search(ctx.segment) is not None and not is_reduced_to(ctx.before))
    )


_WORTH_RE = re.compile(r"(?:стоимостью|trị\s+giá)\W*$", re.IGNORECASE)


def _own_words(segment: str) -> str:
    """Слова, которые относятся к самой сумме: от последней метки цены до неё.

    «Стоимостью» и «trị giá» — не метка предмета, а хвост при чужом слове («шлем стоимостью
    2 млн», «ТО стоимостью 4,2 млн»): там смотрим и слова до неё.
    """
    label = LABEL_RE.search(segment)
    if label is None or _WORTH_RE.search(segment[: label.end()]):
        return segment[-80:]
    return segment[label.start() :]


def _role(ctx: _Around, *, second: bool) -> str | None:
    return role_of(
        ctx.segment,
        _own_words(ctx.segment),
        ctx.post,
        labelled=ctx.source == "label",
        periodic=ctx.period is not None,
        second=second,
    )


def _unit_ok(unit: str | None, code: str | None, ctx: _Around) -> bool:
    """Слабая единица («35 m», «500 ml», «130к») — деньги лишь при подтверждении."""
    if not unit or unit.casefold() not in WEAK_UNITS:
        return True
    if unit.casefold() == "ml" and code is None and ctx.source == "text" and not ctx.period:
        return False
    return bool(code or ctx.source != "text" or ctx.alone or ctx.period)


def _figure_ends(post: str, *, periodic: bool) -> bool:
    """После числа не идёт слово: «8.5 (1 этаж)» — цена, «2 с ванной» — нет."""
    return periodic or WORD_AFTER_RE.match(post) is None or NEUTRAL_AFTER_RE.match(post) is not None


def _bargained(ctx: _Around) -> bool:
    """С суммы начинается фраза, а за ней торг: «8.000.000, торг».

    Конец фразы ничего не доказывает («Phí môi giới 100.000.000.»), а слова перед суммой
    могут называть что угодно: комиссию, задаток, бюджет покупателя. Перечислить их нельзя,
    поэтому сумма после слов остаётся неизвестной.
    """
    return not ctx.segment.strip() and _BARGAIN_RE.match(ctx.post) is not None


def _with_terms(ctx: _Around) -> bool:
    """С суммы начинается фраза, а за ней условия аренды: «7 000 000 (деп 1, контракт 3 мес)».

    Под строкой «Депозит» стоит сам депозит.
    """
    return not ctx.under_fee and not ctx.segment.strip() and _TERMS_RE.match(ctx.post) is not None


def _confirms(line: str, match: re.Match[str]) -> set[int]:
    """Другое чтение суммы текста, которое шапка бота могла повторить верно.

    «200 донгов» — продавец опустил тысячи, и стул стоит 200 000, а не 200 миллионов;
    «за 15.500.000+залог» — выписано целиком, хотя ценой без метки не считается;
    «iPhone за 7.750 млн» — 7 750 000 с лишней единицей, а не миллиарды.
    Залог, сбор и сумма с чужой ролью шапку не подтверждают.
    """
    figure = numbers(match)
    if figure is None:
        return set()
    unit = match.group("unit")
    spare = factor(unit) == 10**6 and figure.low >= REDUNDANT_UNIT_FROM
    if unit and not spare:
        return set()
    ctx = _around(line, match, figure.end, carried=False)
    code = currency_code(match.group("cur") or match.group("pcur"))
    if _rejected(ctx, unit, code) or _role(ctx, second=False) is not None:
        return set()
    if spare:
        return {round(figure.low * (1_000 if figure.low < 1_000_000 else 1))}
    if code == "VND" and figure.low < 1_000:
        return {round(figure.low * 1_000)}
    return {round(figure.low)} if is_round_millions(match.group("lo")) else set()


def _spare_ok(ctx: _Around) -> bool:
    """Запись с лишней единицей названа ценой: «Цена 9.000 млн» или строка из одной суммы.

    «Бюджет 9.000 млн» и «9.000 млн тенге» — нет.
    """
    named = ctx.source in {"label", "money"} or ctx.alone or _bargained(ctx)
    return (
        named
        and _FOREIGN_SIGN_RE.match(ctx.post) is None
        and _figure_ends(ctx.post, periodic=ctx.period is not None)
    )


def _bare_number(match: re.Match[str], amount: int, ctx: _Around) -> str | None:
    """Число без единицы и валюты: ``price``, ``small`` (цена в сокращении),
    ``digits`` (миллионы выписаны полностью, и о них торгуются или за ними условия аренды)
    или ``None``.

    Не год, не этаж, не телефон и не номер: без метки порог выше, потому что
    нечем отличить цену от «2025». «Цена 19.500» у байка и «Цена 8.5» у квартиры —
    сокращённые тысячи и миллионы: сам по себе такой ответ не поймёшь, и его
    масштаб выбирают границы правдоподобия (`prices.choose_price`). Верим этому
    только слову «цена» вплотную («договор на 3 месяца» — не три миллиона) либо
    значку денег и заголовку списка цен, но тогда после числа не может стоять
    слово: под заголовком «Аренда в районе Мипеко:» строка «2 с ванной» — не два
    миллиона. Срок сразу за числом («7,500,000/month») делает его ценой и без метки.
    """
    digits = re.sub(r"\D", "", match.group("lo"))
    # Счёт («6 мес», «2 спальни», «2025 год») — небольшое число. Сумма в сотни тысяч
    # и больше счётом не бывает: «-11.000.000 мес» в списке платежей — аренда за
    # месяц, а не одиннадцать миллионов месяцев (28.11.2026 дом за 11 млн трижды
    # ушёл подписке без цены, мимо потолка бюджета).
    if digits.startswith("0") or (amount < 100_000 and COUNT_AFTER_RE.match(ctx.post)):
        return None
    periodic = _period("", ctx.post) is not None
    if ctx.source == "text" and not (ctx.alone or periodic):
        offered = _bargained(ctx) or _with_terms(ctx)
        return "digits" if is_round_millions(match.group("lo")) and offered else None
    if (1_000_000 if ctx.source == "text" and not periodic else 100_000) <= amount < 2_000_000_000:
        return "price"
    if amount >= 100_000:
        return None
    direct = DIRECT_LABEL_RE.search(ctx.segment) is not None
    listed = ctx.source == "money" or (ctx.source == "label" and not ctx.segment.strip(" :—–-"))
    if direct or (listed and _figure_ends(ctx.post, periodic=periodic)):
        return "small"
    return None


def _fact(line: str, match: re.Match[str], *, carried: bool, under_fee: bool) -> PriceFact | None:
    figure = numbers(match)
    if figure is None:
        return None
    # Контекст «после» считается от конца записи суммы, а не от конца совпадения:
    # хвост, не ставший частью суммы («15 млн 500 метров»), — уже слова вокруг неё.
    ctx = _around(line, match, figure.end, carried=carried, under_fee=under_fee)
    unit, written = match.group("unit"), match.group("cur") or match.group("pcur")
    code = currency_code(written)
    role = _role(ctx, second=figure.start > match.start("lo"))
    rejected = _rejected(ctx, unit, code)
    if (rejected and role is None) or code == "OTHER" or not _unit_ok(unit, code, ctx):
        return None
    low, high = figure.low, figure.high
    factor = scale(unit, written, code, low)
    # `round`, а не `int`: «2.05 млн» в числах с плавающей точкой — 2049999.9999999998, и
    # усечение давало 2 049 999 ₫ вместо 2 050 000 (у 3,6% десятичных записей).
    amount = round(low * factor)
    bare, keyed, spare, source = False, True, None, ctx.source
    if factor == 10**6 and low >= REDUNDANT_UNIT_FROM:
        # «9.000 млн», «10.000.000 🍋»: группа нулей уже сказала то же, что единица.
        spare = round(low * (1_000 if low < 1_000_000 else 1)) if _spare_ok(ctx) else None
        # Буквально — триллионы: раньше запись отбрасывалась, поэтому ключ личности её не знает.
        keyed = plausible(amount, code or "VND")
    if unit is None and code is None:
        verdict = _bare_number(match, amount, ctx)
        if verdict is None:
            return None
        bare = verdict == "small"
        if verdict == "digits":
            keyed, source = False, verdict
    elif unit is None and code == "VND" and amount < MIN_PLAUSIBLE_VND:
        # «Цена: 6.500 ₫» у скутера — это 6,5 миллиона: продавцы опускают тысячи.
        # Масштаб, как у числа без валюты, выбирают границы правдоподобия.
        bare = ctx.source != "text" or ctx.alone
    code = code or "VND"
    if not (bare or plausible(amount, code) or (spare and plausible(spare, code))):
        return None
    label = (
        (LABEL_RE.search(ctx.segment) or WEAK_LABEL_RE.search(ctx.segment))
        if ctx.source in _LABELED
        else None
    )
    raw = (ctx.segment[label.start() :] if label else "") + line[figure.start : figure.end]
    if rejected:
        raw = ""
    up_to = round(high * factor) if high else None
    return PriceFact(
        raw.strip(), amount, code, ctx.period, source, up_to, low, bare, role, spare, keyed
    )


def parse_prices(text: str) -> list[PriceFact]:
    """Суммы текста, которые могут быть ценой самого предмета объявления."""
    return [fact for fact in read_amounts(text) if fact.role is None]


def read_amounts(text: str) -> list[PriceFact]:
    """Все суммы текста, похожие на деньги за предмет, вместе с чужими (`PriceFact.role`).

    Метка над списком («💰 Цены:») относится ко всем строкам списка, пока каждая
    из них содержит цену: цены по этажам и срокам идут именно так.
    """
    found: list[PriceFact] = []
    header: list[PriceFact] = []
    first = True
    carried = under_fee = False
    named: set[int] = set()
    cleaned = expand_compact(clean_text(text[:_MAX_TEXT]))
    for line in cleaned.splitlines():
        if len(line) <= _WINDOW and AGGREGATOR_LINE_RE.match(line):
            continue
        # Хэштег — ярлык, а не текст: «#от10до15млн» — корзина фильтра агрегатора,
        # и читать её как вилку цен значит дать «10 млн» объявлению за 12.
        line = _HASHTAG_RE.sub(lambda tag: " " * len(tag.group()), line)
        here = [
            fact
            for match in islice(AMOUNT_RE.finditer(line), _MAX_PER_LINE)
            if (fact := _fact(line, match, carried=carried, under_fee=under_fee)) is not None
        ]
        # Сумма, которую отверг и словарь сборов (пустой `raw`), метку списку не продлевает.
        priced = any(fact.raw for fact in here)
        if BOT_SUM_RE.match(line):
            here = [replace(fact, role=BOT_SUM) for fact in here]
        elif first and BOT_HEADER_RE.match(line):
            header, here = here, []
        elif header:
            for match in islice(AMOUNT_RE.finditer(line), _MAX_PER_LINE):
                named |= _confirms(line, match)
        first = first and not line.strip()
        found.extend(here)
        stripped = BOUNDARY_RE.sub(" ", line).strip()
        if stripped:
            under_fee = OTHER_BEFORE_RE.match(stripped) is not None
        if stripped and not priced:
            # Метка над списком — строка без цифр: «Цены:», «Условия аренды:».
            # Строка с цифрами, чью сумму отбросил контекст («Плата за
            # управление: 700 000»), метки списку не даёт.
            carried = (
                HEADER_LABEL_RE.search(stripped) is not None
                and not _DIGIT_RE.search(stripped)
                and not INCLUDED_RE.search(stripped)
            )
    return _echoes(header, found, areas_as_money(cleaned) if header else set(), named) + found


def _echoes(
    header: list[PriceFact], body: list[PriceFact], areas: set[int], named: set[int]
) -> list[PriceFact]:
    """Шапка бота «💰 23 500 000 ₫», повторившая из текста сумму с известной чужой ролью.

    Или принявшая за деньги площадь (`areas`): 24.12.2026 так стояли десятки квартир, где
    настоящую аренду продавец набрал цифрами-эмодзи, а бот её не прочёл.

    Бот вынимает сумму из того же текста и роли её не знает. Если ту же сумму текст
    называет и ценой, шапка права. Залог роли не имеет (`price_roles`) и шапку не
    опровергает: он часто равен месяцу аренды.

    Сумму, которую текст ценой не повторил, помечаем ``header``: бот складывает в шапку и
    доход, и пробег, поэтому она уступает любой цене самого текста (`prices._tiers`).
    ``named`` — другие чтения сумм текста (`_confirms`): они её подтверждают.
    """
    priced = {fact.amount for fact in body if fact.role is None}
    disclaimed = {fact.amount for fact in body if fact.role is not None} - priced
    roles = dict.fromkeys(areas - priced, BOT_AREA) | dict.fromkeys(disclaimed, BOT_ECHO)
    return [
        replace(
            fact,
            role=roles.get(fact.amount),
            source=fact.source if fact.amount in priced | named else HEADER,
        )
        for fact in header
    ]
