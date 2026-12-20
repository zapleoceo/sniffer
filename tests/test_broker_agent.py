"""Sniffer owner revision and voice transport."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from sniffer.broker.agent import AgentPrompt
from sniffer.broker.client import BrokerClient
from sniffer.dashboard import broker_agents


async def test_owner_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    session = AsyncMock()
    session.execute.side_effect = [
        Mock(first=Mock(return_value=None)),
        Mock(first=Mock(return_value=SimpleNamespace(version=1, prompt="Changed"))),
    ]
    session.scalar.side_effect = [None, 1, 1, 1, None]

    @asynccontextmanager
    async def scope() -> AsyncIterator[Any]:
        yield session

    monkeypatch.setattr(broker_agents, "session_scope", scope)
    monkeypatch.setattr("sniffer.broker.usage.session_scope", scope)
    assert (await broker_agents.agents())["items"][0]["version"] == 0
    update = broker_agents.update
    assert await update("other", "valid", 0) == {"error": "not_found"}
    for invalid in (" ", "x" * 20001, "bad\0"):
        assert await update("sniffer", invalid, 0) == {"error": "invalid_settings"}
    assert await update("sniffer", "valid", -1) == {"error": "invalid_settings"}
    saved = await update("sniffer", "Changed", 0)
    assert saved["version"] == 1
    assert saved == (await broker_agents.agents())["items"][0]
    for expected in (0, 1):
        assert await update("sniffer", "lost", expected) == {"error": "version_conflict"}
    session.commit.assert_awaited_once()


async def test_voice() -> None:
    prompt = "Я" * 20000

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.params["workflow"] == "sniffer-voice"
        assert request.headers["X-Agent-Id"] == "sniffer"
        assert request.headers["X-Prompt-Version"] == "7"
        for field in ("context", "task", "prompt", "file"):
            assert f'name="{field}"'.encode() in request.content
        assert prompt.encode() in request.content
        return httpx.Response(200, json={"text": "ok"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = BrokerClient(http, prompt_source=AsyncMock(return_value=AgentPrompt(7, prompt)))
        assert await client.transcribe(b"audio") == "ok"
