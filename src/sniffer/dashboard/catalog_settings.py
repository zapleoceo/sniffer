"""Sniffer owner MCP settings. No secrets, pilot IDs or provider configuration."""

from typing import Any

from pydantic import ValidationError

from sniffer.config import get_settings
from sniffer.db.engine import session_scope
from sniffer.db.repositories.catalog_settings import CatalogSettingsRepository
from sniffer.domain.catalog_settings import CatalogSettings


def _view(version: int, value: CatalogSettings) -> dict[str, Any]:
    if version == 0:
        value = value.model_copy(update={"deadline_s": get_settings().catalog_agent_deadline_s})
    return {
        **value.model_dump(),
        "version": version,
        "catalog_mode": get_settings().catalog_mode,
        "queue": "agent.sniffer",
    }


async def current() -> dict[str, Any]:
    async with session_scope() as session:
        return _view(*await CatalogSettingsRepository(session).current())


async def update(expected_version: int, **fields: object) -> dict[str, Any]:
    if type(expected_version) is not int or not 0 <= expected_version < 2**63 - 1:
        return {"error": "invalid_settings"}
    try:
        value = CatalogSettings.model_validate(fields)
    except ValidationError:
        return {"error": "invalid_settings"}
    async with session_scope() as session:
        version = await CatalogSettingsRepository(session).append(expected_version, value)
        if version is None:
            return {"error": "version_conflict"}
        await session.commit()
        return _view(version, value)
