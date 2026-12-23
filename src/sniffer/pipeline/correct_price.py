"""Правка накопленной цены, которая оказалась чужой суммой (`domain/price_roles.py`).

Проход догона (`enrich_price`) правдоподобное значение не трогает: две правдоподобные
суммы разошлись — выбор мог быть осознанным. Здесь условие другое и строже: сам текст
доказывает, что лежащая в базе сумма — расход, цена нового, взнос или слагаемое шапки
бота, и нигде не называет её ценой. Такую карточку правим: доказанная цена, если она в
тексте есть, иначе «неизвестно». Всё остальное — в том числе цена, которой в тексте нет
вовсе (она приехала с более свежей копии, `pipeline/duplicates.py`), — остаётся.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC

from sniffer.domain.listing_patch import ListingPatch
from sniffer.domain.price_facts import PriceFact, read_amounts
from sniffer.domain.price_roles import BOT_ECHO, BOT_SUM
from sniffer.domain.prices import parse_price
from sniffer.domain.records import Listing
from sniffer.pipeline.enrich_price import PRICE_ATTRIBUTES
from sniffer.pipeline.listing_price import price_columns

TO_PRICE = "price_role.to_price"
TO_UNKNOWN = "price_role.to_unknown"
_BOT_ROLES = frozenset({BOT_SUM, BOT_ECHO})


@dataclass(frozen=True, slots=True)
class Correction:
    """Что записать и почему: роль суммы, которая лежала в колонке цены."""

    patch: ListingPatch
    role: str


def _amounts(fact: PriceFact) -> set[int]:
    """Все значения, которые могла дать эта запись: голое «19.500» — тысячи или миллионы."""
    values = {round(fact.value * scale) for scale in (1_000, 1_000_000)} if fact.bare else set()
    return values | {fact.amount} | ({fact.up_to} if fact.up_to else set())


def wrong_role(listing: Listing, text: str) -> str | None:
    """Роль, по которой сумма карточки — не цена; `None` — текст этого не доказывает."""
    if listing.price_amount is None or listing.price_currency != "VND":
        return None
    old, role = int(listing.price_amount), None
    for fact in read_amounts(text):
        if fact.currency != "VND" or old not in _amounts(fact):
            continue
        if fact.role is None:
            return None
        if role is None or role in _BOT_ROLES:
            # Роль из текста говорит больше, чем «это слагаемое шапки».
            role = fact.role
    return role


def correct_price(listing: Listing, text: str) -> Correction | None:
    """Правка карточки или `None`, если её цена не опровергнута."""
    role = wrong_role(listing, text)
    if role is None:
        return None
    found = parse_price(text, category=listing.category, deal_type=listing.deal_type)
    new = price_columns(found, listing.deal_type)
    held = PRICE_ATTRIBUTES & set(listing.attributes)
    stale = tuple(sorted(held - set(new.attributes)))
    columns = {
        "price_amount": new.amount,
        "price_currency": new.currency,
        "price_period": new.period,
    }
    outcome = TO_UNKNOWN if new.amount is None else TO_PRICE
    return Correction(ListingPatch(columns, new.attributes, (outcome,), stale), role)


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
