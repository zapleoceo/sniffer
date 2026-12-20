"""Versioned owner prompt for all Sniffer Broker calls."""

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from sniffer.db.models import broker_agent_prompts as revisions
from sniffer.db.repositories.base import Repository


class PromptRepository(Repository):
    async def current(self) -> tuple[int, str] | None:
        row = (
            await self._session.execute(
                select(revisions.c.version, revisions.c.prompt)
                .order_by(revisions.c.version.desc())
                .limit(1)
            )
        ).first()
        return (row.version, row.prompt) if row else None

    async def append(self, expected: int, prompt: str) -> int | None:
        current = await self._session.scalar(select(func.max(revisions.c.version)))
        if (current or 0) != expected:
            return None
        return await self._session.scalar(
            insert(revisions)
            .values(version=expected + 1, prompt=prompt)
            .on_conflict_do_nothing(index_elements=[revisions.c.version])
            .returning(revisions.c.version)
        )
