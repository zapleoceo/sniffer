"""Запись правки цены вместе со снимком «как было».

Всё идёт одной транзакцией вызывающего: нет снимка — нет и правки. Снимок — ещё и
служебная отметка: по ней мониторы не считают исправленную старую карточку новой
(`catalog_watches.next_listing`). Отметка помнит, какую ПУБЛИКАЦИЮ правили
(`POSTED_AT`), и глушит только её: перевыложенное объявление — уже новость. Квитанции
доставки правка не трогает.
"""

from __future__ import annotations

import json
from datetime import timedelta

from sqlalchemy import ColumnElement, func, select, text

from sniffer.db import models
from sniffer.db.mappers import to_listing
from sniffer.db.repositories.corrected_publication import CORRECTED_POSTED_AT as POSTED_AT
from sniffer.db.repositories.corrected_publication import PRICE_CORRECTED as ACTION
from sniffer.db.repositories.listing_enrichment import ListingEnrichmentRepository
from sniffer.domain.listing_dedup import PRICE_ATTRIBUTES
from sniffer.domain.listing_patch import ListingPatch, ListingWithText
from sniffer.domain.records import Listing


def _same_old_post(row: Listing, min_age: timedelta) -> list[ColumnElement[bool]]:
    """Условия UPDATE: та же действующая публикация, и ей не меньше `min_age`.

    Общий сторож догона их не смотрит: верность патча от них не зависит. Здесь зависит
    отметка: перепост меняет `posted_at` при том же тексте и цене, и правка по прежнему
    чтению заглушила бы свежее объявление. Возраст считают часы базы в момент записи.
    """
    table = models.Listing
    return [
        table.source == row.source,
        table.is_active.is_(True),
        table.posted_at == row.posted_at,
        table.posted_at < func.now() - min_age,
    ]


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

    async def correct(
        self, item: ListingWithText, patch: ListingPatch, role: str, *, min_age: timedelta
    ) -> bool:
        """Поправить цену. `False` — карточку правили, перевыложили или погасили, записи нет."""
        row = item.listing
        # Карточку сторожит сравнение в UPDATE, а текст — чужая таблица: держим его строку
        # до конца транзакции, иначе он сменился бы между сверкой и записью.
        current = await self._session.scalar(
            text("SELECT text FROM raw_messages WHERE id = :id FOR SHARE"),
            {"id": row.raw_message_id},
        )
        if current is None or current != item.text:
            return False
        if not await self.apply(row, patch, *_same_old_post(row, min_age)):
            return False
        before = {
            "price_amount": str(row.price_amount) if row.price_amount is not None else None,
            "price_currency": row.price_currency,
            "price_period": row.price_period,
            "attributes": {k: v for k, v in row.attributes.items() if k in PRICE_ATTRIBUTES},
            "role": role,
            POSTED_AT: row.posted_at.isoformat(),
        }
        await self._session.execute(
            text(
                "INSERT INTO listing_cleanup_events (listing_id, action, before) "
                "VALUES (:id, :action, CAST(:before AS jsonb))"
            ),
            {"id": row.id, "action": ACTION, "before": json.dumps(before, ensure_ascii=False)},
        )
        return True
