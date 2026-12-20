"""Append a revision only if its predecessor is still current."""

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from sniffer.db.models import catalog_agent_settings as revisions
from sniffer.db.repositories.base import Repository
from sniffer.domain.catalog_settings import CatalogSettings


class CatalogSettingsRepository(Repository):
    async def current(self) -> tuple[int, CatalogSettings]:
        row = (
            await self._session.execute(
                select(revisions.c.version, revisions.c.settings)
                .order_by(revisions.c.version.desc())
                .limit(1)
            )
        ).first()
        if row is None:
            return 0, CatalogSettings()
        return row.version, CatalogSettings.model_validate(row.settings)

    async def append(self, expected_version: int, value: CatalogSettings) -> int | None:
        current = await self._session.scalar(select(func.max(revisions.c.version)))
        if (current or 0) != expected_version:
            return None
        # Two saves can observe the same version. The PK elects exactly one winner.
        query = (
            insert(revisions)
            .values(version=expected_version + 1, settings=value.model_dump())
            .on_conflict_do_nothing(index_elements=[revisions.c.version])
            .returning(revisions.c.version)
        )
        return await self._session.scalar(query)
