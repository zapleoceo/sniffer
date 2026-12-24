"""Exercise the subscription prefix and its old fallback over mock HTTP only."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any, Final
from unittest.mock import AsyncMock

import httpx
import pytest

from sniffer.broker.client import BrokerCapError, BrokerClient, BrokerError, BrokerResult
from sniffer.broker.primary import PrimaryStopped, _guard, cap_reason
from sniffer.config import Settings
from sniffer.domain.records import Listing
from sniffer.worker.screening import Screening

TERRA: Final = "codex-sub/gpt-6.1-terra"
LITE = "gemini/gemini-3.5-flash-lite"
SCHEMA = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}


# The broker's own texts (AIbroker, llm_service.cap_message).
CAP_TEXTS = {
    "cap": "daily budget cap reached — retry after 00:00 UTC",
    "zero_cap": (
        "daily budget cap reached: the cap is $0, so paid models are not allowed "
        "for this project, and no free model answered right now"
    ),
}


class Broker:
    def __init__(self, primary: str = "done", old: str = "done") -> None:
        self.primary, self.old = primary, old
        self.jobs: list[dict[str, Any]] = []
        self.calls: list[tuple[str, str]] = []
        self.keys: list[str | None] = []
        self.cancelled = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        if path.endswith("/cancel"):
            self.cancelled = True
            state = "already_terminal" if self.primary.startswith("race_") else "cancel_requested"
            return httpx.Response(200, json={"state": state})
        if request.method == "POST":
            body = json.loads(request.content)
            assert request.headers["X-Agent-Id"] == body["labels"]["agent"] == "sniffer"
            assert request.headers["X-Prompt-Version"] == body["labels"]["prompt_version"]
            self.jobs.append(body)
            self.keys.append(request.headers.get("Idempotency-Key"))
            if body.get("model") == TERRA:
                if self.primary == "submit_timeout":
                    raise httpx.ReadTimeout("ambiguous submit", request=request)
                if self.primary.isdigit():
                    return httpx.Response(int(self.primary), text="rejected")
            return httpx.Response(202, json={"job_id": len(self.jobs)})
        job = int(path.rsplit("/", 1)[1])
        primary = self.jobs[job - 1].get("model") == TERRA
        mode = self.primary if primary else self.old
        if primary and mode.startswith("race_"):
            if not self.cancelled:
                raise httpx.ReadTimeout("poll timeout", request=request)
            mode = mode.removeprefix("race_")
            if mode in {"401", "403"}:
                return httpx.Response(int(mode), text="access refused")
        if primary and mode == "tool_wait":
            return httpx.Response(
                200,
                json={
                    "status": "cancelled" if self.cancelled else "pending",
                    "tool_calls": [{"id": "call1"}],
                    "poll_after_s": None,
                },
            )
        if primary and mode in {"timeout", "cancel_pending"}:
            if not self.cancelled:
                raise httpx.ReadTimeout("poll timeout", request=request)
            return httpx.Response(
                200,
                json={
                    "status": "cancelled" if mode == "timeout" else "running",
                },
            )
        if mode in {"error", "cap", "zero_cap"}:
            return httpx.Response(
                200,
                json={
                    "status": "error",
                    "error": CAP_TEXTS.get(mode, "unavailable"),
                },
            )
        return httpx.Response(
            200,
            json={
                "status": "done",
                "text": "" if mode == "empty" else ("junk" if mode == "invalid" else '{"a":"ok"}'),
                "provider": "codex-sub" if primary else "gemini",
                "model": TERRA if primary else "gemini-3.5-flash-lite",
                "billing_type": "subscription" if primary else "api",
                "finish_reason": "stop",
                "refusal": mode == "refusal",
            },
        )


def client(fake: Broker, monkeypatch: pytest.MonkeyPatch, **settings: Any) -> BrokerClient:
    cfg = Settings(
        _env_file=None,
        broker_primary_model=TERRA,  # type: ignore[call-arg]
        broker_primary_cancel_timeout_s=1,
        **settings,
    )
    monkeypatch.setattr("sniffer.broker.client.get_settings", lambda: cfg)
    return BrokerClient(httpx.AsyncClient(transport=httpx.MockTransport(fake)))


async def ask(c: BrokerClient, schema_name: str = "query_passport") -> dict[str, Any]:
    return await c.structured("private prompt", schema=SCHEMA, schema_name=schema_name)


async def test_terra_success_is_only_job(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = Broker()
    assert await ask(client(fake, monkeypatch)) == {"a": "ok"}
    assert len(fake.jobs) == 1
    assert fake.keys[0]
    assert "max_tokens" not in fake.jobs[0] and "temperature" not in fake.jobs[0]
    assert fake.jobs[0]["no_shell"] is True
    assert fake.jobs[0]["labels"] == {
        "workflow": "sniffer-primary",
        "agent": "sniffer",
        "prompt_version": "0",
    }


@pytest.mark.parametrize("mode", ["error", "empty", "invalid", "refusal", "400", "503"])
async def test_one_primary_then_unchanged_role_pin(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    fake = Broker(mode)
    assert await ask(client(fake, monkeypatch)) == {"a": "ok"}
    assert [j.get("model") for j in fake.jobs] == [TERRA, LITE]
    assert fake.jobs[1]["max_tokens"] == 2048
    assert fake.jobs[1]["temperature"] == 0.1


async def test_old_chain_not_reentered_through_primary(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = Broker("invalid", "invalid")
    with pytest.raises(BrokerError):
        await ask(client(fake, monkeypatch))
    assert [j.get("model") for j in fake.jobs] == [TERRA, LITE, None]


async def test_unpinned_role_retains_old_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = Broker("error")
    assert await ask(client(fake, monkeypatch), "search_plan") == {"a": "ok"}
    assert [j.get("model") for j in fake.jobs] == [TERRA, None]


@pytest.mark.parametrize("mode", ["401", "403", "500", "submit_timeout", "cancel_pending"])
async def test_uncertain_or_denied_never_starts_paid_fallback(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    fake = Broker(mode)
    with pytest.raises(BrokerError):
        await ask(client(fake, monkeypatch))
    assert len(fake.jobs) == 1


@pytest.mark.parametrize("mode", ["cap", "zero_cap", "race_cap", "race_zero_cap"])
async def test_cap_remains_terminal(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    fake = Broker(mode)
    with pytest.raises(BrokerCapError) as caught:
        await ask(client(fake, monkeypatch))
    assert len(fake.jobs) == 1
    assert caught.value.zero_cap is mode.endswith("zero_cap")


@pytest.mark.parametrize("mode", ["cap", "zero_cap"])
async def test_old_chain_tells_a_zero_cap_from_a_spent_one(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    fake = Broker("error", mode)
    with pytest.raises(BrokerCapError) as caught:
        await ask(client(fake, monkeypatch))
    assert len(fake.jobs) == 2
    assert caught.value.zero_cap is (mode == "zero_cap")


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        (CAP_TEXTS["zero_cap"], "zero_cap"),
        (CAP_TEXTS["zero_cap"].replace("$0,", "$0.50,"), "cap"),
        (CAP_TEXTS["zero_cap"].replace("$0,", "$0.05,"), "cap"),
        (CAP_TEXTS["cap"], "cap"),
        ("no provider available", None),
    ],
)
def test_a_fractional_cap_is_not_zero(text: str, reason: str | None) -> None:
    assert cap_reason(text) == reason


async def test_a_refused_screening_pass_asks_the_broker_for_one_batch_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Subscription is down, the cap is zero: one batch, not one request per listing."""
    fake = Broker("error", "zero_cap")
    cards = [
        Listing(
            id=n,
            raw_message_id=None,
            deal_type="sell",
            category="motorbike",
            city="nha_trang",
            title=f"Lead {n}",
            summary=f"Lead {n}",
            tg_link=f"https://t.me/c/1/{n}",
            posted_at=datetime(2026, 12, 24, tzinfo=UTC),
        )
        for n in range(1, 100)
    ]

    async def unscreened(limit: int) -> list[Listing]:
        return cards[:limit]

    apply = AsyncMock()
    screening = Screening(
        broker=client(fake, monkeypatch), unscreened=unscreened, apply=apply, clock=lambda: 0.0
    )

    assert await screening.tick() == 0
    assert await screening.tick() == 0
    # The subscription attempt and the ordinary chain, both for the same first batch.
    assert len(fake.jobs) == 2
    apply.assert_not_awaited()


@pytest.mark.parametrize("mode", ["cap", "zero_cap"])
def test_http_refusal_keeps_the_kind_of_cap(mode: str) -> None:
    with pytest.raises(PrimaryStopped) as caught:
        _guard(httpx.Response(503, json={"detail": CAP_TEXTS[mode]}))
    assert caught.value.reason == mode


async def test_timeout_confirms_cancellation_before_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Broker("timeout")
    assert await ask(client(fake, monkeypatch)) == {"a": "ok"}
    assert fake.calls[:5] == [
        ("POST", "/v1/jobs"),
        ("GET", "/v1/jobs/1"),
        ("POST", "/v1/jobs/1/cancel"),
        ("GET", "/v1/jobs/1"),
        ("POST", "/v1/jobs"),
    ]


async def test_plain_chat_uses_primary_but_tools_keep_native_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Broker()
    c = client(fake, monkeypatch)
    await c.chat([{"role": "user", "content": "hello"}])
    tools = [{"type": "function", "function": {"name": "search", "parameters": {}}}]
    await c.chat([{"role": "user", "content": "hello"}], tools=tools)
    assert [j.get("model") for j in fake.jobs] == [TERRA, None]
    assert fake.jobs[1]["tools"] == tools and "no_shell" not in fake.jobs[1]


async def test_wall_deadline_cancels_known_job(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = Broker()

    async def slow(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and not fake.cancelled:
            await asyncio.sleep(10)
        return fake(request)

    c = client(fake, monkeypatch, broker_primary_timeout_s=1)
    c._client = httpx.AsyncClient(transport=httpx.MockTransport(slow))
    assert await ask(c) == {"a": "ok"}
    assert fake.cancelled
    assert [j.get("model") for j in fake.jobs] == [TERRA]


async def test_caller_cancellation_cancels_job_without_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Broker()
    polling = asyncio.Event()

    async def slow(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and not fake.cancelled:
            polling.set()
            await asyncio.sleep(10)
        return fake(request)

    c = client(fake, monkeypatch)
    c._client = httpx.AsyncClient(transport=httpx.MockTransport(slow))
    task = asyncio.create_task(ask(c))
    await polling.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert fake.cancelled and len(fake.jobs) == 1


async def test_pending_tool_callback_is_cancelled_before_native_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Broker("tool_wait")
    c = client(fake, monkeypatch)
    assert await ask(c) == {"a": "ok"}
    assert fake.cancelled
    assert [j.get("model") for j in fake.jobs] == [TERRA, LITE]
    assert not any(path.endswith("/tool-results") for _, path in fake.calls)


@pytest.mark.parametrize("mode", ["done", "race_done"])
async def test_billing_mismatch_stops_without_paid_fallback(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    fake = Broker(mode)

    def untrusted(request: httpx.Request) -> httpx.Response:
        response = fake(request)
        if request.method == "GET":
            return httpx.Response(200, json={**response.json(), "billing_type": "api"})
        return response

    c = client(fake, monkeypatch)
    c._client = httpx.AsyncClient(transport=httpx.MockTransport(untrusted))
    with pytest.raises(BrokerError, match="not attested"):
        await ask(c)
    assert len(fake.jobs) == 1


@pytest.mark.parametrize("mode", ["done", "invalid"])
async def test_cancel_race_done_is_validated_and_accounted(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    fake = Broker(f"race_{mode}")
    c = client(fake, monkeypatch)
    accounted: list[BrokerResult] = []

    async def usage(capability: str, result: BrokerResult) -> None:
        accounted.append(result)

    c._usage = usage
    assert await ask(c) == {"a": "ok"}
    expected = [TERRA] if mode == "done" else [TERRA, LITE]
    assert [j.get("model") for j in fake.jobs] == expected
    assert [r.job_id for r in accounted] == list(range(1, len(expected) + 1))
    assert accounted[0].model == TERRA


@pytest.mark.parametrize("mode", ["cap", "401", "403"])
async def test_cancel_reconciliation_preserves_cap_and_access_guards(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    fake = Broker(f"race_{mode}")
    c = client(fake, monkeypatch)
    with pytest.raises(BrokerCapError if mode == "cap" else BrokerError):
        await ask(c)
    assert fake.cancelled and len(fake.jobs) == 1


async def test_tool_history_never_enables_subscription_builtin_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Broker()
    c = client(fake, monkeypatch)
    await c.chat([{"role": "tool", "content": "result", "tool_call_id": "call1"}])
    assert len(fake.jobs) == 1 and "model" not in fake.jobs[0]


@pytest.mark.parametrize("model", ["", TERRA, "codex-sub/synthetic-model-2"])
def test_primary_model_accepts_subscription_catalog_ids(model: str) -> None:
    cfg = Settings(_env_file=None, broker_primary_model=model)  # type: ignore[call-arg]
    assert cfg.broker_primary_model == model


@pytest.mark.parametrize("model", ["api/model", "codex-sub/", "codex-sub/a b", "codex-sub/a/b"])
def test_primary_model_rejects_other_routes_and_malformed_ids(model: str) -> None:
    with pytest.raises(ValueError):
        Settings(_env_file=None, broker_primary_model=model)  # type: ignore[call-arg]


async def test_agent_revision_pinned_per_task(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from sniffer.broker.agent import AgentPrompt

    fake = Broker("error")
    c = client(fake, monkeypatch)
    source = AsyncMock(
        side_effect=[AgentPrompt(4, "First"), AgentPrompt(5, "Second"), RuntimeError("private")]
    )
    c._prompt_source = source
    await ask(c)
    await ask(c)
    with pytest.raises(BrokerError, match="agent settings unavailable"):
        await ask(c)
    assert [job["labels"]["prompt_version"] for job in fake.jobs] == ["4", "4", "5", "5"]
    for job, prefix in zip(fake.jobs, ["First", "First", "Second", "Second"], strict=True):
        assert job["messages"][0]["content"].startswith(prefix)
        assert "query_passport" in job["messages"][0]["content"]
        assert job["messages"][-1]["content"] == "private prompt"
