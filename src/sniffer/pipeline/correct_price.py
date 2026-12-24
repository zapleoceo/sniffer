"""Правка накопленной цены, которая оказалась чужой суммой (`domain/price_roles.py`).

Проход догона (`enrich_price`) правдоподобное значение не трогает: две правдоподобные
суммы разошлись — выбор мог быть осознанным. Здесь условие другое и строже: сам текст
доказывает, что лежащая в базе сумма — расход, цена нового, взнос или слагаемое шапки
бота, и нигде не называет её ценой. Такую карточку правим: доказанная цена, если она в
тексте есть, иначе «неизвестно». У продажи поправимы ещё две вещи, и только на доказанную
цену, единственную в тексте: колонка пуста (`MISSING`) или в ней сумма, за которую такое не продают
(`OUT_OF_BOUNDS`: квартира «за 8,5 млн» — это её месячная аренда). Всё остальное — в том
числе цена, которой в тексте нет вовсе (она приехала с более свежей копии,
`pipeline/duplicates.py`), — остаётся.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC

from sniffer.domain.listing_patch import ListingPatch
from sniffer.domain.price_bounds import price_bounds
from sniffer.domain.price_facts import HEADER, PriceFact, read_amounts
from sniffer.domain.price_quote import quote
from sniffer.domain.price_roles import BOT_AREA, BOT_ECHO, BOT_ODD, BOT_SUM
from sniffer.domain.prices import parse_price, possible_prices
from sniffer.domain.records import Listing
from sniffer.pipeline.enrich_price import PRICE_ATTRIBUTES
from sniffer.pipeline.listing_price import price_columns

TO_PRICE = "price_role.to_price"
TO_UNKNOWN = "price_role.to_unknown"
_BOT_ROLES = frozenset({BOT_SUM, BOT_ECHO, BOT_AREA, BOT_ODD})
# Не роли сумм, а причины правки карточки ПРОДАЖИ.
MISSING = "missing"  # цены в карточке нет, а текст её называет
OUT_OF_BOUNDS = "out_of_bounds"  # в карточке сумма, за которую такое не продают


@dataclass(frozen=True, slots=True)
class Correction:
    """Что записать и почему: роль суммы, которая лежала в колонке цены."""

    patch: ListingPatch
    role: str
    evidence: str = ""  # запись цены и слова вокруг неё, для глаз


def _amounts(fact: PriceFact) -> set[int]:
    """Все значения, которые могла дать эта запись: голое «19.500» — тысячи или миллионы."""
    values = {round(fact.value * scale) for scale in (1_000, 1_000_000)} if fact.bare else set()
    return values | {n for n in (fact.amount, fact.up_to, fact.spare) if n}


def wrong_role(listing: Listing, text: str, found: PriceFact | None = None) -> str | None:
    """Роль, по которой сумма карточки — не цена; `None` — текст этого не доказывает.

    `found` — цена, которую называет сам текст: рядом с ней другая сумма шапки бота не цена.
    """
    own = found is not None and found.source != HEADER
    if listing.price_amount is None or listing.price_currency != "VND":
        return None
    old, role = int(listing.price_amount), None
    for fact in read_amounts(text):
        if fact.currency != "VND" or old not in _amounts(fact):
            continue
        odd = own and fact.source == HEADER
        if fact.role is None and not odd:
            return None
        if role is None or role in _BOT_ROLES:
            # Роль из текста говорит больше, чем «это слагаемое шапки».
            role = fact.role or BOT_ODD
    return role


def _sale_gap(listing: Listing, text: str) -> str | None:
    """Карточка продажи без цены или с суммой вне границ категории (месячная аренда, взнос).

    Прежняя сумма здесь текстом не опровергнута, поэтому и новая должна быть бесспорной:
    два дома, вилка или цена «при ранней оплате» рядом с обычной — выбор человека.
    """
    if listing.deal_type != "sell":
        return None
    if len(possible_prices(text, category=listing.category, deal_type="sell")) != 1:
        return None
    if listing.price_amount is None:
        return MISSING
    bounds = price_bounds(listing.category, listing.deal_type)
    if bounds is None or bounds[0] <= listing.price_amount <= bounds[1]:
        return None
    return OUT_OF_BOUNDS


def correct_price(listing: Listing, text: str) -> Correction | None:
    """Правка карточки или `None`, если её цена не опровергнута."""
    found = parse_price(text, category=listing.category, deal_type=listing.deal_type)
    new = price_columns(found, listing.deal_type)
    role = wrong_role(listing, text, found if new.amount is not None else None)
    if role is None and new.amount is not None:
        role = _sale_gap(listing, text)
    if role is None:
        return None
    held = PRICE_ATTRIBUTES & set(listing.attributes)
    stale = tuple(sorted(held - set(new.attributes)))
    columns = {
        "price_amount": new.amount,
        "price_currency": new.currency,
        "price_period": new.period,
    }
    raw = quote(text, found.raw) if found is not None and new.amount is not None else ""
    outcome = TO_UNKNOWN if new.amount is None else TO_PRICE
    return Correction(ListingPatch(columns, new.attributes, (outcome,), stale), role, raw)


def approval(listing: Listing, text: str, correction: Correction) -> str:
    """`<id>:<отпечаток>` — то, что человек одобряет: именно эта правка этой карточки.

    В отпечатке всё, от чего правка зависит: публикация (источник, время, действует ли),
    лежащая цена, исходный текст и новое значение.
    Изменилось что-то одно — одобрение недействительно.
    """
    held = {k: listing.attributes[k] for k in sorted(PRICE_ATTRIBUTES & set(listing.attributes))}
    parts = [
        listing.id,
        listing.source,
        listing.is_active,
        listing.posted_at.astimezone(UTC).isoformat(),
        str(listing.price_amount),
        listing.price_currency,
        listing.price_period,
        held,
        text,
        correction.role,
        dict(correction.patch.columns),
        dict(correction.patch.attributes),
    ]
    raw = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return f"{listing.id}:{hashlib.sha256(raw.encode()).hexdigest()[:12]}"
