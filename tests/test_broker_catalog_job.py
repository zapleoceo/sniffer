"""The catalog queue distinguishes paused subscriptions from finished API turns."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from sniffer.broker.client import BrokerClient, BrokerError, BrokerResult
from tests.test_broker_tools import CALLS

CATALOG_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {"name": name, "parameters": {"type": "object"}, "strict": True},
    }
    for name in ("catalog_search", "catalog_coverage")
]
MESSAGES: list[dict[str, Any]] = [{"role": "user", "content": "Read the catalog"}]
HISTORY: list[dict[str, Any]] = [
    *MESSAGES,
    {"role": "assistant", "content": None, "tool_calls": CALLS},
    {"role": "tool", "tool_call_id": "call-1", "content": '{"items":[]}'},
]


@pytest.mark.parametrize("subscription", [True, False])
async def test_round_trip_accounts_only_finished_jobs(subscription: bool) -> None:
    submissions: list[httpx.Request] = []
    continuations: list[httpx.Request] = []
    accounted: list[int | None] = []

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/jobs":
            submissions.append(request)
            assert request.url.params["queue"] == "agent.sniffer"
            body = json.loads(request.content)
            assert request.headers["X-Agent-Id"] == body["labels"]["agent"] == "sniffer"
            assert body["messages"][0]["role"] == "system"
            assert body["key_tier"] == "free" and "model" not in body
            assert body["tools"] == CATALOG_TOOLS and body["tool_choice"] == "auto"
            return httpx.Response(202, json={"job_id": len(submissions)})
        if path.endswith("/tool-results"):
            continuations.append(request)
            assert path == "/v1/jobs/1/tool-results"
            assert json.loads(request.content) == {
                "call_id": "call-1",
                "success": True,
                "content": '{"items":[]}',
            }
            return httpx.Response(202, json={"accepted": True})
        if path == "/v1/jobs/1" and not continuations:
            return httpx.Response(
                200,
                json={
                    "status": "pending" if subscription else "done",
                    "tool_calls": CALLS,
                    "finish_reason": "tool_calls",
                    "text": None,
                },
            )
        return httpx.Response(200, json={"status": "done", "text": "No matches"})

    async def account(capability: str, result: BrokerResult) -> None:
        assert capability == "chat:sales"
        accounted.append(result.job_id)

    client = BrokerClient(
        httpx.AsyncClient(transport=httpx.MockTransport(handle)),
        usage=account,
        catalog_agent=True,
    )
    try:
        first = await client.chat(MESSAGES, tools=CATALOG_TOOLS, capability="chat:sales")
        assert first.tool_calls == CALLS and first.text == ""
        assert accounted == ([] if subscription else [1])
        last = await client.chat(HISTORY, tools=CATALOG_TOOLS, capability="chat:sales")
        assert last.text == "No matches"
    finally:
        await client.aclose()
    assert len(continuations) == int(subscription)
    assert accounted == ([1] if subscription else [1, 2])
    if not subscription:
        assert json.loads(submissions[1].content)["messages"][1:] == HISTORY


@pytest.mark.parametrize("mismatch", [True, False])
async def test_callback_failure_cancels_the_same_job_without_resubmitting(mismatch: bool) -> None:
    requests: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        requests.append(f"{request.method} {path}")
        if path == "/v1/jobs":
            return httpx.Response(202, json={"job_id": 7})
        if path.endswith("/tool-results"):
            return httpx.Response(409)
        if path.endswith("/cancel"):
            return httpx.Response(200)
        if "POST /v1/jobs/7/cancel" in requests:
            return httpx.Response(200, json={"status": "cancelled"})
        return httpx.Response(
            200, json={"status": "pending", "tool_calls": CALLS, "finish_reason": "tool_calls"}
        )

    client = BrokerClient(
        httpx.AsyncClient(transport=httpx.MockTransport(handle)), catalog_agent=True
    )
    try:
        await client.chat(MESSAGES, tools=CATALOG_TOOLS, capability="chat:sales")
        with pytest.raises(BrokerError):
            await client.chat(
                MESSAGES if mismatch else HISTORY, tools=CATALOG_TOOLS, capability="chat:sales"
            )
    finally:
        await client.aclose()
    assert requests == [
        "POST /v1/jobs",
        "GET /v1/jobs/7",
        *([] if mismatch else ["POST /v1/jobs/7/tool-results"]),
        "POST /v1/jobs/7/cancel",
        "GET /v1/jobs/7",
    ]
