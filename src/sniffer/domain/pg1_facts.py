"""Ground an exact Yamaha PG-1 marketplace offer without relaxing strict filters.

Only a seller title naming the exact model and Yamaha is evidence for the fallback. Existing
model/brand/body/gearbox contradictions and accessory/comparison titles stop inference. The
manufacturer's 113.7 cc is used only if displacement is missing and no explicit competing
number exists. An existing measured displacement is never replaced by the factory figure.
"""

from __future__ import annotations

import re
import unicodedata
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from sniffer.domain.listing_patch import ListingPatch
from sniffer.domain.motorbike_models import (
    BODY_TYPES,
    BODY_UNDERBONE,
    MOTORBIKE_MODELS,
    PG1_MODEL,
    PG1_ROUNDED_CC,
    PG1_SPEC_CC,
    body_name_pattern,
)
from sniffer.domain.records import Listing

TITLE_SOURCE = "chotot_exact_title"
SPEC_SOURCE = "yamaha_pg1_manufacturer_spec"
TEXT_SOURCE = "offer_text"
PG1_PATCH_KEYS = frozenset(
    {"model", "model_source", "engine_cc", "engine_cc_source", "engine_cc_reported"}
)
# Only exact model tokens; normalize common Unicode typography, not similar codes (PG10).
_DASHES = str.maketrans("‐‑‒–—−", "------")
_PG1 = re.compile(r"(?<!\w)pg[-_ ]?1(?!\w)")
_PG1_ATTRIBUTE = re.compile(r"(?:yamaha[-_ ]+)?pg[-_ ]?1")
_YAMAHA = re.compile(r"\b(?:yamaha|ямаха)\b")
_ACCESSORY_OR_COMPARISON = re.compile(
    r"(?:\b(?:phụ tùng|phụ kiện|linh kiện|đồ chơi|parts?|accessor(?:y|ies)|комплект|запчасти)\s+"
    r"(?:cho|for|для)\b|\b(?:for|dành cho|для)\s+(?:yamaha\s+)?pg[-_ ]?1\b|"
    r"\b(?:vs\.?|compare|so với|сравнение)\b|"
    r"\bpg[-_ ]?1\s+(?:seat|parts?|accessor(?:y|ies)|phụ tùng|phụ kiện|линейка запчастей)\b|"
    r"^(?:(?:bán|mới)\s+)?(?:yên|pô|lốp|ốp|gương|baga|tem|phụ tùng|phụ kiện|"
    r"đồ chơi|linh kiện|parts?|seat|tyre|"
    r"accessor(?:y|ies)|запчасти|сиденье)\b)"
)
# Other named bodies are a contradiction even if a loosely parsed model says PG-1.
_OTHER_BODIES = tuple(
    re.compile(pattern)
    for body in BODY_TYPES
    if body != BODY_UNDERBONE and (pattern := body_name_pattern(body)) is not None
)
_OTHER_UNDERBONES = tuple(
    re.compile(
        entry.pattern or r"\b(?:" + "|".join(re.escape(s) for s in entry.spellings) + r")(?=\d|\b)"
    )
    for entry in MOTORBIKE_MODELS
    if entry.body == BODY_UNDERBONE and entry.slug != PG1_MODEL
)
_CC_NUMBER = re.compile(r"[0-9]{1,5}(?:[.,][0-9]{1,3})?")
_CC_RANGE = re.compile(
    r"(?<!\d)\d{2,4}\s*[-~]\s*\d{2,4}\s*(?:cc|cm[3³]|куб\w*|сс)(?!\w)", re.IGNORECASE
)
_CC_TEXT = re.compile(
    r"(?<![\w.,])([0-9]{2,4}(?:[.,][0-9]{1,3})?)\s*"
    r"(?:cc|cm\s*[3³]|см\s*[3³]|кубик\w*|куб\w*|сс)(?!\w)",
    re.IGNORECASE,
)


def _text(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold().translate(_DASHES)


def _missing(value: object) -> bool:
    # These are absent facts, not conflicting measurements or model names.
    return value is None or (isinstance(value, str) and value.strip().casefold() in ("", "unknown"))


def pg1_alias(value: object) -> bool:
    return isinstance(value, str) and _PG1_ATTRIBUTE.fullmatch(_text(value).strip()) is not None


def confirmed_pg1_title(title: str, attributes: dict[str, Any]) -> bool:
    """Unambiguous title, Yamaha identity, and no conflicting structured body/model facts."""
    title = _text(title)
    if _PG1.search(title) is None or _ACCESSORY_OR_COMPARISON.search(title):
        return False
    brand, model = attributes.get("brand"), attributes.get("model")
    if not _missing(brand) and (not isinstance(brand, str) or _text(brand) != "yamaha"):
        return False
    # The legacy unlisted-model parser could stop at a Unicode hyphen and store just "pg".
    # That fragment is not a contradictory model; exact, branded PG-1 title still grounds it.
    truncated = isinstance(model, str) and _text(model).strip() == "pg"
    if not _missing(model) and not (pg1_alias(model) or truncated):
        return False
    if not (
        _YAMAHA.search(title)
        or (isinstance(brand, str) and _text(brand) == "yamaha")
        or pg1_alias(model)
    ):
        return False
    if any(
        pattern.search(title.replace("-", " ")) for pattern in (*_OTHER_BODIES, *_OTHER_UNDERBONES)
    ):
        return False
    return (
        attributes.get("body_type") in (None, BODY_UNDERBONE)
        and attributes.get("transmission") in (None, "", "unknown", "semi")
        and attributes.get("power") in (None, "", "unknown", "fuel")
    )


def _decimal_cc(value: object) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        return None
    raw = str(value).strip()
    if _CC_NUMBER.fullmatch(raw) is None:
        return None
    try:
        cc = Decimal(raw.replace(",", "."))
    except InvalidOperation:
        return None
    return cc if 1 <= cc <= 10_000 else None


def _round(cc: Decimal) -> int:
    return int(cc.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def pg1_patch(listing: Listing) -> ListingPatch:
    """Idempotent attribute-only patch for a live Chợ Tốt motorbike sale."""
    attrs = listing.attributes
    if (
        listing.source != "chotot"
        or listing.category != "motorbike"
        or listing.deal_type != "sell"
        or not listing.is_active
        or not confirmed_pg1_title(listing.title, attrs)
    ):
        return ListingPatch(outcomes=("pg1.not_confirmed",))
    patch: dict[str, Any] = {}
    if attrs.get("model") != PG1_MODEL:
        patch["model"] = PG1_MODEL
    if attrs.get("model_source") is None:
        patch["model_source"] = TITLE_SOURCE

    raw = attrs.get("engine_cc")
    if _missing(raw):
        # Never substitute the factory figure over explicit seller measurements, including
        # decimal cc. Two different measurements are ambiguous: leave the volume unknown.
        text = _text(f"{listing.title}\n{listing.summary}")
        values = {_decimal_cc(match) for match in _CC_TEXT.findall(text)}
        if _CC_RANGE.search(text):
            values.add(None)
        if len(values) == 1 and (reported := next(iter(values))) is not None:
            patch["engine_cc"] = _round(reported)
            patch["engine_cc_source"] = TEXT_SOURCE
            patch["engine_cc_reported"] = str(reported)
        elif not values:
            patch["engine_cc"] = PG1_ROUNDED_CC
            patch["engine_cc_source"] = SPEC_SOURCE
            patch["engine_cc_reported"] = str(PG1_SPEC_CC)
    elif (reported := _decimal_cc(raw)) is not None and type(raw) is not int:
        # Integer storage is the common SQL contract. Preserve an original decimal value,
        # even if it conflicts with the manufacturer specification; do not infer over it.
        normalized = _round(reported)
        patch["engine_cc"] = normalized
        if reported != normalized and attrs.get("engine_cc_reported") is None:
            patch["engine_cc_reported"] = str(reported)
    return ListingPatch(attributes=patch, outcomes=("pg1.normalized" if patch else "pg1.same",))
