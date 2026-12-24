"""MCP returns market facts, not original message text or arbitrary metadata."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from sniffer.domain.districts import PLACE_BY_SLUG
from sniffer.domain.passport import Category, Currency, PricePeriod

MotorbikeBodyType = Literal["tay_ga", "xe_so", "con_tay", "xe_dien"]
Deal = Literal["sell", "rent_out", "wanted"]
Source = Literal["telegram", "chotot"]
SourceEvidence = Literal["marketplace_post", "telegram_forward_origin", "telegram_observed"]
Cursor = Annotated[int, Field(gt=0, le=2**63 - 1)]
Amount = Annotated[int, Field(ge=0, le=10**12)]
PageSize = Annotated[int, Field(ge=1, le=50)]
Slug = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
ModelName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_ -]{0,39}$")]
Count = Annotated[int, Field(ge=0, le=30)]
EngineCc = Annotated[int, Field(ge=1, le=10_000)]
Year = Annotated[int, Field(ge=1950, le=2100)]
Area = Annotated[int, Field(ge=1, le=10_000)]
# Two-sided filters `min_<name>` / `max_<name>`: both ends inclusive, either may be omitted.
RANGES = ("price_vnd", "engine_cc", "year", "area_m2", "rooms")


class Filters(BaseModel):
    """One filter contract for public search, personal watches and the strict owner monitor.

    Every condition is strict: a listing whose fact is unknown never passes a filter on that fact.
    """

    model_config = ConfigDict(extra="forbid")

    city: Slug | None = None
    district: Slug | None = None
    districts: Annotated[list[Slug], Field(max_length=12)] | None = None
    category: Category | None = None
    deal_type: Deal | None = None
    source: Source | None = None
    source_reference_only: bool = False
    min_price_vnd: Amount | None = None
    max_price_vnd: Amount | None = None
    price_period: PricePeriod | None = None
    model: ModelName | None = None
    motorbike_body_types: (
        Annotated[list[MotorbikeBodyType], Field(min_length=1, max_length=4)] | None
    ) = None
    motorbike_body_model_exceptions: (
        Annotated[list[ModelName], Field(min_length=1, max_length=12)] | None
    ) = None
    min_engine_cc: EngineCc | None = None
    max_engine_cc: EngineCc | None = None
    min_year: Year | None = None
    max_year: Year | None = None
    min_area_m2: Area | None = None
    max_area_m2: Area | None = None
    min_rooms: Count | None = None
    max_rooms: Count | None = None
    furnished: bool | None = None
    balcony: bool | None = None
    separate_kitchen: bool | None = None

    @model_validator(mode="after")
    def check_ranges(self) -> Self:
        for name in RANGES:
            low, high = getattr(self, f"min_{name}"), getattr(self, f"max_{name}")
            if low is not None and high is not None and low > high:
                raise ValueError(f"min_{name} exceeds max_{name}")
        return self

    @model_validator(mode="after")
    def check_motorbike_body_types(self) -> Self:
        if self.motorbike_body_types is not None:
            if self.category not in (None, Category.MOTORBIKE):
                raise ValueError("motorbike_body_types requires the motorbike category")
            self.motorbike_body_types = sorted(set(self.motorbike_body_types))
        if self.motorbike_body_model_exceptions is not None:
            if self.motorbike_body_types is None:
                raise ValueError("motorbike_body_model_exceptions requires motorbike_body_types")
            self.motorbike_body_model_exceptions = sorted(set(self.motorbike_body_model_exceptions))
        return self

    @model_validator(mode="after")
    def check_districts(self) -> Self:
        if self.districts is None:
            return self
        if self.district is not None:
            raise ValueError("Use district or districts, not both.")
        if not self.districts:
            raise ValueError("Provide at least one district or omit districts.")
        for name in self.districts:
            place = PLACE_BY_SLUG.get(name)
            if place is None or place.city != self.city:
                raise ValueError("Unknown district for this city; use catalog_guide.")
        self.districts = sorted(set(self.districts))
        return self


class PublicListing(BaseModel):
    id: int
    category: Category
    city: str
    district: str | None
    deal_type: Deal
    price_amount: Decimal | None
    price_currency: Currency | None
    price_period: PricePeriod | None
    source: Source
    source_evidence: SourceEvidence = "telegram_observed"
    url: str
    posted_at: datetime
    rooms: int | None = None
    area_m2: float | None = None
    furnished: bool | None = None
    balcony: bool | None = None
    separate_kitchen: bool | None = None
    model: str | None = None
    engine_cc: int | None = None
    year: int | None = None


class Page(BaseModel):
    items: list[PublicListing]
    next_before_id: int | None


class Location(BaseModel):
    slug: str
    name: str
    city: str


class CatalogGuide(BaseModel):
    cities: dict[str, str]
    districts: list[Location]
    models: list[str]
    categories: list[Category]
    deal_types: list[Deal]
    sources: list[Source]
