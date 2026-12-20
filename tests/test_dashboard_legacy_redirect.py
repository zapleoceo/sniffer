from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from sniffer.config import Settings, reload_settings
from sniffer.dashboard.app import create_app

VERA = "https://my.zapleo.com/"


@pytest.fixture
def migrated(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    try:
        with monkeypatch.context() as env:
            env.setenv("DASHBOARD_VERA_CONSOLE_URL", VERA.rstrip("/"))
            env.setenv("OWNER_MCP_TOKEN", "")
            reload_settings()
            with TestClient(create_app(), base_url="https://lbot.zapleo.com") as client:
                yield client
    finally:
        reload_settings()


@pytest.mark.parametrize(
    ("path", "fragment"),
    [
        ("/", "sniffer"),
        ("/auth/telegram?hash=synthetic-private-value", "sniffer"),
        ("/database/", "sniffer:database"),
        ("/requests/0041", "sniffer:request:41"),
        ("/users/9223372036854775807", "sniffer:user:9223372036854775807"),
        ("/users/9223372036854775808", "sniffer"),
        ("/session", "sniffer:session"),
    ],
)
def test_old_bookmarks_redirect_to_vera(migrated: TestClient, path: str, fragment: str) -> None:
    reply = migrated.get(path, follow_redirects=False)
    assert reply.status_code == 302
    assert reply.headers["location"] == f"{VERA}#{fragment}"
    assert reply.headers["cache-control"] == "no-store"
    assert reply.headers["referrer-policy"] == "no-referrer"


@pytest.mark.parametrize(
    ("path", "fragment"),
    [
        ("/session/start", "sniffer:session"),
        ("/session/verify", "sniffer:session"),
        ("/rejects/chat/retry", "sniffer:database"),
    ],
)
def test_old_forms_redirect_without_forwarding_post(
    migrated: TestClient, path: str, fragment: str
) -> None:
    reply = migrated.post(
        path,
        data={"password": "synthetic-password"},
        follow_redirects=False,
    )
    assert reply.status_code == 303
    assert reply.headers["location"] == f"{VERA}#{fragment}"
    assert "synthetic-password" not in reply.text


def test_migration_leaves_service_routes_in_place(migrated: TestClient) -> None:
    assert migrated.get("/healthz").status_code == 200
    assert migrated.post("/mcp/personal").status_code == 401
    assert migrated.post("/mcp/owner").status_code == 401
    catalog = migrated.post(
        "/mcp/catalog",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={"accept": "application/json, text/event-stream"},
    )
    assert catalog.status_code == 200
    assert catalog.json()["result"]["tools"]
    assert migrated.get("/static/database.js").status_code == 410


@pytest.mark.parametrize(
    ("configured", "normalized"),
    [
        ("https://my.zapleo.com", "https://my.zapleo.com/"),
        ("https://my.zapleo.com/", "https://my.zapleo.com/"),
        ("https://vera.example/console", "https://vera.example/console/"),
        ("https://vera.example/console/", "https://vera.example/console/"),
    ],
)
def test_console_url_accepts_public_and_prefixed_routes(configured: str, normalized: str) -> None:
    settings = Settings(dashboard_vera_console_url=configured)
    assert settings.dashboard_vera_console_url == normalized
