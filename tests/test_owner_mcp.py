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
        "reject_retry",
        "session_start",
        "session_verify",
    }
    public_tools = rpc(owner_app, "tools/list", path="/mcp/catalog").json()["result"]["tools"]
    assert "session_verify" not in {tool["name"] for tool in public_tools}


def test_reads_existing_overview(owner_app: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def overview() -> data.Overview:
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
