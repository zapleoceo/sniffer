"""Запись цены со словами вокруг неё: по ней человек проверяет правку, контактов в ней нет.

Прячем с запасом: лишнее многоточие проверке не мешает, а чужой телефон в отчёте — утечка.
Поэтому номером считается любая цепочка из восьми и более цифр, кроме самой цены.
"""

from __future__ import annotations

import re

from sniffer.domain.price_numbers import expand_compact
from sniffer.domain.text_clean import clean_text

_MAX_TEXT = 6_000
_AROUND = 35
_HIDDEN = "…"
_TLD = (
    r"com|net|org|info|biz|vn|ru|рф|su|ua|by|kz|me|io|co|cc|ly|gl|gg|be|app|dev|site|online|"
    r"shop|store|link|club|pro|top|xyz|asia|tv"
)
# Хвост ссылки съедает и цифры через пробел: «zalo.me/0905 123 456».
_PATH = r"\s?/\s?[^\s|<>\"]*(?:(?<=\d)[ .-]\d{2,4}(?!\d))*"
_LINK_RE = re.compile(
    r"[\w.+%-]+@[\w-]+(?:\.[\w-]+)+"  # почта целиком, иначе «ivan@mail.ru» прячется лишь наполовину
    r"|@\s?\w[\w.]*"
    r"|(?:https?|tg|viber|whatsapp)\s?:\s?//\S*"
    rf"|(?<![\w.-])(?:[\w-]+\.)+(?:(?:{_TLD})(?!\w)(?:{_PATH})?|[a-z]{{2,}}{_PATH})",
    re.IGNORECASE,
)
_PHONE_RE = re.compile(r"[+(]*\d(?:[^\w\n]{0,3}\d){7,}")


def _hide(text: str) -> str:
    return _PHONE_RE.sub(_HIDDEN, _LINK_RE.sub(_HIDDEN, text))


def quote(text: str, raw: str) -> str:
    """Цена `raw` и по несколько слов с каждой стороны; контакты заменены многоточием.

    Если цена стоит внутри ссылки или в тексте не нашлась, остаётся одна сумма.
    """
    # Метка («Цена …:») — слова продавца, контакт бывает и в ней; сама сумма — после двоеточия.
    label, colon, money = raw.rpartition(":")
    if not raw:
        return ""
    here = re.compile(rf"(?<!\d){re.escape(raw)}(?!\d)")
    for line in expand_compact(clean_text(text[:_MAX_TEXT])).splitlines():
        links = [found.span() for found in _LINK_RE.finditer(line)]
        for match in here.finditer(line):
            start, end = match.span()
            if any(first < end and start < last for first, last in links):
                continue
            # Прячем до обрезки: половина телефона на телефон уже не похожа.
            left, right = _hide(line[:start])[-_AROUND:], _hide(line[end:])[:_AROUND]
            return " ".join(f"{left}{_hide(label)}{colon}{money}{right}".split())
    return money.strip()
