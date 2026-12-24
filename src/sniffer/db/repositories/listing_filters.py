"""The one SQL implementation of the strict market filter (`domain.public_catalog.Filters`).

Public search, personal watches and the owner monitor (`subscriptions.hard_filter.strict`)
all narrow listings here, so a bound can not mean one thing in a search and another in a
notification. Strict means strict: an unknown (NULL, absent or malformed) value never passes
a filter that was set, and every bound is inclusive.
"""

from __future__ import annotations

from collections.abc import Collection
from decimal import Decimal
from typing import Any

from sqlalchemy import ColumnElement, Integer, Numeric, Select, and_, case, or_
from sqlalchemy import cast as sql_cast

from sniffer.db.models import Listing, RawMessage
from sniffer.domain.districts import PLACE_BY_SLUG
from sniffer.domain.passport import Category, Currency
from sniffer.domain.public_catalog import Filters
from sniffer.search.motorbike_models import (
    BODY_ELECTRIC,
    MODEL_SLUGS,
    MOTORBIKE_MODELS,
    TRANSMISSION_BY_BODY,
)

BOOL_FIELDS = ("furnished", "balcony")
# attribute -> (stored text that counts as a number, lowest and highest plausible value).
# Anything outside is garbage from a free-text post and is treated as unknown.
NUMBER_FIELDS: dict[str, tuple[str, int, int]] = {
    "rooms": (r"^[0-9]{1,2}$", 0, 30),
    "engine_cc": (r"^[0-9]{1,5}$", 1, 10_000),
    "year": (r"^[0-9]{4}$", 1950, 2100),
}
AREA_PATTERN = r"^[0-9]{1,5}([.][0-9]{1,2})?$"
AREA_MAX = 10_000


def model_slug(name: str) -> str:
    return name.strip().replace("-", "_").replace(" ", "_")


def validate_filters(spec: Filters, models: Collection[str]) -> None:
    if spec.district is not None:
        place = PLACE_BY_SLUG.get(spec.district)
        if place is None or (spec.city is not None and spec.city != place.city):
            raise ValueError("Unknown district for this city; use catalog_guide.")
    if spec.model is not None and model_slug(spec.model) not in models:
        raise ValueError("Unknown catalog model slug; omit the filter to browse.")
    if spec.motorbike_body_model_exceptions is not None and any(
        model_slug(name) not in MODEL_SLUGS for name in spec.motorbike_body_model_exceptions
    ):
        raise ValueError("Unknown motorbike model exception; use catalog_guide.")


def _number(key: str) -> ColumnElement[Any]:
    """The attribute as an integer, or NULL when it is absent or implausible."""
    pattern, low, high = NUMBER_FIELDS[key]
    raw = Listing.attributes[key].astext
    # CASE guards the cast: Postgres may otherwise cast a row the regex would reject.
    value: ColumnElement[Any] = case((raw.op("~")(pattern), sql_cast(raw, Integer)), else_=None)
    return case((value.between(low, high), value), else_=None)


def _area() -> ColumnElement[Any]:
    raw = Listing.attributes["area_m2"].astext
    value: ColumnElement[Any] = case(
        (raw.op("~")(AREA_PATTERN), sql_cast(raw, Numeric)), else_=None
    )
    return case((value.between(Decimal("0.01"), Decimal(AREA_MAX)), value), else_=None)


def _bounds(spec: Filters) -> list[ColumnElement[bool]]:
    conditions: list[ColumnElement[bool]] = []
    for key in NUMBER_FIELDS:
        low, high = getattr(spec, f"min_{key}"), getattr(spec, f"max_{key}")
        if low is not None:
            conditions.append(_number(key) >= low)
        if high is not None:
            conditions.append(_number(key) <= high)
    if spec.min_area_m2 is not None:
        conditions.append(_area() >= Decimal(spec.min_area_m2))
    if spec.max_area_m2 is not None:
        conditions.append(_area() <= Decimal(spec.max_area_m2))
    # No conversion here: a price in another currency is not a price in VND.
    if spec.min_price_vnd is not None or spec.max_price_vnd is not None:
        conditions.append(Listing.price_currency == Currency.VND)
    if spec.min_price_vnd is not None:
        conditions.append(Listing.price_amount >= spec.min_price_vnd)
    if spec.max_price_vnd is not None:
        conditions.append(Listing.price_amount <= spec.max_price_vnd)
    return conditions


def _motorbike_body_types(
    allowed: Collection[str], exceptions: Collection[str]
) -> ColumnElement[bool]:
    """Require positive evidence of a selected body and reject conflicting evidence.

    Older listings often have transmission or a recognized model but no body_type.
    A known scooter model cannot pass even if another attribute says manual.
    Missing evidence is not a free pass, and text/title is never searched here.
    """
    attrs = Listing.attributes
    explicit = attrs["body_type"].astext
    model_body = case(
        {entry.slug: entry.body for entry in MOTORBIKE_MODELS},
        value=attrs["model"].astext,
        else_=None,
    )
    transmission_body = case(
        {transmission: body for body, transmission in TRANSMISSION_BY_BODY.items()},
        value=attrs["transmission"].astext,
        else_=None,
    )
    power_body = case((attrs["power"].astext == "electric", BODY_ELECTRIC), else_=None)
    evidence = (explicit, model_body, transmission_body, power_body)
    regular = and_(
        or_(*(value.in_(allowed) for value in evidence)),
        *(or_(value.is_(None), value.in_(allowed)) for value in evidence),
    )
    if not exceptions:
        return and_(Listing.category == Category.MOTORBIKE, regular)
    # An exception admits only its exact known model, never all of its body class.
    # Conflicting evidence still rejects it, and the other strict bounds still apply.
    named = and_(
        attrs["model"].astext.in_([model_slug(name) for name in exceptions]),
        model_body.is_not(None),
        *(or_(value.is_(None), value == model_body) for value in evidence),
    )
    return and_(Listing.category == Category.MOTORBIKE, or_(regular, named))


def apply_filters(query: Select[Any], spec: Filters, models: Collection[str]) -> Select[Any]:
    """Narrow `query` over listings; `source_reference_only` needs `RawMessage` joined in it."""
    validate_filters(spec, models)
    for column, value in (
        (Listing.city, spec.city),
        (Listing.district, spec.district),
        (Listing.category, spec.category),
        (Listing.deal_type, spec.deal_type),
        (Listing.price_period, spec.price_period),
    ):
        if value is not None:
            query = query.where(column == value)
    if spec.district is not None:
        query = query.where(Listing.city == PLACE_BY_SLUG[spec.district].city)
    if spec.districts is not None:
        query = query.where(Listing.district.in_(spec.districts))
    if spec.source is not None:
        query = query.where(
            Listing.source.in_(
                ("telegram_archive", "archive") if spec.source == "telegram" else ("chotot",)
            )
        )
    if spec.source_reference_only:
        query = query.where(or_(Listing.source == "chotot", RawMessage.origin_kind == "forward"))
    if spec.model is not None:
        query = query.where(Listing.attributes["model"].astext == model_slug(spec.model))
    if spec.motorbike_body_types is not None:
        query = query.where(
            _motorbike_body_types(
                spec.motorbike_body_types, spec.motorbike_body_model_exceptions or []
            )
        )
    for key in BOOL_FIELDS:
        flag = getattr(spec, key)
        if flag is not None:
            query = query.where(Listing.attributes[key].astext == str(flag).lower())
    if spec.separate_kitchen is not None:
        state = "separate" if spec.separate_kitchen else "shared"
        query = query.where(Listing.attributes["kitchen"].astext == state)
    return query.where(*_bounds(spec))
