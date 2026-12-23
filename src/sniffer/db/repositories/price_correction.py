"""Запись правки цены вместе со снимком «как было» и запретом слать карточку.

Всё идёт одной транзакцией вызывающего: нет снимка — нет и правки.
"""

from __future__ import annotations

import json

from sqlalchemy import text

from sniffer.db.repositories.listing_enrichment import ListingEnrichmentRepository
from sniffer.domain.listing_dedup import PRICE_ATTRIBUTES
from sniffer.domain.listing_patch import ListingPatch
from sniffer.domain.records import Listing

ACTION = "price_role"


class PriceCorrectionRepository(ListingEnrichmentRepository):
    async def correct(self, row: Listing, patch: ListingPatch, role: str) -> bool:
        """Поправить цену. `False` — строка успела измениться, ничего не записано."""
        if not await self.apply(row, patch):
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
        # Личные рассылки MCP ищут по всему каталогу после своего старта: карточка с новой
        # ценой впервые прошла бы их фильтр и ушла как «новая». Ссылка сразу считается
        # отправленной. Подписки бота старое не шлют сами (возраст, `worker/price_roles.py`).
        await self._session.execute(
            text(
                "INSERT INTO catalog_watch_delivered (tg_chat_id, canonical_url) "
                "SELECT DISTINCT tg_chat_id, CAST(:url AS text) FROM catalog_watches "
                "ON CONFLICT DO NOTHING"
            ),
            {"url": row.tg_link},
        )
        return True
