from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient

from sniffer.config import reload_settings
from sniffer.dashboard import data, reauth
from sniffer.dashboard.app import create_app

TOKEN = "test-owner-credential"
PATH = "/mcp/owner"


@pytest.fixture
def owner_app(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("OWNER_MCP_TOKEN", TOKEN)
    reload_settings()
    with TestClient(create_app(), base_url="https://lbot.zapleo.com") as client:
        yield client
    monkeypatch.undo()
    reload_settings()


def rpc(
    client: TestClient,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    token: str = TOKEN,
    path: str = PATH,
) -> Any:
    return client.post(
        path,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers={
            "accept": "application/json, text/event-stream",
            "authorization": f"Bearer {token}",
        },
    )


def test_owner_is_reachable_by_the_internal_name_only_with_the_key(owner_app: TestClient) -> None:
    owner_app.base_url = "http://sniffer-dashboard:8005"
    assert rpc(owner_app, "tools/list").status_code == 200
    assert rpc(owner_app, "tools/list", token="").status_code == 401
    owner_app.base_url = "http://other-name:8005"
    assert rpc(owner_app, "tools/list").status_code == 421


def test_owner_tools_require_separate_credential(owner_app: TestClient) -> None:
    assert rpc(owner_app, "tools/list", token="").status_code == 401
    assert (
        rpc(owner_app, "tools/list", token="a-catalog-watch-key", path=f"{PATH}/").status_code
        == 401
    )
    tools = rpc(owner_app, "tools/list").json()["result"]["tools"]
    assert {tool["name"] for tool in tools} == {
        "overview",
        "inventory",
        "request_detail",
        "user_detail",
        "session_status",
        "broker_agents",
        "update_broker_agent",
        "agent_settings",
        "agent_settings_update",
        "reject_retry",
        "session_start",
        "session_verify",
    }
    public_tools = rpc(owner_app, "tools/list", path="/mcp/catalog").json()["result"]["tools"]
    assert {
        "session_verify",
        "agent_settings",
        "agent_settings_update",
        "broker_agents",
        "update_broker_agent",
    }.isdisjoint(tool["name"] for tool in public_tools)


def test_reads_existing_overview(owner_app: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def overview(*, bounded_raw_count: bool) -> data.Overview:
        assert bounded_raw_count
        return data.Overview(stats={"listings": 5}, cost_totals={"cost_usd": Decimal("0.00019")})

    monkeypatch.setattr(data, "overview", overview)
    result = rpc(owner_app, "tools/call", {"name": "overview", "arguments": {}})
    assert result.status_code == 200
    assert result.headers["cache-control"] == "no-store"
    assert result.json()["result"]["structuredContent"]["stats"] == {"listings": 5}
    assert result.json()["result"]["structuredContent"]["cost_totals"]["cost_usd"] == "0.00019"


def test_session_handoff_and_error_do_not_echo_secrets(
    owner_app: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def start(phone: str) -> str:
        assert phone == ""
        return "flow-marker"

    async def verify(flow_id: str, *, code: str, password: str) -> str:
        assert flow_id == "flow-marker"
        if code == "12345":
            raise reauth.NeedsPassword
        if password == "synthetic-no-echo-password":
            return "synthetic-no-echo-phone"
        raise RuntimeError(f"{flow_id} {code} {password}")

    monkeypatch.setattr(reauth, "start", start)
    monkeypatch.setattr(reauth, "verify", verify)

    def call(name: str, **arguments: Any) -> dict[str, Any]:
        response = rpc(owner_app, "tools/call", {"name": name, "arguments": arguments})
        assert response.status_code == 200
        assert "synthetic-no-echo" not in response.text
        return dict(response.json()["result"]["structuredContent"])

    pending = call("session_start")
    assert pending["status"] == "code_required"
    assert pending["ttl_s"] == reauth.FLOW_TTL_S
    second = call("session_verify", flow_id=pending["flow_id"], code="12345")
    assert second["status"] == "password_required"
    error = call("session_verify", flow_id=second["flow_id"], password="synthetic-no-echo-bad")
    assert error["status"] == "error" and error["flow_id"] is None
    assert error["error_code"] == "verify_failed"
    invalid = call("session_verify", code={"secret": "synthetic-no-echo-malformed"})
    assert invalid["error_code"] == "invalid_input"
    assert (
        call("session_verify", flow_id=second["flow_id"], password="synthetic-no-echo-password")[
            "status"
        ]
        == "saved"
    )


def test_owner_catalog_settings(owner_app: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    from sniffer.dashboard import catalog_settings
    from sniffer.domain.catalog_settings import CatalogSettings

    db = AsyncMock()
    repo = AsyncMock()
    repo.current.return_value = (0, CatalogSettings())
    repo.append.side_effect = [1, None]

    @asynccontextmanager
    async def sessions() -> AsyncIterator[Any]:
        yield db

    monkeypatch.setattr(catalog_settings, "session_scope", sessions)
    monkeypatch.setattr(catalog_settings, "CatalogSettingsRepository", lambda s: repo)

    def call(name: str, **kw: object) -> dict[str, Any]:
        result = rpc(owner_app, "tools/call", {"name": name, "arguments": kw}).json()["result"]
        assert not result.get("isError")
        return dict(result["structuredContent"])

    current = call("agent_settings")
    assert current["version"] == 0 and current["queue"] == "agent.sniffer"
    values = dict(
        expected_version=0, enabled=False, prompt=" Поиск ", max_turns=4, max_calls=6, deadline_s=9
    )
    update = "agent_settings_update"
    assert call(update, **{**values, "prompt": "   "}) == {"error": "invalid_settings"}
    assert call(update, **{**values, "max_calls": True}) == {"error": "invalid_settings"}
    assert call(update, **{**values, "expected_version": -1}) == {"error": "invalid_settings"}
    assert call(update, **{**values, "deadline_s": 61}) == {"error": "invalid_settings"}
    repo.append.assert_not_awaited()
    changed = call(update, **values)
    assert changed["version"] == 1 and changed["enabled"] is False
    assert changed["prompt"] == "Поиск"
    assert call(update, **values) == {"error": "version_conflict"}
    db.commit.assert_awaited_once()
