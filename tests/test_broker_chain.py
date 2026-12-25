"""Every model call is one job on the agent's chain. HTTP fakes only, no live model."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from sniffer.agent_app import marketplace_workflow
from sniffer.agent_app.extraction import Original, extract
from sniffer.broker.agent import AgentPrompt
from sniffer.broker.client import BrokerCapError, BrokerClient, BrokerError, BrokerResult
from sniffer.broker.jobs import cap_reason
from sniffer.config import Settings
from sniffer.domain.passport import Category, Passport
from sniffer.domain.records import Listing
from sniffer.search.intake import QueryIntake, intake_schema
from sniffer.search.planner import REPLY_WAIT_S, SearchPlanner
from sniffer.search.prompt import plan_schema
from sniffer.sources.base import RawItem
from sniffer.verifier.guard import guard_schema, screen
from sniffer.verifier.offer_screen import screen_offers, screen_schema
from sniffer.worker.screening import Screening
from tests.test_broker_catalog_job import CATALOG_TOOLS

CODEX = "codex-sub/gpt-6.1-terra"
CLAUDE = "claude-sub/claude-haiku-5-5"
GEMINI = "gemini/gemini-3.1-flash-lite"
CHAIN = (CODEX, CLAUDE, GEMINI)
SCHEMA = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}
MESSAGES: list[dict[str, Any]] = [{"role": "user", "content": "hello"}]

# The broker's own texts (AIbroker, llm_service.cap_message and job_queue).
SPENT_CAP = "daily budget cap reached — retry after 00:00 UTC"
ZERO_CAP = (
    "daily budget cap reached: the cap is $0, so paid models are not allowed "
    "for this project, and no free model answered right now"
)
UNANSWERED = "no provider available for chat:sales (gave up after 8 retries)"


class ChainBroker:
    """The broker's side of `agent.sniffer`: one job, the first model that is up answers it."""

    def __init__(self, *, down: tuple[str, ...] = (), text: str = '{"a": "ok"}') -> None:
        self.down, self.text = down, text
        self.error = UNANSWERED
        self.requests: list[httpx.Request] = []
        self.jobs: dict[str, dict[str, Any]] = {}  # idempotency key -> accepted payload
        self.tried: list[str] = []
        self.lost_submits = 0
        self.lost_polls = 0
        self.finishes_on_cancel = False
        self.pending = False
        self.answers_at = 0.0
        self.now = 0.0
        self.polled, self.cancelled = asyncio.Event(), asyncio.Event()

    @property
    def submits(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == "POST" and r.url.path == "/v1/jobs"]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path.endswith("/cancel"):
            self.cancelled.set()
            return httpx.Response(200, json={"state": "cancel_requested"})
        if path == "/v1/jobs":
            key = request.headers["Idempotency-Key"]
            replay = key in self.jobs
            self.jobs.setdefault(key, json.loads(request.content))
            if self.lost_submits:
                self.lost_submits -= 1
                raise httpx.ReadTimeout("the reply is lost", request=request)
            job_id = list(self.jobs).index(key) + 1
            body: dict[str, Any] = {
                "job_id": job_id,
                "status": "pending",
                "poll_url": f"/v1/jobs/{job_id}",
                "poll_after_s": 2,
            }
            if replay:  # the job's current poll body: the broker gives no `wait_s` here
                return httpx.Response(200, json=body, headers={"Idempotent-Replay": "true"})
            return httpx.Response(202, json={**body, "wait_s": 300})
        if self.lost_polls:
            self.lost_polls -= 1
            if self.lost_polls % 2:
                return httpx.Response(502)
            raise httpx.ConnectError("broker restarts", request=request)
        if self.cancelled.is_set() and not self.finishes_on_cancel:
            return httpx.Response(200, json={"status": "cancelled"})
        waiting = self.pending or self.now < self.answers_at
        if waiting and not self.cancelled.is_set():
            self.polled.set()
            return httpx.Response(200, json={"status": "pending", "poll_after_s": 1})
        return self._answer()

    def _answer(self) -> httpx.Response:
        for model in CHAIN:
            self.tried.append(model)
            if model not in self.down:
                return httpx.Response(
                    200,
                    json={
                        "status": "done",
                        "text": self.text,
                        "provider": model.split("/", 1)[0],
                        "model": model,
                        "finish_reason": "stop",
                    },
                )
        return httpx.Response(200, json={"status": "error", "error": self.error})


@pytest.fixture(autouse=True)
def instant_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    pause = asyncio.sleep

    async def sleep(delay: float) -> None:
        await pause(0)

    monkeypatch.setattr("sniffer.broker.client.asyncio.sleep", sleep)


def client(
    fake: ChainBroker, monkeypatch: pytest.MonkeyPatch, **options: Any
) -> tuple[BrokerClient, list[BrokerResult]]:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    monkeypatch.setattr("sniffer.broker.client.get_settings", lambda: settings)
    accounted: list[BrokerResult] = []

    async def usage(capability: str, result: BrokerResult) -> None:
        accounted.append(result)

    http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    return BrokerClient(http, usage=usage, **options), accounted


async def ask(broker: BrokerClient) -> dict[str, Any]:
    return await broker.structured("private prompt", schema=SCHEMA, schema_name="query_passport")


@pytest.mark.parametrize(
    ("down", "answered"), [((), CODEX), ((CODEX,), CLAUDE), ((CODEX, CLAUDE), GEMINI)]
)
async def test_the_next_model_of_the_chain_answers_the_same_job(
    monkeypatch: pytest.MonkeyPatch, down: tuple[str, ...], answered: str
) -> None:
    fake = ChainBroker(down=down)
    broker, accounted = client(fake, monkeypatch)

    assert await ask(broker) == {"a": "ok"}

    assert fake.tried == [*down, answered]
    assert len(fake.submits) == 1
    assert [result.model for result in accounted] == [answered]


ORIGINAL = Original(
    "chotot",
    "1",
    "https://www.chotot.com/1.htm",
    "Scooter",
    "Selling a scooter",
    datetime(2026, 12, 26, tzinfo=UTC),
)

CALLS: dict[str, Callable[[BrokerClient], Awaitable[Any]]] = {
    "chat": lambda b: b.chat(MESSAGES),
    "intake": lambda b: b.structured("x", schema=intake_schema(), schema_name="query_passport"),
    "planner": lambda b: b.structured("x", schema=plan_schema(["s"]), schema_name="search_plan"),
    "guard": lambda b: screen(
        Passport(category=Category.MOTORBIKE),
        [RawItem("archive", "1", "https://example.com/1", title="Scooter")],
        broker=b,
    ),
    "offer_screen": lambda b: screen_offers(["Scooter"], b),
    "extraction": lambda b: extract(ORIGINAL, b),
}


@pytest.mark.parametrize("name", [*CALLS, "catalog_tools"])
async def test_no_call_goes_around_the_chain(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    fake = ChainBroker(text="{}")
    catalog = name == "catalog_tools"
    broker, _ = client(fake, monkeypatch, catalog_agent=catalog)

    if catalog:
        await broker.chat(MESSAGES, tools=CATALOG_TOOLS, capability="chat:sales")
    else:
        try:
            await CALLS[name](broker)
        except BrokerError:
            pass  # "{}" does not fit every schema; only the request matters here

    [sent] = fake.submits
    assert dict(sent.url.params) == {"queue": "agent.sniffer"}
    body = json.loads(sent.content)
    # Any of these would be refused by the queue or keep the job off the subscriptions.
    assert not {"model", "no_shell"} & set(body)
    assert ("key_tier" in body) is catalog
    assert '"$ref"' not in json.dumps(body)
    assert body["labels"]["agent"] == "sniffer"


def test_only_one_place_in_the_code_creates_model_jobs() -> None:
    src = Path(__file__).resolve().parents[1] / "src" / "sniffer"
    posts: dict[str, set[str]] = {}
    for path in src.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for call in re.findall(r"\.post\(\s*([^,]+),", text):
            if "/v1/" in call or "self._url" in call:
                posts.setdefault(path.name, set()).add(call.strip())
        # A model is named in the owner's chain and nowhere here.
        assert not re.search(r"codex-sub/|claude-sub/|agent:codex|gemini/gemini", text), path.name
    assert posts == {
        "jobs.py": {'f"{base_url}/v1/jobs"', 'f"{base_url}/v1/jobs/{job_id}/cancel"'},
        # The answer of a tool goes to the job that asked for it.
        "catalog_job.py": {'f"{self._url}/{job_id}/tool-results"'},
        # Speech recognition: the chain has no model that reads sound.
        "client.py": {'f"{self._base_url}/v1/transcribe"'},
    }


def test_no_schema_uses_references() -> None:
    """The broker keeps a schema with `$ref` off the subscriptions."""
    for schema in (intake_schema(), plan_schema(["s"]), guard_schema(), screen_schema()):
        assert "$ref" not in json.dumps(schema)


@pytest.mark.parametrize("catalog", [False, True])
async def test_a_repeat_after_a_lost_reply_is_the_same_job(
    monkeypatch: pytest.MonkeyPatch, catalog: bool
) -> None:
    fake = ChainBroker()
    fake.lost_submits = 2
    broker, accounted = client(fake, monkeypatch, catalog_agent=catalog)

    if catalog:
        await broker.chat(MESSAGES, tools=CATALOG_TOOLS, capability="chat:sales")
    else:
        assert await ask(broker) == {"a": "ok"}

    assert len(fake.submits) == 3
    assert len({r.headers["Idempotency-Key"] for r in fake.submits}) == 1
    assert len({r.content for r in fake.submits}) == 1
    assert len(fake.jobs) == 1 and [r.job_id for r in accounted] == [1]


async def test_two_calls_are_two_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = ChainBroker()
    broker, _ = client(fake, monkeypatch)
    await ask(broker)
    await ask(broker)
    assert len(fake.jobs) == 2


async def test_a_broker_that_never_replies_is_a_broker_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = ChainBroker()
    fake.lost_submits = 99
    broker, _ = client(fake, monkeypatch)
    with pytest.raises(BrokerError, match="submit lost"):
        await ask(broker)
    assert len(fake.submits) == 3 and len(fake.jobs) == 1


async def test_a_refused_submit_is_not_repeated(monkeypatch: pytest.MonkeyPatch) -> None:
    posts: list[httpx.Request] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        posts.append(request)
        return httpx.Response(403, text="project lacks scope")

    broker, _ = client(ChainBroker(), monkeypatch)
    broker._client = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    with pytest.raises(BrokerError, match="submit 403"):
        await ask(broker)
    assert len(posts) == 1


async def test_a_lost_poll_keeps_waiting_for_the_same_job(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = ChainBroker()
    fake.lost_polls = 4
    broker, _ = client(fake, monkeypatch)
    assert await ask(broker) == {"a": "ok"}
    assert len(fake.submits) == 1 and not fake.cancelled.is_set()


async def test_an_invalid_answer_is_not_bought_again(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = ChainBroker(text="junk")
    broker, accounted = client(fake, monkeypatch)
    with pytest.raises(BrokerError, match="structured output rejected"):
        await ask(broker)
    assert len(fake.submits) == 1 and len(accounted) == 1


def run_clock(fake: ChainBroker, monkeypatch: pytest.MonkeyPatch) -> None:
    """Pauses of the client move the time of the fake broker and of the client's deadline."""
    pause = asyncio.sleep

    async def sleep(delay: float) -> None:
        fake.now += delay
        await pause(0)

    monkeypatch.setattr("sniffer.broker.client.asyncio.sleep", sleep)
    monkeypatch.setattr("sniffer.broker.client.time.monotonic", lambda: fake.now)


@pytest.mark.parametrize("lost_submits", [0, 1])
async def test_the_last_model_of_the_chain_is_waited_for(
    monkeypatch: pytest.MonkeyPatch, lost_submits: int
) -> None:
    """Also after a lost submit reply, when the broker does not repeat `wait_s`."""
    fake = ChainBroker()
    fake.lost_submits, fake.answers_at = lost_submits, 130
    broker, _ = client(fake, monkeypatch)
    run_clock(fake, monkeypatch)
    assert await ask(broker) == {"a": "ok"}
    assert len(fake.jobs) == 1 and not fake.cancelled.is_set()


@pytest.mark.parametrize("step", ["intake", "planner"])
async def test_a_hung_model_does_not_hold_the_reply_to_the_user(
    monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    fake = ChainBroker()
    fake.pending = True
    broker, _ = client(fake, monkeypatch)
    monkeypatch.setattr(f"sniffer.search.{step}.REPLY_WAIT_S", 0.05)
    async with asyncio.timeout(5):
        if step == "intake":
            assert (await QueryIntake(broker).parse("нужен байк")).category is Category.MOTORBIKE
        else:
            plan = await SearchPlanner(broker).plan(
                Passport(category=Category.MOTORBIKE, city="nha_trang"), ["chotot"]
            )
            assert plan.is_fallback and plan.tasks
    assert fake.cancelled.is_set() and len(fake.submits) == 1


def test_the_user_waits_no_longer_than_before_the_chain() -> None:
    assert REPLY_WAIT_S <= 30


@pytest.mark.parametrize("finishes", [True, False])
async def test_an_overdue_job_is_cancelled_and_a_late_answer_is_used(
    monkeypatch: pytest.MonkeyPatch, finishes: bool
) -> None:
    fake = ChainBroker()
    fake.pending, fake.finishes_on_cancel = True, finishes
    monkeypatch.setattr("sniffer.broker.client.CHAIN_WAIT_S", 0)
    broker, accounted = client(fake, monkeypatch)
    if finishes:
        assert await ask(broker) == {"a": "ok"}
    else:
        with pytest.raises(BrokerCapError, match="no model answered in time") as caught:
            await ask(broker)
        assert caught.value.zero_cap
    assert fake.cancelled.is_set() and len(fake.submits) == 1
    assert len(accounted) == int(finishes)


async def test_a_stopped_caller_leaves_no_job(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = ChainBroker()
    fake.pending = True
    broker, _ = client(fake, monkeypatch)
    task = asyncio.create_task(ask(broker))
    await fake.polled.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert fake.cancelled.is_set() and len(fake.submits) == 1


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        (ZERO_CAP, "zero_cap"),
        (ZERO_CAP.replace("$0,", "$0.50,"), "cap"),
        (ZERO_CAP.replace("$0,", "$0.05,"), "cap"),
        (SPENT_CAP, "cap"),
        (UNANSWERED, "zero_cap"),
        ("route queue agent.sniffer: deadline elapsed", "zero_cap"),
        ("route queue agent.sniffer: no step answered within 210000 ms", "zero_cap"),
        ("provider gemini rejected the request (HTTP 400)", None),
    ],
)
def test_the_kind_of_refusal(text: str, reason: str | None) -> None:
    assert cap_reason(text) == reason


@pytest.mark.parametrize("error", [ZERO_CAP, UNANSWERED])
async def test_when_no_model_answers_a_screening_pass_asks_once_and_keeps_the_cards(
    monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    fake = ChainBroker(down=CHAIN)
    fake.error = error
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
    broker, _ = client(fake, monkeypatch)
    screening = Screening(broker=broker, unscreened=unscreened, apply=apply, clock=lambda: 0.0)

    assert await screening.tick() == 0
    assert await screening.tick() == 0
    assert len(fake.submits) == 1
    apply.assert_not_awaited()


async def test_silence_of_every_model_is_a_broker_refusal_for_the_collector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ends before the task lease does, so the attempt of the task is not spent."""
    fake = ChainBroker()
    fake.pending = True
    broker, _ = client(fake, monkeypatch)
    monkeypatch.setattr(marketplace_workflow, "EXTRACT_WAIT_S", 0.05)
    with pytest.raises(BrokerCapError) as caught:
        await marketplace_workflow._extract(ORIGINAL, broker)
    assert caught.value.zero_cap and fake.cancelled.is_set()


async def test_agent_revision_is_read_once_per_call(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = ChainBroker()
    source = AsyncMock(
        side_effect=[AgentPrompt(4, "First"), AgentPrompt(5, "Second"), RuntimeError("private")]
    )
    broker, _ = client(fake, monkeypatch, prompt_source=source)
    await ask(broker)
    await ask(broker)
    with pytest.raises(BrokerError, match="agent settings unavailable"):
        await ask(broker)
    jobs = list(fake.jobs.values())
    assert [job["labels"]["prompt_version"] for job in jobs] == ["4", "5"]
    assert [r.headers["X-Prompt-Version"] for r in fake.submits] == ["4", "5"]
    for job, prefix in zip(jobs, ["First", "Second"], strict=True):
        assert job["messages"][0]["content"].startswith(prefix)
        assert "query_passport" in job["messages"][0]["content"]
        assert job["messages"][-1]["content"] == "private prompt"
