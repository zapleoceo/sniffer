"""Only an authenticated owner search may use the optional Vera tool set."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from sniffer.agent_app import vera_reads as reads
from sniffer.agent_app.contracts import MainIdentity
from sniffer.agent_app.main_gateway import MainGateway
from sniffer.agent_app.mcp_server import connect
from sniffer.config import Settings

TOOL = {
    "name": "vera__books__find",
    "description": "Find a book",
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    "annotations": {"readOnlyHint": True},
}


@pytest.fixture
def owner(monkeypatch: pytest.MonkeyPatch) -> tuple[MainGateway, AsyncMock, AsyncMock]:
    monkeypatch.setenv("VERA_CONNECTOR_KEY", "unit-test")
    monkeypatch.setenv("OWNER_CHAT_ID", "91")
    monkeypatch.setenv("DASHBOARD_VERA_CONSOLE_URL", "https://console.example/")
    monkeypatch.setattr(reads, "get_settings", Settings)
    users, requests = AsyncMock(), AsyncMock()
    users.get.return_value = SimpleNamespace(tg_user_id=91)
    monkeypatch.setattr(reads, "UserRepository", lambda db: users)
    monkeypatch.setattr(reads, "AgentRequestRepository", lambda db: requests)
    return MainGateway(MainIdentity(7, 8, 2), MagicMock()), users, requests


async def test_owner_uses_real_mcp_and_rechecks_before_calls(
    owner: tuple[MainGateway, AsyncMock, AsyncMock], monkeypatch: pytest.MonkeyPatch
) -> None:
    local, users, requests = owner
    paths = []

    async def serve(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer unit-test"
        paths.append(request.url.path)
        if request.url.path.endswith("/tools"):
            return httpx.Response(200, json={"tools": [TOOL, {**TOOL, "name": "catalog_search"}]})
        assert b"subject" not in request.content and request.url.host == "console.example"
        return httpx.Response(200, json={"content": [], "isError": len(paths) > 2})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(serve), **kw)
    )
    scoped = await reads.with_owner_reads(local)
    assert len(scoped.specs) == 3 and len(local.specs) == 2
    assert scoped.specs[-1].wire()["function"]["strict"] is False
    assert scoped.specs[0].strict is True
    async with connect(scoped) as session:
        name = str(TOOL["name"])
        result = await session.call_tool(name, {})
        assert result.structuredContent == {"content": []}
        assert (await session.call_tool(name, {"user_id": 1})).isError
        assert (await session.call_tool(name, {})).isError  # withdrawn in Vera
        users.get.return_value = None
        assert (await session.call_tool(name, {})).isError
    assert paths == ["/api/sniffer-connectors/tools"] + ["/api/sniffer-connectors/call"] * 2
    requests.owned.assert_awaited_with(7, 8, 2)
    with pytest.raises(PermissionError):
        await scoped.call("not_granted", {})


async def test_public_user_missing_key_and_stale_version_cannot_discover(
    owner: tuple[MainGateway, AsyncMock, AsyncMock], monkeypatch: pytest.MonkeyPatch
) -> None:
    local, users, requests = owner
    post = AsyncMock()
    monkeypatch.setattr(reads, "_post", post)
    users.get.return_value = SimpleNamespace(tg_user_id=7)
    assert await reads.with_owner_reads(local) is local
    users.get.return_value = SimpleNamespace(tg_user_id=91)
    requests.owned.side_effect = PermissionError
    assert await reads.with_owner_reads(local) is local
    monkeypatch.delenv("VERA_CONNECTOR_KEY")
    assert await reads.with_owner_reads(local) is local
    post.assert_not_awaited()


async def test_no_assignments_or_service_failure_preserves_local_catalogue(
    owner: tuple[MainGateway, AsyncMock, AsyncMock], monkeypatch: pytest.MonkeyPatch
) -> None:
    local, _, _ = owner
    post = AsyncMock(side_effect=[{"tools": []}, TimeoutError()])
    monkeypatch.setattr(reads, "_post", post)
    assert await reads.with_owner_reads(local) is local
    assert await reads.with_owner_reads(local) is local


@pytest.mark.parametrize(
    "delta",
    [
        {"name": "wrong tool"},
        {"annotations": {}},
        {"inputSchema": {"type": "object", "properties": {"x": {"$ref": "https://bad.invalid"}}}},
        {"inputSchema": {"type": "object", "required": 5}},
    ],
)
def test_reject_unsupported_tools(delta: dict[str, Any]) -> None:
    assert reads._spec({**TOOL, **delta}) is None
