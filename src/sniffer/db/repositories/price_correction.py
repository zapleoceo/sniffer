"""Запись правки цены вместе со снимком «как было».

Всё идёт одной транзакцией вызывающего: нет снимка — нет и правки. Снимок — ещё и
служебная отметка: по ней мониторы не считают исправленную старую карточку новой
(`catalog_watches.next_listing`). Квитанции доставки правка не трогает.
"""

from __future__ import annotations

import json

from sqlalchemy import select, text

from sniffer.db import models
from sniffer.db.mappers import to_listing
from sniffer.db.repositories.listing_enrichment import ListingEnrichmentRepository
from sniffer.domain.listing_dedup import PRICE_ATTRIBUTES
from sniffer.domain.listing_patch import ListingPatch, ListingWithText
from sniffer.domain.records import Listing

ACTION = "price_role"


class PriceCorrectionRepository(ListingEnrichmentRepository):
    async def one(self, source: str, listing_id: int) -> ListingWithText | None:
        """Активная карточка источника с текстом; `None` — такой нет."""
        row = (
            await self._session.execute(
                select(models.Listing, models.RawMessage.text)
                .outerjoin(models.RawMessage, models.Listing.raw_message_id == models.RawMessage.id)
                .where(
                    models.Listing.id == listing_id,
                    models.Listing.source == source,
                    models.Listing.is_active.is_(True),
                )
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        return ListingWithText(to_listing(row[0]), row[1]) if row is not None else None

    async def correct(self, item: ListingWithText, patch: ListingPatch, role: str) -> bool:
        """Поправить цену. `False` — карточка или текст успели измениться, записи нет."""
        row = item.listing
        # Карточку сторожит сравнение в UPDATE, а текст — чужая таблица: держим его строку
        # до конца транзакции, иначе он сменился бы между сверкой и записью.
        current = await self._session.scalar(
            text("SELECT text FROM raw_messages WHERE id = :id FOR SHARE"),
            {"id": row.raw_message_id},
        )
        if current is None or current != item.text or not await self.apply(row, patch):
            return False
        before = {
            "price_amount": str(row.price_amount),
            "price_currency": row.price_currency,
            "price_period": row.price_period,
            "attributes": {k: v for k, v in row.attributes.items() if k in PRICE_ATTRIBUTES},
            "role": role,
        }
        await self._session.execute(
            text(
                "INSERT INTO listing_cleanup_events (listing_id, action, before) "
                "VALUES (:id, :action, CAST(:before AS jsonb))"
            ),
            {"id": row.id, "action": ACTION, "before": json.dumps(before, ensure_ascii=False)},
        )
        return True
