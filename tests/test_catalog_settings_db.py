"""Check the same append-only CAS operation as the deployed owner service."""

from sqlalchemy.ext.asyncio import AsyncSession

from sniffer.db.repositories.catalog_settings import CatalogSettingsRepository
from sniffer.domain.catalog_settings import CatalogSettings


async def test_revision_zero_and_stale_writes(db_session: AsyncSession) -> None:
    repo = CatalogSettingsRepository(db_session)
    assert await repo.current() == (0, CatalogSettings())
    custom = CatalogSettings(prompt="Каталог", enabled=False)
    assert await repo.append(1, custom) is None
    assert await repo.append(0, custom) == 1
    await db_session.commit()
    assert await repo.current() == (1, custom)
    assert await repo.append(0, CatalogSettings()) is None
    assert await repo.append(1, CatalogSettings()) == 2
    await db_session.commit()
    assert await repo.current() == (2, CatalogSettings())
