"""Почти та же карточка: перепост объявления с мелкой правкой текста.

Вход склеивает копии по точному отпечатку текста и по отпечатку без цены
(`pipeline/duplicates.py`). Автор, разнося объявление по чатам, правит мелочи:
«Есть стол» в одном чате, «Стол» в другом, ник в конце — в третьем. Отпечатки
расходятся, и 28.11.2026 один дом ушёл подписке трижды за минуту. Слежению не
нужно доказывать тождество сделки — достаточно не прислать человеку то, что он
только что читал, поэтому здесь сравнивается сам текст.

Перепечатка — второй случай (`is_reprint`). Чат-агрегатор берёт чужое объявление, в
том числе с доски, и ставит сверху свою шапку («цена, модель, год, кубы»), а снизу
хэштег. Числа шапки повторяют числа текста, доля общего падает ниже порога, и
24.12.2026 два мотоцикла ушли подписке дважды: карточка доски и её перепечатка,
пост чата и его перепечатка. Источник здесь не спрашиваем: сравниваются слова,
модель, год и цена.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from difflib import SequenceMatcher
from typing import Any

from sniffer.domain.fingerprint import normalized
from sniffer.domain.listing_identity import IDENTITY_MIN_CHARS, identity_text
from sniffer.domain.text_clean import clean_text

# Порог похожести текстов: копии дома 28.11.2026 похожи больше чем на 0.97.
NEAR_COPY_RATIO = 0.9
_NOISE_RE = re.compile(r"[^\w]+")
_DIGITS_RE = re.compile(r"\d+")


def _normal(text: str) -> str:
    return _NOISE_RE.sub(" ", text.casefold()).strip()


def is_near_copy(left: str, right: str) -> bool:
    """Тексты почти совпадают, а числа в них — те же самые.

    Числа — цена, площадь, этаж, спальни. Агентство пишет разные квартиры по одному
    шаблону, и шаблонный текст совпадает больше чем на 90%, но числа у разных
    квартир разные. А перепост с новой ценой — новость, его стоит прислать.
    """
    a, b = _normal(left), _normal(right)
    if not a or not b or _DIGITS_RE.findall(a) != _DIGITS_RE.findall(b):
        return False
    matcher = SequenceMatcher(None, a, b, autojunk=False)
    return (
        matcher.real_quick_ratio() >= NEAR_COPY_RATIO
        and matcher.quick_ratio() >= NEAR_COPY_RATIO
        and matcher.ratio() >= NEAR_COPY_RATIO
    )


@dataclass(frozen=True, slots=True)
class Offer:
    """Карточка в объёме, нужном сравнению."""

    title: str
    summary: str
    amount: Decimal | None = None
    currency: str | None = None
    attributes: Mapping[str, Any] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return f"{self.title}\n{self.summary}"


def _body(offer: Offer) -> str:
    """Слова объявления без цены.

    Заголовок из чата собран из самого текста и повторяет его; у доски он отдельный,
    и там может стоять то, чего в тексте нет, — цвет, например.
    """
    repeated = set(normalized(offer.title).split()) <= set(normalized(offer.summary).split())
    # `clean_text` первым: разбор цен читает очищенный текст, и сумма с неразрывными
    # пробелами («10 800 000 ₫» в шапке агрегатора) иначе не вырезалась бы.
    return identity_text(clean_text(offer.summary if repeated else offer.text))


def is_reprint(left: Offer, right: Offer) -> bool:
    """Одно объявление целиком стоит внутри другого: та же модель, год и цена.

    Все слова короткого текста идут в длинном в том же порядке, а новых чисел длинный не
    добавляет, кроме года и кубатуры из шапки. Другой цвет или пробег — уже другой
    байк, неизвестная или другая цена — не перепечатка. Кубатура, известная у обеих
    карточек, обязана совпасть.
    """
    if left.amount is None or (left.amount, left.currency) != (right.amount, right.currency):
        return False
    if any(left.attributes.get(key) != right.attributes.get(key) for key in ("model", "year")):
        return False
    volumes = {offer.attributes.get("engine_cc") for offer in (left, right)} - {None}
    if len(volumes) > 1:
        return False
    short, long = sorted((_body(left), _body(right)), key=len)
    if len(short) < IDENTITY_MIN_CHARS:
        return False
    rest = iter(long.split())
    if not all(word in rest for word in short.split()):
        return False
    # Цифры цены тоже свои: запись, которую разбор цен не узнал, остаётся в тексте группами.
    known = {str(number) for number in (*volumes, left.attributes.get("year"))}
    known.update(f"{left.amount:,.0f}".split(","))
    return set(_DIGITS_RE.findall(long)) <= set(_DIGITS_RE.findall(short)) | known


def drop_near_copies[T](
    items: Sequence[T], offers: Sequence[Offer], shown: Sequence[Offer]
) -> list[T]:
    """Карточки без копий уже показанного и без копий друг друга (первая остаётся).

    `offers[i]` — содержание `items[i]`; `shown` — то, что этому клиенту уже поставлено.
    """
    kept: list[T] = []
    seen = list(shown)
    for item, offer in zip(items, offers, strict=True):
        if any(is_near_copy(offer.text, other.text) or is_reprint(offer, other) for other in seen):
            continue
        kept.append(item)
        seen.append(offer)
    return kept
