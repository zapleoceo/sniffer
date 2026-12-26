"""Ground an exact Yamaha PG-1 marketplace offer without relaxing strict filters.

A seller title must describe the whole bike, not merely contain its model name. A positive
subject grammar plus vehicle-specific evidence (mileage, registration, or a whole-bike noun)
prevents parts, wanted ads, and comparisons from proving the model. Existing contradictions
stop inference. The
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

TITLE_SOURCE = "chotot_whole_bike_evidence"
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
# Positive seller-title grammar. An arbitrary word before or after the model is not an
# allowed subject/vehicle descriptor, so an unseen accessory cannot pass merely because
# it was missing from a denylist. A bare model name/color is insufficient without proof.
_SALE = r"(?:cần\s+bán|bán|thanh\s+lý|for\s+sale|selling|прода(?:м|ю)|продажа)"
_VEHICLE = r"(?:xe(?:\s+(?:máy|số|mô tô))?|motorbike|motorcycle|мотоцикл|байк)"
_MODEL_SUBJECT = r"(?:(?:yamaha|ямаха)\s+)?pg[-_ ]?1(?!\w)"
_YEAR = r"(?:(?:đời|năm|sản xuất)\s+)?(?:19|20)[0-9]{2}"
_MILEAGE = (
    r"(?:(?:odo|đã đi|mới đi|đã chạy|chạy|đi|пробег)\s*[:=]?\s*)?"
    r"(?:[0-9]{1,3}(?:[., ][0-9]{3})+|[0-9]{1,6})\s*km(?!\w)"
    r"|\bodo\s*[:=]?\s*[0-9]{1,3}k(?!\w)"
)
_DOCS = (
    r"(?:chính chủ|giấy tờ đầy đủ|đầy đủ giấy tờ|đăng ký(?:\s+(?:19|20)[0-9]{2})?|"
    r"bao sang tên|biển(?: số)?\s+[0-9]{2}|с документами)"
)
_COLOR = (
    r"(?:(?:màu|color|цвет)\s+)?(?:vàng|đen|trắng|đỏ|cam|xanh(?:\s+(?:lá|dương|rêu|đen|xám|infinity))?|"
    r"bạc|xám|nâu(?:\s+cát)?|be|yellow|black|white|red|blue|ж[её]лтый|ч[её]рный)"
)
_VARIANT = (
    r"(?:abs|standard|limited|bản tiêu chuẩn|bản giới hạn|phiên bản abs|"
    r"xe mới|xe như mới|xe đẹp|xe nguyên bản|như mới|gần như mới|mới nguyên|"
    r"mới|đẹp|máy zin|zin|nguyên zin|còn bảo hành)"
)
_CC_UNIT = r"(?:cc|cm\s*[3³]|см\s*[3³]|кубик\w*|куб\w*|сс|(?:phân\s+khối|phan\s+khoi))"
_TITLE_CC = r"[0-9]{2,4}(?:[.,][0-9]{1,3})?\s*" + _CC_UNIT
# Common seller shorthand for price and registration locality; these are descriptors,
# not independent whole-bike evidence. Unrecognized accessory nouns still fail the title.
_PRICE = r"[0-9]{1,3}(?:[.,][0-9]{1,3})?\s*(?:tr|triệu)"
_LOCATION = r"(?:nha trang|khánh hòa|bstp|biển số tp|biển số thành phố)"
_TAIL = rf"(?:{_YEAR}|{_MILEAGE}|{_DOCS}|{_COLOR}|{_VARIANT}|{_TITLE_CC}|{_PRICE}|{_LOCATION})"
_TITLE = re.compile(
    rf"^\s*(?:{_SALE}\s+)?(?:(?P<whole>{_VEHICLE})\s+)?{_MODEL_SUBJECT}"
    rf"(?:[\s,;:-]+{_TAIL})*\s*[.!]?\s*$"
)
_VEHICLE_FACT = re.compile(rf"(?:\b{_MILEAGE}|\b{_DOCS}\b)")
# A description can establish the vehicle only after the title passed the positive grammar.
# Later descriptions legitimately mention installed accessories, so never deny them globally.
_SUMMARY_SUBJECT = re.compile(
    rf"^\s*(?:(?:chính chủ\s+)?{_SALE}\s+)?(?:"
    rf"{_VEHICLE}\s+(?:{_MODEL_SUBJECT}|chính chủ|đẹp|mới|zin|nguyên zin|đã đi|đã chạy)"
    rf"|{_MODEL_SUBJECT}(?=\s*(?:$|[,.!;]|{_TAIL}|tại\b)))"
)


_WANTED_SUBJECT = re.compile(
    r"^\s*(?:tìm\s+mua|cần\s+mua|muốn\s+mua|looking\s+to\s+buy|wanted|куплю|ищу|хочу купить)\b"
)


# Contradictory seller intent, not incidental accessory mentions. A seller can list
# installed accessories but cannot explicitly say that the bike itself is not for sale.
_NOT_WHOLE_SALE = re.compile(
    rf"\bkhông\s+bán\s+xe\b|\bchỉ\s+bán\s+(?!{_VEHICLE}\b|{_MODEL_SUBJECT})\w+"
    r"|(?:^|[.;!\n])\s*(?:cần\s+)?cho\s+thuê\b"
)


def _whole_bike_offer(title: str, summary: str) -> bool:
    match = _TITLE.fullmatch(title)
    if match is None or _WANTED_SUBJECT.search(summary) or _NOT_WHOLE_SALE.search(summary):
        return False
    return bool(
        match.group("whole")
        or _VEHICLE_FACT.search(title)
        or (_SUMMARY_SUBJECT.search(summary) and _VEHICLE_FACT.search(summary))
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
_CC_VALUE = r"[0-9]{2,4}(?:[.,][0-9]{1,3})?"
_CC_RANGE_VALUE = rf"{_CC_VALUE}\s*[-~]\s*{_CC_VALUE}"
_CC_RANGE = re.compile(
    rf"(?<![\w.,]){_CC_RANGE_VALUE}\s*{_CC_UNIT}(?!\w)"
    rf"|(?<!\w){_CC_UNIT}\s*[:=]?\s*{_CC_RANGE_VALUE}(?!\w|[.,]\d)"
)
_CC_PREFIX = re.compile(rf"(?<!\w){_CC_UNIT}\s*[:=]?\s*({_CC_VALUE})(?!\w|[.,]\d)")
_CC_SUFFIX = re.compile(rf"(?<![\w.,])({_CC_VALUE})\s*{_CC_UNIT}(?!\w)")


def _reported_cc(*fields: str) -> set[Decimal | None]:
    """Read each field/line independently; a unit-first label owns its measurement."""
    values: set[Decimal | None] = set()
    for field in fields:
        for line in _text(field).splitlines():
            if _CC_RANGE.search(line):
                values.add(None)
            prefixes = list(_CC_PREFIX.finditer(line))
            for match in prefixes:
                number = match.group(1)
                values.add(
                    None if re.fullmatch(r"(?:19|20)[0-9]{2}", number) else _decimal_cc(number)
                )
            for match in _CC_SUFFIX.finditer(line):
                # Unit-first labels take precedence over a preceding production year only.
                # Other differing explicit numbers are ambiguous, not silently overwritten.
                number = match.group(1)
                if re.fullmatch(r"(?:19|20)[0-9]{2}", number):
                    if not any(
                        match.start() < p.end() and p.start() < match.end() for p in prefixes
                    ):
                        values.add(None)
                else:
                    values.add(_decimal_cc(number))
    return values


def _text(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold().translate(_DASHES)


def _missing(value: object) -> bool:
    # These are absent facts, not conflicting measurements or model names.
    return value is None or (isinstance(value, str) and value.strip().casefold() in ("", "unknown"))


def pg1_alias(value: object) -> bool:
    return isinstance(value, str) and _PG1_ATTRIBUTE.fullmatch(_text(value).strip()) is not None


def confirmed_pg1_title(title: str, attributes: dict[str, Any], *, summary: str = "") -> bool:
    """Exact whole-bike title, independent vehicle evidence, no conflicting structured facts."""
    title, summary = _text(title), _text(summary)
    if _PG1.search(title) is None or not _whole_bike_offer(title, summary):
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
        or (
            _SUMMARY_SUBJECT.search(summary)
            and re.match(
                rf"^\s*(?:(?:chính chủ\s+)?{_SALE}\s+)?(?:{_VEHICLE}\s+)?yamaha\s+pg[-_ ]?1(?!\w)",
                summary,
            )
        )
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
        or not confirmed_pg1_title(listing.title, attrs, summary=listing.summary)
    ):
        return ListingPatch(outcomes=("pg1.not_confirmed",))
    patch: dict[str, Any] = {}
    if attrs.get("model") != PG1_MODEL:
        patch["model"] = PG1_MODEL
    if attrs.get("model_source") in (None, "chotot_exact_title"):
        patch["model_source"] = TITLE_SOURCE

    raw = attrs.get("engine_cc")
    if _missing(raw):
        # Never substitute the factory figure over explicit seller measurements, including
        # decimal cc. Two different measurements are ambiguous: leave the volume unknown.
        values = _reported_cc(listing.title, listing.summary)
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
