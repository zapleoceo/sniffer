"""Catalogue-only answer assembly: model prose cannot become a listing card."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass

import structlog

from sniffer.agent_app.contracts import MainIdentity
from sniffer.agent_app.main_gateway import CATALOG_READ_LIMIT, MainGateway
from sniffer.agent_app.mcp_server import connect
from sniffer.agent_app.vera_reads import with_owner_reads
from sniffer.agents.broker_model import BrokerModel
from sniffer.agents.mcp import McpReadTools
from sniffer.agents.runtime import ReadAgent
from sniffer.broker.client import BrokerClient
from sniffer.broker.usage import current_prompt, default_usage_sink
from sniffer.config import get_settings
from sniffer.db.repositories.agent_requests import AgentRequestRepository
from sniffer.db.repositories.catalog_settings import CatalogSettingsRepository
from sniffer.domain.catalog import CatalogObservation
from sniffer.search.currency import usd_vnd_rate
from sniffer.search.relevance import rank_items
from sniffer.sources.base import RawItem

log = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class CatalogAnswer:
    items: list[RawItem]
    status: str | None = None
    deferred: bool = False
    agent_failed: bool = False
    capped: bool = False
    usd_vnd: float | None = None


async def search_request(
    user_id: int,
    request_id: int,
    version: int,
    *,
    allow_collection: bool = True,
) -> CatalogAnswer:
    gateway = MainGateway(MainIdentity(user_id, request_id, version, allow_collection))
    async with gateway.sessions() as db:
        request = await AgentRequestRepository(db).owned(user_id, request_id, version)
        policy = None
        if not request.passport.attributes.get("model"):
            revision, policy = await CatalogSettingsRepository(db).current()
            if revision == 0:
                policy = policy.model_copy(
                    update={"deadline_s": get_settings().catalog_agent_deadline_s}
                )
    # A named model is already an exact executable request. Asking a second
    # model merely to read the same bound rows added latency and could not alter
    # server-owned criteria. The agent loop remains for broad requests where a
    # coverage summary is useful.
    broker = (
        None
        if policy is None or not policy.enabled
        else BrokerClient(
            usage=default_usage_sink, prompt_source=current_prompt, catalog_agent=True
        )
    )
    agent_deadline_s = policy.deadline_s if broker is not None and policy is not None else 18
    agent_failed = False
    try:
        scoped = await with_owner_reads(gateway) if broker is not None else gateway
        async with asyncio.timeout(agent_deadline_s + 7), connect(scoped) as session:
            if broker is not None and policy is not None:
                tools = frozenset(spec.name for spec in scoped.specs)
                runtime = ReadAgent(
                    BrokerModel(broker),
                    McpReadTools(session, allowed_read_tools=tools),
                    scoped.specs,
                    allowed_read_tools=tools,
                    max_turns=policy.max_turns,
                    max_calls=policy.max_calls,
                    deadline_s=policy.deadline_s,
                )
                try:
                    await runtime.run(policy.prompt)
                except Exception as exc:
                    # Broker failure never enables external sources or a different model.
                    log.warning("catalog.agent_fallback", kind=type(exc).__name__)
                    agent_failed = True
            # The deterministic read also covers a model which chose no tool at all.
            result = await session.call_tool("catalog_search", {})
            if result.isError:
                raise PermissionError("catalog_unavailable")
            items = [_item(row["observation"]) for row in gateway.rows]
            rate = await usd_vnd_rate() if request.passport.budget.currency == "USD" else None
            items = rank_items(request.passport, items, usd_vnd=rate)
            status = None if agent_failed else await gateway.queue_if_needed()
            if request.passport.budget.currency == "USD" and rate is None:
                items = []
                status = (
                    "Не удалось проверить курс для бюджета в долларах. "
                    "Попробуйте позже или укажите бюджет в донгах."
                )
            return CatalogAnswer(
                items,
                status,
                gateway.waiting,
                agent_failed,
                capped=len(gateway.rows) >= CATALOG_READ_LIMIT,
                usd_vnd=rate,
            )
    finally:
        if broker is not None:
            await broker.aclose()


def _item(data: dict[str, object]) -> RawItem:
    # Validated publication payload, not generated card text.
    observation = CatalogObservation.model_validate_json(json.dumps(data))
    return RawItem(
        source=observation.source,
        external_id=observation.external_id,
        url=observation.url,
        title=observation.title,
        text=observation.raw_text,
        price_vnd=observation.facts.price_vnd,
        price_raw=next((e.quote for e in observation.evidence if e.field == "price_vnd"), ""),
        posted_at=observation.posted_at,
    )
