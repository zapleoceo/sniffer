"""Формулировка клиента → паспорт, без модели.

Работает всегда: когда брокер лежит, когда исчерпан дневной cap и когда ключа
просто нет. Разбирает три вещи, которые определяют выдачу, — намерение,
категорию и город, — плюс бюджет, марку, модель и коробку передач.

Часть фактов не сказана словом, а следует из другого: категория и коробка
следуют из модели, марка — тоже. Выведенное ложится ТОЛЬКО на пустое место:
сказанное клиентом главнее любой таблицы.

Почему это не дублирует `pipeline.gate` и `search.vocabulary`. Гейт читает
объявление продавца и обязан ловить бренды и модели; словарь рынка отвечает на
вопрос «какими словами торгуют». Здесь третье знание: какими словами клиент
формулирует запрос — с падежными окончаниями («квартиру», «в Нячанге»),
разговорным «двушка» и глаголами со своей стороны сделки. Совпадение текста
местами есть, знание разное.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from sniffer.domain.districts import PLACES, ZONE_PHRASES, ZONE_WORDS
from sniffer.domain.housing_rooms import SPELLED_ROOM_NUMBERS, read_bedrooms, read_total_rooms
from sniffer.domain.passport import (
    RENTED_CATEGORIES,
    Category,
    Intent,
    Passport,
    PassportStatus,
)
from sniffer.search.budget_rules import parse_budget
from sniffer.search.engine_size import cc_glued_to_name, read_engine_size, without_engine_cc
from sniffer.search.housing_preferences import KEY as HOUSING_PREFERENCES_KEY
from sniffer.search.housing_preferences import updates as housing_preference_updates
from sniffer.search.market_terms import ALL_CITY_NAMES, ATTRIBUTE_TERMS, LangTerms
from sniffer.search.motorbike_models import BODY_SCOOTER, MOTORBIKE_BRANDS
from sniffer.search.rooms import read_rooms
from sniffer.search.vocabulary import (
    brand_category,
    category_hints,
    city_variants,
    model_brand,
    model_category,
    model_engine_cc,
    model_named_in,
    model_transmission,
)

# Порядок значим: побеждает первое совпадение. «Ищу квартиру в аренду» — это
# аренда, а не покупка, поэтому глаголы сделки идут раньше общего «ищу».
_INTENT_RULES: tuple[tuple[Intent, re.Pattern[str]], ...] = (
    (Intent.SELL, re.compile(r"\b(?:прода(?:м|ю|ть)|sell|for\s?sale)\b", re.IGNORECASE)),
    # «сдаётся»/«сдается» — так пишут объявления, а не клиенты; разбор читает
    # и те и другие (конвейер архива берёт сторону сделки отсюда же).
    (
        Intent.RENT_OUT,
        re.compile(r"\b(?:сда(?:м|ю|ть|[её]тся)|cho\s?thuê)\b", re.IGNORECASE),
    ),
    (
        Intent.RENT,
        # «прокат»/«напрокат» — это тоже аренда: «прокат скутера» клиент хочет
        # взять, а не купить. Раньше без них он получал intent=buy, и отсев
        # проката (`relevance._is_rental_offer`) выбрасывал ровно те лоты, что
        # ему нужны. Слова здесь — про сторону КЛИЕНТА; в тексте ЛОТА «прокат»
        # метит оффер аренды (`market_terms.RENTAL_STEMS`), и это другое знание.
        re.compile(
            r"\b(?:сни(?:му|мать)|снять|аренд\w*|в\s?аренду|прокат\w*|напрокат"
            r"|rent|to\s?let|thuê)\b",
            re.IGNORECASE,
        ),
    ),
    (
        Intent.BUY,
        re.compile(r"\b(?:куп(?:лю|ить)|покупк\w*|buy|purchase)\b", re.IGNORECASE),
    ),
)

# «Ищу», «нужен», «подскажите» намеренно НЕ считаются намерением: они говорят,
# что клиент ищет, но не говорят, покупает он или снимает. Различает их
# категория — квартиру в Нячанге снимают, скутер берут себе.

# Клиент пишет с окончаниями, поэтому `\w*` почти везде. Порядок тоже значим:
# «байк» разговорно мотоцикл, а не велосипед, и мотоциклы проверяются первыми.
_CATEGORY_RULES: tuple[tuple[Category, re.Pattern[str]], ...] = (
    (
        Category.MOTORBIKE,
        re.compile(
            r"\b(?:скутер\w*|байк\w*|мотобайк\w*|мотоцикл\w*|мопед\w*|мотак\w*"
            # Опечатки в САМОМ слове категории — из журнала бота (03.09.2026):
            # «найди мне моцокил 200 кубиков», «нужен потоцикл 250 кубиков
            # минимум». Не узнав их, бот терял категорию целиком и спрашивал
            # «что ищем?» у человека, который её только что назвал.
            #
            # Список, а не поиск похожего: расстояние правок узнало бы и
            # «мотокросс», и «моторолер», а цена ложной категории — выдача не
            # того предмета. Здесь ровно две формы, обе встречены живьём;
            # третья добавляется, когда встретится третья.
            r"|моцокил\w*|потоцикл\w*"
            r"|scooter|motorbike|moto|xe\s?máy|xe\s?ga)\b",
            re.IGNORECASE,
        ),
    ),
    (
        Category.BICYCLE,
        # «велик(?!олеп)»: «великолепный вид» — не велосипед.
        re.compile(r"\b(?:велосипед\w*|велик(?!олеп)\w*|bicycle|xe\s?đạp)\b", re.IGNORECASE),
    ),
    (
        Category.APARTMENT,
        # «жильё»/«жилье» — самый общий вид жилья, поэтому оно ведёт в APARTMENT:
        # «жильё посуточно», «сниму жильё до 15 млн». `жиль[еёяю]` — только формы
        # слова «жильё» (жилье/жилья/жилью/жильём); «жилой»/«жилец» через «о»/«ц»
        # не ловятся, а APARTMENT стоит раньше ROOM/HOUSE, поэтому «жильё» с ними
        # не спорит.
        re.compile(
            r"\b(?:квартир\w*|апартамент\w*|апарт|жиль[еёяю]\w*|студи\w*|однушк\w*"
            r"|двушк\w*|тр[её]шк\w*|apartment|studio|căn\s?hộ|chung\s?cư)\b",
            re.IGNORECASE,
        ),
    ),
    # «комнат(?!н)»: «1-комнатная квартира» — квартира, а не комната.
    (Category.ROOM, re.compile(r"\b(?:комнат(?!н)\w*|room|phòng)\b", re.IGNORECASE)),
    (
        Category.HOUSE,
        re.compile(r"\b(?:дом|дома|домик\w*|вилл\w*|house|villa|nhà)\b", re.IGNORECASE),
    ),
    (
        Category.CAR,
        re.compile(r"\b(?:машин\w*|автомобил\w*|авто|car|ô\s?tô)\b", re.IGNORECASE),
    ),
)

# Марка приезжает в `attributes` и оттуда попадает первым запросом в шаблонный
# план: пишется она одинаково на всех трёх языках рынка.
#
# Здесь ТОЛЬКО производители. Модели лежат отдельной таблицей
# (`motorbike_models`), и разделение это не косметическое: пока оба списка были
# одним, побеждало первое совпадение regex — «honda lead» читалось как «honda»,
# модель терялась, план уходил по всем Хондам, и клиент, просивший Lead,
# получал Airblade (жалоба владельца 02.09.2026).
_BRAND_RE = re.compile(r"\b(?:" + "|".join(MOTORBIKE_BRANDS) + r")\b", re.IGNORECASE)
_BRAND_ALIASES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("honda", re.compile(r"\bхонд(?:а|у|ы|е|ой)?\b", re.IGNORECASE)),
    ("yamaha", re.compile(r"\bямах(?:а|у|и|е|ой)?\b", re.IGNORECASE)),
)

# An unfamiliar model is still a model when the client writes it immediately
# after a known manufacturer.  The market catalogue is open-ended; the table in
# motorbike_models enriches known names, it must not erase names it has not seen.
_MODEL_WORD_RE = re.compile(r"[a-z][a-z0-9-]+", re.IGNORECASE)
_MODEL_TAIL_STOP = frozenset(
    {
        "at",
        "automatic",
        "bike",
        "black",
        "blue",
        "cc",
        "for",
        "in",
        "manual",
        "motorbike",
        "nha",
        "da",
        "hoi",
        "scooter",
        "green",
        "red",
        "to",
        "usd",
        "vnd",
        "white",
        "with",
        "without",
    }
)

# Буквы, которыми кончается русское слово в именительном падеже и не кончается в
# косвенном: «механика» → «механику». Прибавляемое окончание добирает `\w*`, а
# ЗАМЕНЯЕМОЕ — нет, поэтому у кириллического слова хвост отбрасывается. Тот же
# приём, что у «й» в названии города; здесь список шире, потому что слова
# словаря рынка — существительные и прилагательные, а не одни топонимы.
_CYRILLIC_ENDING = "аяоёеиыуюэьй"
_MIN_STEM = 4


@dataclass(frozen=True, slots=True)
class _AttributeRule:
    """Одно написание одного значения атрибута: чей он, что значит и как пишется."""

    category: Category
    attribute: str
    value: str
    term: str
    pattern: re.Pattern[str]


def _term_pattern(term: str) -> re.Pattern[str]:
    """Слово рынка → как его пишет клиент: «автомат» ловит и «на автомате»."""
    head, _, tail = term.rpartition(" ")
    if _cyrillic(tail) and len(tail) > _MIN_STEM and tail[-1] in _CYRILLIC_ENDING:
        tail = tail[:-1]
    # Пробел в термине значит «пробел здесь может быть, а может не быть» — та же
    # дисциплина, что у написаний модели («air blade» и «airblade» — одно имя).
    escaped = re.escape(f"{head} {tail}" if head else tail).replace(r"\ ", r"\s*")
    return re.compile(rf"\b{escaped}\w*", re.IGNORECASE)


def _cyrillic(word: str) -> bool:
    return any("а" <= letter.lower() <= "я" or letter.lower() == "ё" for letter in word)


def _rules(
    category: Category, attribute: str, values: dict[str, LangTerms]
) -> list[_AttributeRule]:
    return [
        _AttributeRule(category, attribute, value, term, _term_pattern(term))
        for value, langs in values.items()
        for terms in langs.values()
        for term in terms
    ]


# Слова значений атрибутов НЕ переписаны здесь вторым списком: «автомат»,
# «вариатор», «tay ga», «côn tay» — то же знание, которым коробка ищется в тексте
# объявления, и разъехаться двум копиям негде. Разница только в окончаниях, и её
# добирает `_term_pattern`.
#
# Плоский кортеж, отсортированный по ДЛИНЕ написания: «полуавтомат» содержит
# «автомат», «semi-automatic» содержит «automatic», и решать, что назвал клиент,
# обязано написание, а не порядок строк в таблице (то же правило, что у моделей).
_ATTRIBUTE_RULES: tuple[_AttributeRule, ...] = tuple(
    sorted(
        (
            rule
            for category, attributes in ATTRIBUTE_TERMS.items()
            for attribute, values in attributes.items()
            for rule in _rules(category, attribute, values)
        ),
        key=lambda rule: (-len(rule.term), rule.term),
    )
)


def _city_pattern(slug: str) -> re.Pattern[str]:
    """Город ищем написаниями из справочника, а не слагом: клиент пишет «в Нячанге»."""
    alternatives = "|".join(
        re.escape(_city_stem(name)).replace(r"\ ", r"\s?") for name in city_variants(slug)
    )
    # `\w*` — падежное окончание: «Нячанг», «Нячанге», «Нячанга».
    return re.compile(rf"\b(?:{alternatives})\w*", re.IGNORECASE)


def _city_stem(name: str) -> str:
    """Отрезаем «й»: в косвенном падеже его нет («Ханой» → «в Ханое»).

    Только «й» и только на конце: остальные названия рынка склоняются
    прибавлением окончания, которое добирает `\\w*`.
    """
    return name.removesuffix("й") if len(name) > 3 else name


# Узнаём и те города, где не ищем: город, оставшийся неузнанным, подставляется
# городом по умолчанию, и запрос про Хойан становится неотличим от повтора
# запроса про Нячанг. Отказ искать — ответ, молчаливая подмена города — нет.
_CITY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (slug, _city_pattern(slug)) for slug in ALL_CITY_NAMES
)

# Жильё в Нячанге снимают, а не покупают — знание общее с конвейером архива и
# лежит в домене (`RENTED_CATEGORIES`). Для транспорта симметрично — берут себе.

# У жилья свой набор атрибутов — мебель, вид на море, число комнат, — и его
# извлекают только для жилых категорий. Совпадает с `RENTED_CATEGORIES` не
# случайно (то же жильё), но знание разное: там «это снимают», здесь «у этого
# такие атрибуты», и завтра они могут разойтись (гараж покупают, а комнаты у
# него есть). Число комнат гейтится этим кортежем; мебель и вид на море — своей
# таблицей (`ATTRIBUTE_TERMS` заводит их под теми же категориями).
_HOUSING_CATEGORIES = (Category.APARTMENT, Category.ROOM, Category.HOUSE)

MAX_QUERY_CHARS = 500
_SCOOTER_RE = re.compile(r"\b(?:скутер\w*|scooters?|xe\s+(?:tay\s+)?ga)\b", re.IGNORECASE)
# «не скутер» — отрицание проверяется ПЕРЕД тем, как слово «скутер» выставит
# кузов. Живой отказ 04.09.2026: «хочу именно мотоцикл, не скутер» → бот ставил
# body_type=скутер и transmission=automatic (слово «скутер» в тексте есть, а «не»
# никто не смотрел) и показывал ровно скутеры — обратное просьбе.
_NOT_SCOOTER_RE = re.compile(r"\bне\s+(?:скутер\w*|scooters?|xe\s+(?:tay\s+)?ga)\b", re.IGNORECASE)


def parse_query(text: str, *, default_city: str = "", infer_pg1_engine: bool = True) -> Passport:
    """Разбор без ввода-вывода: те же слова дают тот же паспорт всегда."""
    query = " ".join(text.split())[:MAX_QUERY_CHARS]
    intent = detect_intent(query)
    said = detect_category(query)
    city = detect_city(query)
    # Модель ищется тем, что назвал КЛИЕНТ: у жилья моделей нет, и «сниму
    # квартиру Vision» — это название дома. Выведи категорию раньше, и таблица
    # начала бы читать сама себя.
    model = detect_model(query, said)
    # Марка ищется по СКАЗАННОЙ клиентом категории, а не по выведенной: она сама
    # участвует в выводе категории ниже, и брать выведенную значило бы дать
    # таблице прочитать саму себя. Для мотобайка это одно и то же (все модели
    # мотобайковые), но порядок обязан быть честным.
    brand = detect_brand(query, said)
    if model is None:
        model = detect_unlisted_model(query, said, brand)
    # Категория следует из модели ИЛИ марки, но ложится только на пустое место —
    # та же дисциплина, что у коробки: сказанное клиентом главнее выведенного.
    # Модель точнее марки, поэтому раньше неё; все марки рынка мотобайковые, и
    # «yamaha» без иных слов — мотобайк (иначе в выдачу лезла даже квартира).
    category = said or model_category(model) or brand_category(brand)
    # «Электробайк», «xe điện» — сами по себе мотобайк: электро бывает только у
    # него (живой отказ 18.09.2026: «сниму электробайк» без категории — ноль).
    if category is None and detect_power(query) == "electric":
        category = Category.MOTORBIKE
    if intent is None:
        intent = Intent.RENT if category in RENTED_CATEGORIES else Intent.BUY

    attributes: dict[str, Any] = {}
    # Объём двигателя вынимается ПЕРВЫМ и вырезается из текста: «200 кубиков»
    # и «до 200» отличаются одним словом после числа, и разбор бюджета обязан
    # его не увидеть. Живой отказ 01.09.2026 — «200 кубиков» стали бюджетом в
    # 200000 VND (семь долларов), и поиск, разумеется, не нашёл ничего.
    engine = read_engine_size(query)
    if engine is not None:
        attributes["engine_cc"] = engine.value
        # Направление несём, только когда оно не точка: «exact» — прежнее
        # поведение (полоса ±band в relevance), и хранить его незачем, иначе
        # каждый разбор без направления менял бы форму паспорта.
        if engine.direction != "exact":
            attributes["engine_cc_dir"] = engine.direction
    budget = parse_budget(without_engine_cc(query), intent=intent)
    if model:
        attributes["model"] = model
        # Объём из числа, прижатого к имени семейства: «z300» → 300. Только на
        # пустое место — сказанное клиентом словом («до 200 кубиков») главнее.
        #
        # Без этого Z300 и Z900 давали ОДИН паспорт (модель `z`, объёма нет), и
        # клиент, назвавший триста, получал девятисотые. Сторона лота это число
        # читала всегда (`listing_cc_values`), сторона клиента — нет; асимметрия
        # и была дефектом. У модели с объёмом в таблице (скутеры: «Lead — это
        # 110») ничего не меняется: там объём известен и прижатого числа нет.
        if infer_pg1_engine and "engine_cc" not in attributes and model == "pg_1":
            # The exact PG-1 model has 113.7 cc (rounded to the integer contract).
            # Other model families are not exact and must not supply a default.
            attributes["engine_cc"] = model_engine_cc(model)
        if "engine_cc" not in attributes:
            glued = cc_glued_to_name(query, model)
            if glued is not None:
                attributes["engine_cc"] = glued
    if brand:
        attributes["brand"] = brand
    transmission = detect_transmission(query, category)
    if transmission:
        attributes["transmission"] = transmission
    if category is Category.MOTORBIKE and _NOT_SCOOTER_RE.search(query):
        # «Мотоцикл, НЕ скутер» — клиент хочет механику, а не вариатор. Механика
        # отсекает автоматы, то есть скутеры (полуавтомат-underbone — серая зона,
        # но «мотоцикл» в разговоре это con tay). Кузов-скутер не ставим.
        attributes.setdefault("transmission", "manual")
    elif category is Category.MOTORBIKE and _SCOOTER_RE.search(query):
        # «Скутер» уже называет и кузов, и способ переключения. Спрашивать
        # после этого «автомат или механика?» — заставлять клиента повторяться.
        attributes["body_type"] = BODY_SCOOTER
        attributes.setdefault("transmission", "automatic")
    power = detect_power(query, category)
    if power:
        attributes["power"] = power
    papers = detect_papers(query, category)
    if papers:
        attributes["papers"] = papers
    # Атрибуты жилья — категорийно, а не ветвлением: у байка свой набор
    # (коробка, документы, объём), у жилья свой. Для транспорта функция вернёт
    # пусто, потому что мебели и комнат у мотобайка нет в его таблице.
    attributes.update(detect_housing_attributes(query, category))
    preferences = housing_preference_updates(query, category)
    if preferences:
        attributes[HOUSING_PREFERENCES_KEY] = {
            key: value for key, value in preferences.items() if value is not None
        }

    known_city = city or default_city or None
    districts = (
        _query_districts(query, known_city)
        if category in _HOUSING_CATEGORIES or category is None
        else []
    )
    return Passport(
        intent=intent,
        category=category,
        city=known_city,
        districts=districts,
        budget=budget,
        attributes=with_model_facts(attributes),
        raw_query=query,
        confidence=_confidence(category, city, budget.max),
        missing_fields=_missing(category, city, budget.max),
        status=PassportStatus.READY if category and known_city else PassportStatus.DRAFT,
    )


def _query_districts(text: str, city: str | None) -> list[str]:
    """Expand a named city zone to the existing listing district slugs.

    A zone is not one district: northern listings are stored under individual
    wards, complexes and streets, so the broad `bac_nha_trang` slug alone would
    silently discard most of them.
    """
    if city not in (None, "nha_trang"):
        return []
    folded = text.casefold().replace("ё", "е")
    zones = [
        zone
        for zone, phrase in ZONE_PHRASES.items()
        if re.search(phrase, folded)
        or re.search(rf"\bрайон\s*[:\-]?\s*(?:{ZONE_WORDS[zone]})(?![\w-])", folded)
        or re.search(
            rf"\bрайон\s+(?:поменяй|измени|замени)\s+на\s+(?:{ZONE_WORDS[zone]})(?![\w-])",
            folded,
        )
    ]
    if len(zones) != 1:
        return []
    return sorted(
        place.slug for place in PLACES if place.city == "nha_trang" and place.zone == zones[0]
    )


def detect_intent(text: str) -> Intent | None:
    for intent, pattern in _INTENT_RULES:
        if pattern.search(text):
            return intent
    return None


def detect_category(text: str) -> Category | None:
    """Категория, названная клиентом словом. Порядок правил значим (см. выше).

    Это разбор ЗАПРОСА. Категорию текста объявления читает `category_of` —
    другим правилом, потому что у продавца заголовок и обстановка, а у клиента
    одна фраза.
    """
    for category, pattern in _CATEGORY_RULES:
        if pattern.search(text):
            # «Дом, минимум 2 комнаты»: the room count describes the house.
            # A bare «комната в доме» still names a room, not a whole house.
            if category is Category.ROOM and read_rooms(text) is not None:
                if any(
                    kind is Category.HOUSE and house_pattern.search(text)
                    for kind, house_pattern in _CATEGORY_RULES
                ):
                    return Category.HOUSE
            return category
    return None


def detect_brand(text: str, category: Category | None = None) -> str | None:
    """Марка техники. Пишется одинаково на всех трёх языках рынка.

    Названа прямо — берём названное. Названа только модель — марка следует из
    таблицы: «лид» без слова «honda» это всё равно Honda, и спрашивать об этом
    клиента незачем.
    """
    found = _BRAND_RE.search(text)
    if found is not None:
        return found.group(0).lower()
    for brand, pattern in _BRAND_ALIASES:
        if pattern.search(text):
            return brand
    return model_brand(detect_model(text, category))


def detect_unlisted_model(text: str, category: Category | None, brand: str | None) -> str | None:
    """Return a grounded model written after an explicit motorbike brand.

    This is deliberately narrower than free-form entity extraction: it covers
    the common market form ``Honda Zoomer`` without turning a year, city or
    property name into a vehicle model.  The semantic intake handles other word
    orders; both paths retain only words which are present in the client text.
    """
    if brand is None or category not in (None, Category.MOTORBIKE):
        return None
    match = _BRAND_RE.search(text)
    if match is None:
        alias = next(
            (
                found
                for name, pattern in _BRAND_ALIASES
                if name == brand and (found := pattern.search(text))
            ),
            None,
        )
        match = alias
    if match is None:
        return None
    tail = text[match.end() :].lstrip(" ,:-/\t")
    words: list[str] = []
    position = 0
    for found in _MODEL_WORD_RE.finditer(tail):
        # Punctuation/whitespace is fine, but another language word or number
        # between model tokens ends the model phrase.
        between = tail[position : found.start()]
        if not words and found.start() != 0:
            break
        if position and between.strip(" -_/\t"):
            break
        word = found.group(0).casefold()
        if word in _MODEL_TAIL_STOP or word.isdigit():
            break
        words.append(word)
        position = found.end()
        if len(words) == 3:
            break
    return "_".join(words) or None


def grounded_model(value: object, text: str, category: Category | None) -> str | None:
    """Normalise a model answer only when the client actually named it."""
    raw = " ".join(str(value or "").split()).casefold()
    known = detect_model(raw, category)
    if known is not None:
        return known
    if category is not Category.MOTORBIKE or not raw:
        return None
    brand = detect_brand(text, category)
    if brand and raw.startswith(f"{brand} "):
        raw = raw[len(brand) + 1 :]
    words = _MODEL_WORD_RE.findall(raw)
    if not 1 <= len(words) <= 3 or " ".join(words) != raw:
        return None
    candidate = "_".join(word.casefold() for word in words)
    haystack = re.sub(r"[^\w]+", " ", text.casefold()).strip()
    phrase = candidate.replace("_", " ")
    return candidate if re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", haystack) else None


def detect_model(text: str, category: Category | None = None) -> str | None:
    """Модель техники: «honda lead» → `lead`, «нужен лид» → тоже `lead`.

    Порядок совпадений здесь не решает ничего (`models_named_in` выбирает по
    длине написания) — в отличие от прежнего разбора, где марка и модель лежали
    одним списком и побеждало первое совпадение.

    Категорию спрашивает таблица, а не ветка в коде: у жилья моделей нет, и
    «квартира Vision» — это название дома. Неизвестная категория читает весь
    модельный ряд: «honda lead» без слова «скутер» — обычная формулировка.

    Незнакомая модель остаётся неузнанной, и это осознанный предел: таблица
    короткая намеренно, а неузнанная модель возвращает прежнее поведение —
    поиск по марке.
    """
    return model_named_in(category, text)


def category_of(text: str) -> Category | None:
    """Категория текста ЛОТА — тем же детектором, что поставил её карточке.

    Воронка берёт категорию карточки из `vocabulary.category_hints` (слово рынка,
    марка, модель — по позиции первого упоминания). Отбор выдачи обязан читать
    лот так же: пока здесь стоял разбор КЛИЕНТСКОГО запроса, «Продам Honda Lead,
    доставлю к квартире» карточкой была байком, а отбором — квартирой, и выдача
    мотобайков её выбрасывала. Разбор запроса знает ещё слова клиента (опечатки,
    «мотак», «двушка») — он запасной путь, когда словарь рынка молчит.

    Модель ищется с учётом слова: у листинга «студия Vision Tower» первой названа
    студия, и «Vision» там имя дома, а не Honda.
    """
    named = category_hints(text)
    if named:
        return named[0]
    said = detect_category(text)
    return said or model_category(detect_model(text, said))


def detect_transmission(text: str, category: Category | None = None) -> str | None:
    """Коробка, названная словом: «скутер автомат», «на механике», «tay ga», «xe số».

    Слова берутся из словаря рынка (`ATTRIBUTE_TERMS`) — второго списка здесь
    нет намеренно: это то же знание, которым коробка ищется в тексте объявления,
    и две копии однажды разъедутся. Разъезд не гипотетический: пока разбор
    ответов держал свой список, «xe số» значило в нём механику, а в словаре
    рынка — полуавтомат, и заметить это по тексту было нельзя.

    Категорию спрашивает таблица, а не ветка в коде: у жилья коробки нет,
    поэтому «квартира со стиральной машиной автомат» ничего не заполняет.
    Неизвестная категория читает все, какие есть, — та же дисциплина, что у
    модели: на вопрос «автомат или механика?» клиент отвечает одним словом, и
    категории в этом слове нет.
    """
    return _attribute_named_in(category, "transmission", text)


# Марки, у которых на рынке Нячанга бензиновых байков нет вовсе: назвать их —
# значит назвать электро. VinFast выпускал и бензиновые (до 2019), но на снимке
# базы 18.09.2026 все 26 карточек VinFast — электро (Evo, Klara, Feliz, Vero).
ELECTRIC_BRANDS_RE = re.compile(r"\b(?:vinfast|yadea|pega|dibao|dat\s?bike|selex)\b", re.IGNORECASE)
# «электро» словом отдельно или через дефис: «электро-скутер», «хочу электро».
# Слитное продолжение («электростартер») сюда не попадает — `\b` после «о».
_ELECTRIC_WORD_RE = re.compile(r"\bэлектро(?:\b|-)", re.IGNORECASE)
# Вольтаж батареи — «72V», «60 в»: у бензинового байка его в объявлении не пишут.
_VOLTAGE_RE = re.compile(r"\b(?:48|60|72|96)\s?(?:v|в)\b", re.IGNORECASE)


def detect_power(text: str, category: Category | None = None) -> str | None:
    """Электро или ДВС: словом («электробайк», «xe điện», «бензин»), иначе по
    электро-марке или вольтажу. Молчание — `None`, а не «бензин»: умолчание
    выбирает запрос (`domain.passport.default_attributes`), не разбор текста.
    """
    if category not in (None, Category.MOTORBIKE):
        return None
    named = _attribute_named_in(Category.MOTORBIKE, "power", text)
    if named:
        return named
    if (
        ELECTRIC_BRANDS_RE.search(text)
        or _VOLTAGE_RE.search(text)
        or _ELECTRIC_WORD_RE.search(text)
    ):
        return "electric"
    return None


def detect_papers(text: str, category: Category | None = None) -> str | None:
    """Документы, названные словом: «блюкарт», «синяя карта», «giấy tờ đầy đủ».

    Мягкий сигнал, а не фильтр, и это осознанно: продавец без блюкарта об этом
    обычно молчит, «нет документов» в объявлении почти не пишут. Жёсткий отсев по
    документам оставил бы клиента с пустой выдачей вместо той, где документные
    лоты просто выше. Поэтому `papers` в паспорте поднимает балл лота с блюкартом
    (`relevance._attribute_fit`), но чужую карточку не выбрасывает — в отличие от
    марки и коробки. Кому нужно строго «только с документами» — это deal_breaker,
    отдельный механизм (passport.md).

    Слова — из того же словаря рынка (`PAPERS_WORDS` через `ATTRIBUTE_TERMS`),
    которым документы узнаются и в тексте объявления: разъехаться двум копиям
    негде.
    """
    return _attribute_named_in(category, "papers", text)


def detect_rooms(text: str, category: Category | None = None) -> int | None:
    """Число комнат из запроса: «студию»→1, «2 спальни»→2, «трёшку»→3.

    Категорию спрашивает членство в жилье, а не ветка на каждый атрибут: у
    транспорта комнат нет, поэтому «мотоцикл на 2 передачи» их не заводит.
    Голое число комнатой не считается — читает его `rooms.read_rooms`, где и
    записано, почему «2» без слова это ещё не две комнаты.
    """
    if category not in _HOUSING_CATEGORIES:
        return None
    return read_rooms(text)


def detect_housing_attributes(text: str, category: Category | None) -> dict[str, Any]:
    """Атрибуты жилья, названные в запросе: число комнат, мебель, вид на море.

    Пусто для нежилой категории — набор атрибутов принадлежит категории, как у
    мотобайка (коробка, документы). Мебель и вид на море берутся из словаря
    рынка (`ATTRIBUTE_TERMS`) тем же `_attribute_named_in`, что и коробка: слова
    там лежат под жилыми категориями один раз (ссылкой), второго списка нет.
    Булев атрибут в паспорте — `True`/`False`, а в словаре ключ строкой; сводит
    их `== "true"`, как и на стороне лота (`vocabulary.attribute_terms`).
    """
    if category not in _HOUSING_CATEGORIES:
        return {}
    found: dict[str, Any] = {}
    rooms = detect_rooms(text, category)
    if rooms is not None:
        found["rooms"] = rooms
        if re.search(
            r"(?:\b(?:минимум|миримум|не\s+менее|от)\s*(?:\d+|"
            + "|".join(SPELLED_ROOM_NUMBERS)
            + r")\s*(?:комнат|спал)\w*|"
            r"\b\d+\s*\+?\s*(?:комнат|спал)\w*\s*(?:минимум|миримум|и\s+более))",
            text,
            re.IGNORECASE,
        ):
            found["rooms_min"] = True
    bedrooms = read_bedrooms(text)
    if bedrooms is not None:
        found["bedrooms"] = bedrooms
        # Legacy read_rooms accepts "4 спальни" as a room count. Keep total
        # rooms only when the source actually states a total separately.
        if read_total_rooms(text) is None:
            found.pop("rooms", None)
            found.pop("rooms_min", None)
    furnished = _attribute_named_in(category, "furnished", text)
    if furnished is not None:
        found["furnished"] = furnished == "true"
    if _attribute_named_in(category, "sea_view", text) == "true":
        found["sea_view"] = True
    # The listing extractor already records balcony as true/false/unknown.
    # Do not turn a bare mention following a negation into a positive wish.
    if re.search(r"\b(?:балкон\w*|balcon\w*)\b", text, re.IGNORECASE):
        if re.search(r"\b(?:без|no|without)\s+(?:балкон\w*|balcon\w*)", text, re.I):
            found["balcony"] = False
        elif not re.search(
            r"(?:балкон\w*\s+(?:необязател\w*|не\s+(?:обязател\w*|важ\w*|нуж\w*))|"
            r"балкон\w*\s+нет\s+в\s+требованиях|"
            r"балкон\w*[^.!?]{0,60}(?:желател\w*|не\s+обязател\w*)|"
            r"не\s+нуж\w*\s+балкон\w*)",
            text,
            re.I,
        ):
            found["balcony"] = True
    if furnished is None and re.search(
        r"\b(?:(?:с|и)\s+мебелью|нужн\w*[^.!?]{0,100}\bмебель)\b", text, re.I
    ):
        found["furnished"] = True
    return found


def _attribute_named_in(category: Category | None, attribute: str, text: str) -> str | None:
    """Значение атрибута, названное в тексте. Длинное написание побеждает."""
    for rule in _ATTRIBUTE_RULES:
        if rule.attribute != attribute or (category is not None and rule.category is not category):
            continue
        if rule.pattern.search(text):
            return rule.value
    return None


def with_model_facts(attributes: dict[str, Any]) -> dict[str, Any]:
    """Что следует из названной модели: марка и коробка передач.

    Выводится ТОЛЬКО на пустое место — та же дисциплина, что у объёма
    двигателя: сказанное клиентом главнее выведенного. «Lead на механике» —
    заведомо несуществующий байк, но спорить с клиентом не наше дело: он увидит
    выдачу и поправит её кнопкой.

    Живёт одной функцией, потому что путей к паспорту два — правила и ответ
    модели. Вывод, сделанный только в одном из них, — дефект, заметный лишь на
    боевом пути с работающим брокером.
    """
    model = str(attributes.get("model") or "")
    if not model:
        return attributes
    derived = {"brand": model_brand(model), "transmission": model_transmission(model)}
    return {**{key: value for key, value in derived.items() if value is not None}, **attributes}


def detect_city(text: str) -> str | None:
    for slug, pattern in _CITY_RULES:
        if pattern.search(text):
            return slug
    return None


def _confidence(category: Category | None, city: str | None, budget_max: float | None) -> float:
    """Уверенность эвристики принципиально скромная: она читает слова, не смысл."""
    found = sum(value is not None for value in (category, city, budget_max))
    return round(0.25 + 0.15 * found, 2)


def _missing(category: Category | None, city: str | None, budget_max: float | None) -> list[str]:
    """Чего клиент не сказал. Подставленное по умолчанию считается несказанным."""
    checks = (("category", category), ("city", city), ("budget.max", budget_max))
    return [field for field, value in checks if value is None]
