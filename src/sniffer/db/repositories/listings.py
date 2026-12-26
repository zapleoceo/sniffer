"""Карточки предложений."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import Integer, Select, Table, and_, case, func, or_, select, update
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import insert as pg_insert

from sniffer.db import models
from sniffer.db.mappers import to_listing
from sniffer.db.repositories.base import Repository
from sniffer.db.repositories.corrected_publication import PG1_CORRECTED, corrected_publication
from sniffer.db.repositories.listing_cleanup import (
    StaleBatch,
    StaleListingCleanup,
    StaleOverview,
)
from sniffer.db.repositories.listing_filters import apply_filters
from sniffer.domain.listing_state import (
    REASON_EXPIRED,
    REASON_SCREEN,
    REASON_SUPERSEDED,
    listing_cutoff,
)
from sniffer.domain.model_key import model_aliases
from sniffer.domain.public_catalog import Filters
from sniffer.domain.records import Listing, MatchFilter


def deactivation(reason: str) -> dict[str, Any]:
    """Значения колонок для снятия карточки: флаг, время и причина всегда вместе."""
    return {"is_active": False, "deactivated_at": func.now(), "deactivated_reason": reason}


class ListingRepository(Repository):
    _REPLACEABLE_FIELDS = (
        "raw_message_id",
        "source",
        "external_id",
        "seller_id",
        "deal_type",
        "category",
        "city",
        "district",
        "title",
        "summary",
        "price_amount",
        "price_currency",
        "price_period",
        "price_usd_month",
        "attributes",
        "tg_link",
        "lang",
        "confidence",
        "posted_at",
        "is_active",
    )

    async def add(self, listing: Listing) -> Listing:
        """Вставка карточки. Возвращает её же с проставленным `id`.

        Одно сырое сообщение даёт ровно одну карточку — это `UNIQUE
        (raw_message_id)` в схеме. Повторное извлечение по тому же сообщению
        упрётся в него, и это правильно: молча дублировать карточку хуже, чем
        упасть на повторе.
        """
        row = models.Listing(
            raw_message_id=listing.raw_message_id,
            source=listing.source,
            external_id=listing.external_id,
            seller_id=listing.seller_id,
            deal_type=listing.deal_type,
            category=listing.category,
            city=listing.city,
            district=listing.district,
            title=listing.title,
            summary=listing.summary,
            price_amount=listing.price_amount,
            price_currency=listing.price_currency,
            price_period=listing.price_period,
            price_usd_month=listing.price_usd_month,
            attributes=dict(listing.attributes),
            tg_link=listing.tg_link,
            lang=listing.lang,
            confidence=listing.confidence,
            posted_at=listing.posted_at,
            is_active=listing.is_active,
        )
        self._session.add(row)
        await self._session.flush()
        return to_listing(row)

    async def upsert_external(self, listing: Listing) -> bool:
        """Сохранить находку живого источника один раз."""
        if not listing.external_id:
            return False
        table = cast(Table, models.Listing.__table__)
        values = {
            "raw_message_id": None,
            "source": listing.source,
            "external_id": listing.external_id,
            "deal_type": listing.deal_type,
            "category": listing.category,
            "city": listing.city,
            "title": listing.title,
            "summary": listing.summary,
            "price_amount": listing.price_amount,
            "price_currency": listing.price_currency,
            "price_period": listing.price_period,
            "attributes": dict(listing.attributes),
            "tg_link": listing.tg_link,
            "lang": listing.lang,
            "confidence": listing.confidence,
            "posted_at": listing.posted_at,
            "is_active": listing.is_active,
        }
        result = await self._session.execute(
            pg_insert(table)
            .values(**values)
            .on_conflict_do_nothing(index_elements=["source", "external_id"])
            .returning(table.c.id)
        )
        return result.scalar_one_or_none() is not None

    async def match(
        self,
        spec: MatchFilter,
        *,
        after_id: int = 0,
        before_id: int | None = None,
        limit: int = 50,
    ) -> list[Listing]:
        """Карточки под условия подписки, начиная с `after_id` и строго до `before_id`.

        Курсор по `id`, а не по времени: воркер идёт по подпискам и обязан
        двигаться вперёд ровно один раз по каждой карточке. По времени это не
        получается — две карточки одной секунды либо повторятся, либо
        потеряются, смотря какое сравнение выбрать.

        Условия те же, что у `search_catalog` (`_filtered`): свойства паспорта отбираются
        здесь же, как у диалога, — иначе слежение и поиск спорили бы о критериях (D3).
        """
        statement = _filtered(spec).where(
            models.Listing.id > after_id, ~corrected_publication(PG1_CORRECTED)
        )
        if before_id is not None:
            statement = statement.where(models.Listing.id < before_id)
        rows = await self._session.scalars(statement.order_by(models.Listing.id).limit(limit))
        return [to_listing(row) for row in rows]

    async def strictly_matching(
        self, ids: Collection[int], spec: Filters, *, model_slugs: Collection[str]
    ) -> set[int]:
        """Какие из карточек `ids` проходят строгий фильтр: неизвестное значение — отказ.

        Тот же SQL, что у публичного поиска и личных рассылок (`listing_filters`): своё
        условие здесь однажды разошлось бы с ним на границе диапазона.
        """
        query = select(models.Listing.id).where(models.Listing.id.in_(ids))
        return set(await self._session.scalars(apply_filters(query, spec, model_slugs)))

    async def first_unready_id(self, *, after_id: int, verdict_before: datetime) -> int | None:
        """Наименьший `id` карточки, которой ещё нельзя доверять, — среди ВСЕХ карточек.

        Условия подписки (категория, сделка, свойства) здесь нарочно не применяются:
        ИИ-проверка и перекатегоризация меняют ровно эти поля, и карточка, пока
        неподходящая, после смены категории стала бы подходящей — а курсор к тому
        времени уже ушёл бы за неё, и она потерялась бы навсегда (ревью Opus, P5).
        Цена — задержка не дольше `VERDICT_WAIT` у всех слотов сразу.

        Доверять можно карточке, о которой модель-проверяющая уже высказалась
        (`screened_at`), вердикта по которой слежение не ждёт (не из архива Telegram), либо которая
        ждёт вердикта дольше срока: ИИ-проверка гасит ~16% новых карточек Telegram, и
        слежение, не дожидаясь её, слало бы клиенту «обмен валют» (D9). Курсор встанет
        перед такой карточкой и вернётся к ней, когда вердикт появится или срок выйдет.
        """
        found = await self._session.scalar(
            unready_statement(after_id=after_id, verdict_before=verdict_before)
        )
        return int(found) if found is not None else None

    async def search_catalog(self, spec: MatchFilter, *, limit: int = 100) -> list[Listing]:
        """Свежая страница собственного каталога для разового поиска.

        Свойства паспорта отбираются здесь, а не только после `LIMIT`: иначе
        Lead трёхнедельной давности не попадал бы в сотню свежайших мотобайков
        и для клиента не существовал бы. Дисциплина та же, что у отбора выдачи
        (`search/relevance.py`): известное свойство обязано совпасть,
        неизвестное — не мешает, модель требует положительного совпадения.
        """
        rows = await self._session.scalars(
            _filtered(spec)
            .order_by(models.Listing.posted_at.desc(), models.Listing.id.desc())
            .limit(limit)
        )
        return [to_listing(row) for row in rows]

    async def max_id(self) -> int:
        """Верхняя граница курсора: докуда подписке имеет смысл догонять."""
        return int(await self._session.scalar(select(func.max(models.Listing.id))) or 0)

    async def get(self, listing_id: int) -> Listing | None:
        row = await self._session.get(models.Listing, listing_id)
        return to_listing(row) if row is not None else None

    async def get_by_raw_message(self, raw_message_id: int) -> Listing | None:
        """Извлекали ли уже эту карточку — проверка перед повторным вызовом LLM."""
        row = await self._session.scalar(
            select(models.Listing).where(models.Listing.raw_message_id == raw_message_id)
        )
        return to_listing(row) if row is not None else None

    async def get_by_fingerprint(self, text_hash: str, *, besides: int) -> Listing | None:
        """Return the active canonical card for another copy of the same advert."""
        result = await self._session.execute(
            select(models.Listing, models.RawMessage.posted_at)
            .join(models.RawMessage, models.Listing.raw_message_id == models.RawMessage.id)
            .where(
                models.RawMessage.text_hash == text_hash,
                models.RawMessage.id != besides,
                models.Listing.is_active.is_(True),
            )
            .order_by(models.Listing.posted_at.desc(), models.Listing.id.desc())
            .limit(1)
        )
        row = result.one_or_none()
        return replace(to_listing(row[0]), primary_posted_at=row[1]) if row is not None else None

    async def get_by_identity(
        self,
        identity_hash: str,
        *,
        besides: int,
        city: str,
        category: str,
        deal_type: str,
    ) -> Listing | None:
        """Активная карточка того же объявления без учёта цены (перепост с новой ценой).

        В отличие от отпечатка текста, совпадение здесь не доказывает тождества
        сделки, поэтому город, категория и сторона обязаны совпасть: иначе это
        другое объявление, а не дубль.
        """
        result = await self._session.execute(
            select(models.Listing, models.RawMessage.posted_at)
            .join(models.RawMessage, models.Listing.raw_message_id == models.RawMessage.id)
            .where(
                models.RawMessage.identity_hash == identity_hash,
                models.RawMessage.id != besides,
                models.Listing.is_active.is_(True),
                models.Listing.city == city,
                models.Listing.category == category,
                models.Listing.deal_type == deal_type,
            )
            .order_by(models.Listing.posted_at.desc(), models.Listing.id.desc())
            .limit(1)
        )
        row = result.one_or_none()
        return replace(to_listing(row[0]), primary_posted_at=row[1]) if row is not None else None

    async def update_fields(self, listing_id: int, values: dict[str, Any]) -> None:
        """Точечная правка карточки дублем: цена, свежесть или привязка к первоисточнику."""
        unknown = set(values) - {*self._REPLACEABLE_FIELDS, "screened_at"}
        if unknown:
            raise ValueError(f"not_replaceable:{sorted(unknown)}")
        if values:
            await self._session.execute(
                update(models.Listing).where(models.Listing.id == listing_id).values(**values)
            )
            await self._session.flush()

    async def refresh(self, listing_id: int, replacement: Listing) -> Listing:
        """Move a canonical duplicate card to its freshest original and facts."""
        values = {
            field: dict(value) if field == "attributes" else value
            for field in self._REPLACEABLE_FIELDS
            for value in (getattr(replacement, field),)
        }
        # Текст сменился — прежний вердикт модели читал другой текст.
        values["screened_at"] = None
        if replacement.is_active:
            # Карточка снова в выдаче: прежняя причина снятия больше не про неё.
            values["deactivated_at"] = None
            values["deactivated_reason"] = None
        await self._session.execute(
            update(models.Listing).where(models.Listing.id == listing_id).values(**values)
        )
        await self._session.flush()
        refreshed = await self.get(listing_id)
        if refreshed is None:
            raise ValueError("listing_not_found")
        return refreshed

    async def expire(self, *, older_than: datetime, limit: int) -> int:
        """Погасить пачку карточек, опубликованных раньше `older_than`."""
        stale = (
            select(models.Listing.id)
            .where(models.Listing.is_active.is_(True), models.Listing.posted_at < older_than)
            .limit(limit)
            .scalar_subquery()
        )
        result = await self._session.execute(
            update(models.Listing)
            .where(models.Listing.id.in_(stale))
            .values(**deactivation(REASON_EXPIRED))
        )
        return int(getattr(result, "rowcount", 0) or 0)

    async def delete_stale(
        self, cutoff: datetime, batch_size: int, dry_run: bool = True, *, after_id: int = 0
    ) -> StaleBatch:
        """Одна пачка уборки старше `cutoff` (по умолчанию — сухая).

        Тонкая обёртка: логика и правила защиты — в `listing_cleanup.py`.
        """
        return await StaleListingCleanup(self._session).purge_batch(
            cutoff, batch_size, after_id=after_id, dry_run=dry_run
        )

    async def overview_stale(self, cutoff: datetime) -> StaleOverview:
        """Сколько карточек старше `cutoff` и сколько из них защищено. Только чтение."""
        return await StaleListingCleanup(self._session).overview(cutoff)

    async def retire_unseen(
        self, source: str, *, city: str, category: str, seen: set[str], reason: str
    ) -> int:
        """Погасить карточки источника в городе и категории, которых нет в `seen`.

        Пустой `seen` гасит 0: условие «нет в пустом списке» истинно для каждой
        строки, и один пустой ответ источника снял бы весь город и категорию.
        """
        if not seen:
            return 0
        statement = update(models.Listing).where(
            models.Listing.source == source,
            models.Listing.city == city,
            models.Listing.category == category,
            models.Listing.is_active.is_(True),
        )
        statement = statement.where(models.Listing.external_id.not_in(sorted(seen)))
        result = await self._session.execute(statement.values(**deactivation(reason)))
        return int(getattr(result, "rowcount", 0) or 0)

    async def live_archive_refs(
        self, chat_tg_id: int, *, since: datetime, limit: int, after_id: int = 0
    ) -> list[tuple[int, int]]:
        """Следующая пачка активных карточек чата: (id карточки, id сообщения).

        По возрастанию id и строго после `after_id`: курсор проверки живости идёт
        по кругу по всем активным карточкам, а не по 300 новейшим.
        """
        prefix = f"{chat_tg_id}:"
        rows = await self._session.execute(
            select(models.Listing.id, models.Listing.external_id)
            .where(
                models.Listing.source == "telegram_archive",
                models.Listing.is_active.is_(True),
                models.Listing.posted_at >= since,
                models.Listing.id > after_id,
                models.Listing.external_id.startswith(prefix),
            )
            .order_by(models.Listing.id)
            .limit(limit)
        )
        refs: list[tuple[int, int]] = []
        for listing_id, external_id in rows:
            tail = str(external_id).removeprefix(prefix)
            if tail.isdigit():
                refs.append((int(listing_id), int(tail)))
        return refs

    async def active_page(self, source: str, *, after_id: int, limit: int) -> list[Listing]:
        """Страница активных карточек источника по возрастанию id — для пересчёта."""
        rows = await self._session.scalars(
            select(models.Listing)
            .where(
                models.Listing.source == source,
                models.Listing.is_active.is_(True),
                models.Listing.id > after_id,
                # Прочитанное моделью правилом не переписываем: вердикт по
                # всему тексту точнее словаря (worker/screening.py).
                models.Listing.screened_at.is_(None),
            )
            .order_by(models.Listing.id)
            .limit(limit)
        )
        return [to_listing(row) for row in rows]

    async def reclassify(
        self, listing_id: int, *, category: str, deal_type: str, attributes: dict[str, Any]
    ) -> None:
        await self._session.execute(
            update(models.Listing)
            .where(models.Listing.id == listing_id)
            .values(category=category, deal_type=deal_type, attributes=dict(attributes))
        )

    async def unscreened(
        self, source: str, *, limit: int, now: datetime | None = None
    ) -> list[Listing]:
        """Активные карточки, которых модель ещё не читала; свежие первыми —
        новое объявление важнее хвоста накопленного.

        Старше `LISTING_MAX_AGE_DAYS` в очередь не попадает: модель платная, а
        такая карточка либо уже погашена, либо будет погашена в ближайший час.
        """
        cutoff = listing_cutoff(now or datetime.now(UTC))
        rows = await self._session.scalars(
            select(models.Listing)
            .where(
                models.Listing.source == source,
                models.Listing.is_active.is_(True),
                models.Listing.screened_at.is_(None),
                models.Listing.posted_at >= cutoff,
            )
            .order_by(models.Listing.posted_at.desc(), models.Listing.id.desc())
            .limit(limit)
        )
        return [to_listing(row) for row in rows]

    async def apply_screen(
        self,
        listing_id: int,
        *,
        keep: bool,
        note: str,
        category: str | None = None,
        deal_type: str | None = None,
        attributes: dict[str, Any] | None = None,
        district: str | None = None,
    ) -> None:
        """Вердикт модели: мусор гасится, предложение получает уточнённые поля."""
        values: dict[str, Any] = {"screened_at": func.now(), "screen_note": note[:300]}
        if not keep:
            values.update(deactivation(REASON_SCREEN))
        if category is not None:
            values["category"] = category
        if deal_type is not None:
            values["deal_type"] = deal_type
            # Период цены следует за стороной (как в `pipeline.archive.listing_from`).
            values["price_period"] = case(
                (models.Listing.price_amount.is_(None), models.Listing.price_period),
                else_="month" if deal_type == "rent_out" else "once",
            )
        if attributes is not None:
            values["attributes"] = dict(attributes)
        if district is not None:
            values["district"] = district
        await self._session.execute(
            update(models.Listing).where(models.Listing.id == listing_id).values(**values)
        )

    async def deactivate_many(self, listing_ids: list[int], *, reason: str) -> int:
        if not listing_ids:
            return 0
        result = await self._session.execute(
            update(models.Listing)
            .where(models.Listing.id.in_(listing_ids), models.Listing.is_active.is_(True))
            .values(**deactivation(reason))
        )
        return int(getattr(result, "rowcount", 0) or 0)

    async def deactivate(self, listing_id: int, *, reason: str = REASON_SUPERSEDED) -> None:
        await self._session.execute(
            update(models.Listing)
            .where(models.Listing.id == listing_id)
            .values(**deactivation(reason))
        )


def unready_statement(*, after_id: int, verdict_before: datetime) -> Select[Any]:
    """Запрос первой карточки без вердикта; отдельно, чтобы тест видел его форму без базы."""
    listing = models.Listing
    return select(func.min(listing.id)).where(
        listing.id > after_id,
        listing.is_active.is_(True),
        listing.screened_at.is_(None),
        listing.source == "telegram_archive",
        listing.extracted_at > verdict_before,
    )


def _filtered(spec: MatchFilter) -> Select[Any]:
    """Условия отбора карточек по `MatchFilter` — одни для слежения и для разового поиска.

    Индекс `listings_match_idx` покрывает `city, category, deal_type, is_active,
    posted_at DESC` — условия подобраны под него.
    """
    statement = select(models.Listing).where(
        models.Listing.city == spec.city,
        models.Listing.is_active.is_(True),
    )
    if spec.category is not None:
        statement = statement.where(models.Listing.category == spec.category)
    if spec.districts:
        known_district = models.Listing.district.in_(spec.districts)
        if spec.zone:
            known_zone = models.Listing.attributes["zone"].astext == spec.zone
            statement = statement.where(
                or_(known_district, and_(models.Listing.district.is_(None), known_zone))
            )
        else:
            statement = statement.where(known_district)
    if spec.deal_type is not None:
        statement = statement.where(models.Listing.deal_type == spec.deal_type)
    if spec.since is not None:
        statement = statement.where(models.Listing.posted_at >= spec.since)
    # Неизвестная цена границу не проходит: `NULL <= N` — не истина. Раньше такая карточка
    # проходила («цены нет» не значит «дорого»), и под потолок попадало то, чью цену никто
    # не доказал. То же правило у публичного каталога (`listing_filters`).
    if spec.max_price_vnd is not None:
        statement = statement.where(models.Listing.price_amount <= spec.max_price_vnd)
    if spec.min_price_vnd is not None:
        statement = statement.where(models.Listing.price_amount >= spec.min_price_vnd)
    return _with_attributes(statement, spec)


def _with_attributes(statement: Select[Any], spec: MatchFilter) -> Select[Any]:
    """Свойства паспорта → условия по JSONB `attributes` и тексту карточки.

    «Известное ≠ несовпадение»: карточка без извлечённого свойства остаётся —
    половина объявлений марку не пишет, и выбросить их значит опустошить
    выдачу; карточка с ЯВНО другим значением уходит. Объём хранится числом в
    строке JSON, поэтому сравнивается через `CASE`: нечисловое значение — это
    «неизвестно», а не ошибка приведения на весь запрос.
    """
    attrs = models.Listing.attributes
    if spec.rooms_min is not None:
        rooms = attrs["rooms"].astext
        known_rooms = case((rooms.op("~")("^[0-9]+$"), sql_cast(rooms, Integer)), else_=None)
        statement = statement.where(or_(known_rooms.is_(None), known_rooms >= spec.rooms_min))
    for key, value in spec.attributes.items():
        if value in (None, ""):
            continue
        statement = statement.where(or_(~attrs.has_key(key), attrs[key].astext == str(value)))
    if spec.model:
        # Модель — самый узкий критерий: её имя обязано быть в карточке (слаг в
        # атрибутах либо слова в тексте, слитно и раздельно — «air blade» и
        # «airblade» одно имя). Окончательно судит `rank_items` тем же
        # знанием о написаниях, что читает запрос клиента.
        # Прежнее условие без изменений; шире оно становится только у моделей из
        # `CANONICAL_ALIASES` (PG1) — те же синонимы, что в `matching.rules`.
        phrase = spec.model.replace("_", " ").casefold()
        aliases = sorted(model_aliases(spec.model))
        haystack = func.lower(models.Listing.title + " " + models.Listing.summary)
        statement = statement.where(
            or_(
                attrs["model"].astext == spec.model,
                haystack.contains(phrase),
                haystack.contains(phrase.replace(" ", "")),
                *([func.lower(attrs["model"].astext).in_(aliases)] if aliases else []),
                *(haystack.contains(alias) for alias in aliases),
            )
        )
    if spec.engine_cc_min is not None or spec.engine_cc_max is not None:
        numeric = attrs["engine_cc"].astext
        known = case((numeric.op("~")("^[0-9]+$"), sql_cast(numeric, Integer)), else_=None)
        bounds = []
        if spec.engine_cc_min is not None:
            bounds.append(known >= spec.engine_cc_min)
        if spec.engine_cc_max is not None:
            bounds.append(known <= spec.engine_cc_max)
        # Обе границы вместе (И): «200 кубиков» — это 150…250, а не «≥150
        # ИЛИ ≤250», то есть всё подряд. Неизвестный объём не мешает.
        statement = statement.where(or_(known.is_(None), and_(*bounds)))
    return statement
