"""Service-bound Vera reads for the verified owner's catalogue agent only."""

from __future__ import annotations

import asyncio
import re
from typing import Any

import httpx
import structlog
from jsonschema.exceptions import SchemaError

from sniffer.agent_app.contracts import Gateway
from sniffer.agent_app.main_gateway import MainGateway
from sniffer.agents.contracts import ToolSpec
from sniffer.broker.output import check_schema
from sniffer.config import get_settings
from sniffer.db.repositories.agent_requests import AgentRequestRepository
from sniffer.db.repositories.users import UserRepository

log = structlog.get_logger(__name__)


async def _owner(gateway: MainGateway) -> bool:
    settings = get_settings()
    if not settings.owner_tg_id or not settings.vera_connector_key.get_secret_value():
        return False
    identity = gateway.identity
    async with gateway.sessions() as db:
        user = await UserRepository(db).get(identity.user_id)
        if user is None or not settings.is_owner(user.tg_user_id):
            return False
        await AgentRequestRepository(db).owned(
            identity.user_id, identity.request_id, identity.version
        )
    return True


async def _post(method: str, data: dict[str, Any]) -> dict[str, Any]:
    settings = get_settings()
    base = settings.dashboard_vera_console_url
    key = settings.vera_connector_key.get_secret_value()
    if not base or not key:
        raise PermissionError("unconfigured")
    async with httpx.AsyncClient(trust_env=False, timeout=4) as client:
        response = await client.post(
            base + "api/sniffer-connectors/" + method,
            headers={"Authorization": "Bearer " + key},
            json=data,
        )
        response.raise_for_status()
        value = response.json()
        if not isinstance(value, dict):
            raise ValueError("invalid_response")
        return value


def _safe_schema(value: Any) -> bool:
    # No network resolution of references supplied by an external MCP server.
    if isinstance(value, dict):
        return all(
            k not in ("$ref", "$dynamicRef", "$recursiveRef") and _safe_schema(v)
            for k, v in value.items()
        )
    if isinstance(value, list):
        return all(_safe_schema(v) for v in value)
    return True


def _spec(item: dict[str, Any]) -> ToolSpec | None:
    name, schema = item["name"], item["inputSchema"]
    if (
        not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
        or item.get("annotations", {}).get("readOnlyHint") is not True
        or not isinstance(schema, dict)
        or schema.get("type") != "object"
        or not _safe_schema(schema)
    ):
        return None
    try:
        check_schema(schema)
    except SchemaError:
        return None
    # MCP fields may be optional. Validate locally without making every field mandatory.
    return ToolSpec(name, item["description"], schema, {"type": "object"}, strict=False)


class _OwnerReads:
    def __init__(self, local: MainGateway, extra: dict[str, ToolSpec]) -> None:
        self._local = local
        self._extra = extra
        self.specs = (*local.specs, *extra.values())

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name not in self._extra:
            return await self._local.call(name, arguments)
        if not await _owner(self._local):
            raise PermissionError("owner_required")
        result = await _post("call", {"name": name, "arguments": arguments})
        if result.get("isError") is not False or not isinstance(result.get("content"), list):
            raise PermissionError("read_rejected")
        return {"content": result["content"]}


async def with_owner_reads(gateway: MainGateway) -> Gateway:
    """Discovery never mutates the shared gateway class or grants a later call."""
    try:
        async with asyncio.timeout(3):
            if not await _owner(gateway):
                return gateway
            reply = await _post("tools", {})
            local = {t.name for t in gateway.specs}
            extra: dict[str, ToolSpec] = {}
            for item in reply["tools"]:
                spec = _spec(item)
                if spec and spec.name not in local:
                    extra[spec.name] = spec
            return _OwnerReads(gateway, extra) if extra else gateway
    except Exception as exc:
        log.warning("catalog.owner_reads_unavailable", kind=type(exc).__name__)
        return gateway
