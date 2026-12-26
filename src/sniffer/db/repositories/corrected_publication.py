"""Eligibility of a publication whose existing catalog facts were corrected in place."""

from __future__ import annotations

from sqlalchemy import ColumnElement, DateTime, select

from sniffer.db.models import Listing, ListingCleanupEvent

PRICE_CORRECTED = "price_role"
PG1_CORRECTED = "pg1_facts"
CORRECTED_POSTED_AT = "corrected_posted_at"


def corrected_publication(*actions: str) -> ColumnElement[bool]:
    """An old correction is not a new offer; a genuinely later repost remains eligible."""
    return (
        select(ListingCleanupEvent.id)
        .where(ListingCleanupEvent.listing_id == Listing.id)
        .where(ListingCleanupEvent.action.in_(actions))
        .where(
            ListingCleanupEvent.before[CORRECTED_POSTED_AT].astext.cast(DateTime(timezone=True))
            >= Listing.posted_at
        )
        .correlate(Listing)
        .exists()
    )
