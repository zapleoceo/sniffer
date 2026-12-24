"""Задача воркера: каждую карточку Telegram-архива и доски Chotot читает модель.

Карточка появляется сразу после бесплатного гейта — поиск не ждёт модели
(`pipeline/archive.py`: «LLM не обязателен для появления карточки»). Следом эта
задача берёт непрочитанные пачкой, свежие первыми, и по вердикту
`verifier.offer_screen` гасит не-товар (обмен валют, услуги, распродажи
списком, спрос) и уточняет у товара категорию, сторону сделки и
характеристики — электро или ДВС, марку, объём, число комнат.

Накопленное до 18.09.2026 чистится той же задачей: у него `screened_at` пуст,
и оно встаёт в очередь за свежим. Отдельной разовой чистки нет — второй код
для той же работы разъехался бы с первым.

Доска — второй экземпляр той же задачи (решение владельца 24.12.2026): своя очередь и
своя пауза, поэтому её отказ не останавливает Telegram. Воркер зовёт его, только когда
Telegram за этот проход ничего не дал (`worker/__main__.py`).

Отказ брокера — не авария. Дневной лимит проекта останавливает задачу до
полуночи UTC (ретрай бюджета не создаёт), а при подписке первой — на десять
минут: лимит считает платный путь, подписку он не останавливает. Нулевой лимит
и иная ошибка — тоже на десять минут: полночь нулевой лимит не пополняет.
Карточка без вердикта остаётся в каталоге как была: проверка улучшает
каталог, а не условие его работы.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import structlog

from sniffer.broker.client import BrokerCapError, BrokerClient, BrokerError
from sniffer.config import get_settings
from sniffer.db.engine import session_scope
from sniffer.db.repositories.listings import ListingRepository
from sniffer.domain.housing_rooms import read_bedrooms, read_total_rooms
from sniffer.domain.passport import Category
from sniffer.domain.records import Listing
from sniffer.pipeline.listing_facts import fact_columns
from sniffer.search.intake_rules import parse_query
from sniffer.search.motorbike_models import MOTORBIKE_BRANDS
from sniffer.sources.chotot_reference import SOURCE_NAME
from sniffer.verifier.offer_screen import (
    SCREEN_BATCH,
    OfferVerdict,
    StructuredBroker,
    screen_offers,
)

log = structlog.get_logger(__name__)

SOURCE = "telegram_archive"
BOARD = SOURCE_NAME
# Пачек за проход: остальные шаги воркера (архив, сопоставление) не должны
# ждать, пока модель дочитает семь тысяч накопленных карточек.
BATCHES_PER_TICK = 2
RETRY_AFTER_S = 600.0
_HOUSING = {Category.APARTMENT.value, Category.ROOM.value, Category.HOUSE.value}


def _monthly_rent(listing: Listing) -> int | None:
    """Месячная аренда карточки в донгах — для пересчёта залога суммой в месяцы."""
    if listing.price_amount is None or listing.price_currency != "VND":
        return None
    return int(listing.price_amount) if listing.price_period == "month" else None


def screened_fields(listing: Listing, verdict: OfferVerdict) -> dict[str, Any]:
    """Вердикт → аргументы `ListingRepository.apply_screen`."""
    note = f"{verdict.kind}/{verdict.category}: {verdict.why}"
    if not verdict.is_offer:
        return {"keep": False, "note": note}
    if listing.source == BOARD:
        # Раздел, продажу и электро/ДВС продавец выбрал на доске сам: это точнее чтения
        # текста, а обход доски ищет снятые объявления по той же категории.
        verdict = replace(
            verdict,
            category=listing.category,
            deal=listing.deal_type,
            power=str(listing.attributes.get("power", verdict.power)),
        )
    if verdict.category == listing.category:
        attributes = dict(listing.attributes)
    else:
        # Предмет сменился — прежние свойства читались под другую категорию:
        # у квартиры не бывает коробки передач. Факты (площадь, залог, срок, год,
        # пробег) тоже читались под старую и пропали бы вместе с ней, поэтому их
        # читаем заново под новую: иначе карточка теряла всё, что воронка успела
        # прочитать (A4a, «Отклонения и риски»).
        text = f"{listing.title}\n{listing.summary}"
        parsed = parse_query(text, default_city=listing.city).attributes
        attributes = dict(
            fact_columns(
                text,
                category=verdict.category,
                deal_type=verdict.deal,
                attributes=parsed,
                city=listing.city,
                monthly_rent=_monthly_rent(listing),
            ).attributes
        )
    if verdict.category == Category.MOTORBIKE.value:
        if verdict.power != "unknown":
            attributes["power"] = verdict.power
        if verdict.brand in MOTORBIKE_BRANDS:
            attributes.setdefault("brand", verdict.brand)
        if verdict.engine_cc is not None:
            attributes.setdefault("engine_cc", verdict.engine_cc)
    else:
        attributes.pop("power", None)
    listing_text = f"{listing.title}\n{listing.summary}"
    explicit_bedrooms = read_bedrooms(listing_text)
    explicit_rooms = read_total_rooms(listing_text)
    if (
        verdict.category in _HOUSING
        and verdict.rooms is not None
        and (explicit_bedrooms is None or explicit_rooms is not None)
    ):
        attributes.setdefault("rooms", verdict.rooms)
    if verdict.category in _HOUSING and (verdict.bedrooms or explicit_bedrooms):
        attributes["bedrooms"] = verdict.bedrooms or explicit_bedrooms
        if explicit_rooms is None:
            attributes.pop("rooms", None)
    if verdict.category in _HOUSING and verdict.zone:
        attributes.setdefault("zone", verdict.zone)
    return {
        "keep": True,
        "note": note,
        "category": verdict.category,
        "deal_type": verdict.deal,
        "attributes": attributes,
        **({"district": verdict.district} if verdict.district and listing.district is None else {}),
    }


Unscreened = Callable[[int], Awaitable[list[Listing]]]
Apply = Callable[[int, dict[str, Any]], Awaitable[None]]
Clock = Callable[[], float]


async def _unscreened(source: str, limit: int) -> list[Listing]:
    async with session_scope() as session:
        return await ListingRepository(session).unscreened(source, limit=limit)


async def _apply(listing_id: int, fields: dict[str, Any]) -> None:
    async with session_scope() as session:
        await ListingRepository(session).apply_screen(listing_id, **fields)
        await session.commit()


def _seconds_to_utc_midnight() -> float:
    now = datetime.now(UTC)
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
    return (midnight - now).total_seconds()


class Screening:
    """Пачки непрочитанных карточек → вердикт модели → каталог."""

    def __init__(
        self,
        source: str = SOURCE,
        *,
        batches: int = BATCHES_PER_TICK,
        broker: StructuredBroker | None = None,
        unscreened: Unscreened | None = None,
        apply: Apply = _apply,
        clock: Clock = time.monotonic,
    ) -> None:
        self._source, self._batches, self._broker = source, batches, broker
        self._unscreened = unscreened or partial(_unscreened, source)
        self._apply, self._clock = apply, clock
        self._paused_until = 0.0

    def _client(self) -> StructuredBroker | None:
        if self._broker is None and get_settings().broker_project_key:
            from sniffer.broker.usage import current_prompt, default_usage_sink

            self._broker = BrokerClient(usage=default_usage_sink, prompt_source=current_prompt)
        return self._broker

    @staticmethod
    def _cap_pause(*, zero_cap: bool) -> float:
        """Пауза после дневного лимита: до полуночи, только если подписки первой нет.

        Нулевой лимит полночь не меняет: ждём, пока снова ответят бесплатные модели.

        Лимит проекта считает платный путь, а не подписку. С подпиской первой отказ
        по лимиту значит лишь, что одна пачка ушла в платный путь (медленный ответ,
        отмена); следующая снова пойдёт подпиской. 28.11.2026 одна отменённая
        попытка Terra в 08:20 UTC остановила проверку до полуночи, хотя подписка
        отвечала, и слежение шло без вердикта.
        """
        if zero_cap or get_settings().broker_primary_model:
            return RETRY_AFTER_S
        return _seconds_to_utc_midnight()

    async def tick(self) -> int:
        """Сколько карточек прочитано за проход."""
        broker = self._client()
        if broker is None or self._clock() < self._paused_until:
            return 0
        done = 0
        for _ in range(self._batches):
            batch = await self._unscreened(SCREEN_BATCH)
            if not batch:
                break
            try:
                verdicts = await screen_offers(
                    [f"{row.title}\n{row.summary}" for row in batch], broker
                )
            except BrokerCapError as exc:
                self._paused_until = self._clock() + self._cap_pause(zero_cap=exc.zero_cap)
                log.warning("screening.cap_reached")
                break
            except (BrokerError, TimeoutError, OSError) as exc:
                self._paused_until = self._clock() + RETRY_AFTER_S
                log.warning("screening.broker_failed", error=f"{type(exc).__name__}: {exc}"[:200])
                break
            done += await self._record(batch, verdicts)
        return done

    async def _record(self, batch: list[Listing], verdicts: list[OfferVerdict | None]) -> int:
        dropped = 0
        for row, verdict in zip(batch, verdicts, strict=True):
            assert row.id is not None
            if verdict is None:
                # Модель номер пропустила. Помечаем прочитанным без изменений,
                # иначе та же пачка вставала бы в голову очереди вечно.
                await self._apply(row.id, {"keep": True, "note": "no_verdict"})
                continue
            fields = screened_fields(row, verdict)
            dropped += 0 if fields["keep"] else 1
            await self._apply(row.id, fields)
        log.info("screening.batch", source=self._source, read=len(batch), dropped=dropped)
        return len(batch)
