"""Почти та же карточка: перепост объявления с мелкой правкой текста.

Вход склеивает копии по точному отпечатку текста и по отпечатку без цены
(`pipeline/duplicates.py`). Автор, разнося объявление по чатам, правит мелочи:
«Есть стол» в одном чате, «Стол» в другом, ник в конце — в третьем. Отпечатки
расходятся, и 28.11.2026 один дом ушёл подписке трижды за минуту. Слежению не
нужно доказывать тождество сделки — достаточно не прислать человеку то, что он
только что читал, поэтому здесь сравнивается сам текст.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from difflib import SequenceMatcher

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


def drop_near_copies[T](items: Sequence[T], texts: Sequence[str], shown: Sequence[str]) -> list[T]:
    """Карточки без копий уже показанного и без копий друг друга (первая остаётся).

    `texts[i]` — текст `items[i]`; `shown` — тексты, уже отправленные этой подписке.
    """
    kept: list[T] = []
    seen = list(shown)
    for item, text in zip(items, texts, strict=True):
        if any(is_near_copy(text, other) for other in seen):
            continue
        kept.append(item)
        seen.append(text)
    return kept
