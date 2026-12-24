"""The Broker's chain budget (`wait_s`) against the Sniffer's own interactive deadline.

The real path runs from the dialogue finder down to HTTP: `CatalogFinder` ->
`search_request` -> `ReadAgent` -> `BrokerClient`. Only the Broker and the
database are fakes. The event loop runs on a virtual clock, so the production
deadline of 45 seconds is tested as is, without waiting for it.
"""

from __future__ import annotations

import asyncio
import json
import selectors
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from sniffer.agent_app import main, main_gateway
from sniffer.agent_app.contracts import MainIdentity
from sniffer.agent_app.main_gateway import MainGateway
from sniffer.bot.catalog_finder import CatalogFinder
from sniffer.bot.conversation import Found
from sniffer.bot.store import Dialogue
from sniffer.broker.agent import AgentPrompt
from sniffer.broker.client import BrokerClient, BrokerResult
from sniffer.config import Settings
from sniffer.domain.catalog_settings import CatalogSettings
from sniffer.domain.passport import Category, Intent, Passport
from sniffer.domain.records import StoredPassport
from sniffer.sources.base import RawItem
from tests.test_broker_tools import CALLS

DEADLINE_S = 45  # CATALOG_AGENT_DEADLINE_S in production
JOB = 71
SUBMIT = "POST /v1/jobs"
CANCEL = f"POST /v1/jobs/{JOB}/cancel"
RESULTS = f"POST /v1/jobs/{JOB}/tool-results"


class _VirtualSelector(selectors.SelectSelector):
    """Instead of sleeping until the next timer, move the clock to it."""

    now = 0.0

    def select(self, timeout: float | None = None) -> list[tuple[selectors.SelectorKey, int]]:
        assert timeout is not None, "every task waits for something that never happens"
        self.now += max(0.0, timeout)
        return super().select(0)


class _VirtualLoop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        self._virtual = _VirtualSelector()
        super().__init__(self._virtual)

    def time(self) -> float:
        return self._virtual.now


def run[T](work: Coroutine[Any, Any, T]) -> T:
    with asyncio.Runner(loop_factory=_VirtualLoop) as runner:
        return runner.run(work)


@dataclass
class ChainBroker:
    """`agent.sniffer` as the caller sees it: every step but the last times out."""

    steps_s: tuple[float, ...]
    submit_s: float = 0
    asks_tool: bool = False
    requests: list[tuple[str, float]] = field(default_factory=list)
    submitted_at: float | None = None
    resumed_at: float | None = None
    cancelled: bool = False

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        call = f"{request.method} {request.url.path}"
        self.requests.append((call, _now()))
        if call == SUBMIT:
            self.submitted_at = _now()
            await asyncio.sleep(self.submit_s)
            wait_s = sum(self.steps_s) + 120
            return httpx.Response(202, json={"job_id": JOB, "wait_s": wait_s})
        if call == RESULTS:
            assert json.loads(request.content)["call_id"] == CALLS[0]["id"]
            self.resumed_at = _now()
            return httpx.Response(202, json={"accepted": True})
        if call == CANCEL:
            self.cancelled = True
            return httpx.Response(200, json={"cancelled": True})
        assert call == f"GET /v1/jobs/{JOB}"
        return httpx.Response(200, json=self._state())

    def _state(self) -> dict[str, Any]:
        if self.cancelled:
            return {"status": "cancelled"}
        if self.asks_tool and self.resumed_at is None:
            return {"status": "pending", "tool_calls": CALLS, "finish_reason": "tool_calls"}
        started = self.resumed_at if self.asks_tool else self.submitted_at
        assert started is not None
        if _now() - started < sum(self.steps_s):
            return {"status": "pending", "poll_after_s": 1}
        return {"status": "done", "text": "One scooter found", "finish_reason": "stop"}

    def count(self, call: str) -> int:
        return sum(seen == call for seen, _ in self.requests)

    def at(self, call: str) -> float:
        return next(when for seen, when in self.requests if seen == call)


@dataclass
class Outcome:
    found: Found
    seconds: float


@dataclass
class Bot:
    ask: Callable[[ChainBroker], Outcome]
    answers: list[main.CatalogAnswer]
    accounted: list[int | None]
    listings: AsyncMock
    plain: Found


def _now() -> float:
    return asyncio.get_running_loop().time()


@pytest.fixture
def bot(monkeypatch: pytest.MonkeyPatch) -> Bot:
    passport = Passport(city="nha_trang", category=Category.MOTORBIKE, intent=Intent.RENT)
    stored = StoredPassport(id=10, user_id=7, version=2, passport=passport, root_id=9)
    ownership, catalog, policy = AsyncMock(), AsyncMock(), AsyncMock()
    ownership.owned.return_value = stored
    catalog.search.return_value = [{"observation": _observation()}]
    policy.current.return_value = (0, CatalogSettings())

    @asynccontextmanager
    async def sessions() -> AsyncIterator[AsyncMock]:
        yield AsyncMock()

    async def prompt() -> AgentPrompt:
        return AgentPrompt()

    async def without_owner_reads(gateway: MainGateway) -> MainGateway:
        return gateway

    def gateway(identity: MainIdentity) -> MainGateway:
        return MainGateway(identity, sessions)

    monkeypatch.setenv("CATALOG_AGENT_DEADLINE_S", str(DEADLINE_S))
    monkeypatch.setattr(main, "get_settings", Settings)
    monkeypatch.setattr(main, "MainGateway", gateway)
    monkeypatch.setattr(main, "with_owner_reads", without_owner_reads)
    monkeypatch.setattr(main, "current_prompt", prompt)
    monkeypatch.setattr(main, "AgentRequestRepository", lambda s: ownership)
    monkeypatch.setattr(main, "CatalogSettingsRepository", lambda s: policy)
    monkeypatch.setattr(main_gateway, "AgentRequestRepository", lambda s: ownership)
    monkeypatch.setattr(main_gateway, "CatalogObservationRepository", lambda s: catalog)

    accounted: list[int | None] = []

    async def account(capability: str, result: BrokerResult) -> None:
        accounted.append(result.job_id)

    monkeypatch.setattr(main, "default_usage_sink", account)

    answers: list[main.CatalogAnswer] = []
    search = main.search_request

    async def recorded(*args: int, allow_collection: bool) -> main.CatalogAnswer:
        answer = await search(*args, allow_collection=allow_collection)
        answers.append(answer)
        return answer

    monkeypatch.setattr(main, "search_request", recorded)

    plain = Found([RawItem("archive", "sql", "https://example.com/sql")])
    listings = AsyncMock(return_value=plain)
    settings = Settings(catalog_mode="listings_pilot", catalog_pilot_user_ids=(7,))
    finder = CatalogFinder(legacy=AsyncMock(), listings=listings, settings=lambda: settings)

    def ask(broker: ChainBroker) -> Outcome:
        def client(**options: Any) -> BrokerClient:
            return BrokerClient(httpx.AsyncClient(transport=httpx.MockTransport(broker)), **options)

        monkeypatch.setattr(main, "BrokerClient", client)

        async def search_once() -> Outcome:
            started = _now()
            found = await finder(Dialogue(user_id=7, passport=stored))
            seconds = _now() - started
            # A stray retry or a second answer would show up after the reply.
            await asyncio.sleep(600)
            return Outcome(found, seconds)

        return run(search_once())

    return Bot(ask, answers, accounted, listings, plain)


def _observation() -> dict[str, Any]:
    text = "Сдам в аренду скутер Honda Vision в Нячанге"
    return {
        "source": "chotot",
        "external_id": "1",
        "url": "https://www.chotot.com/1",
        "fetched_at": datetime(2026, 12, 24, tzinfo=UTC).isoformat(),
        "title": text,
        "raw_text": text,
        "extractor_version": "test",
        "facts": {},
        "evidence": [],
    }


@pytest.mark.parametrize("asks_tool", [False, True])
def test_last_model_answering_just_before_the_deadline_is_used(bot: Bot, asks_tool: bool) -> None:
    broker = ChainBroker(steps_s=(20, 15, 8.5), asks_tool=asks_tool)

    outcome = bot.ask(broker)

    assert 43 < outcome.seconds < DEADLINE_S
    assert [item.external_id for item in outcome.found.items] == ["1"]
    assert [answer.agent_failed for answer in bot.answers] == [False]
    bot.listings.assert_not_awaited()
    assert broker.count(SUBMIT) == 1 and broker.count(RESULTS) == int(asks_tool)
    assert broker.count(CANCEL) == 0
    assert bot.accounted == [JOB]


@pytest.mark.parametrize("asks_tool", [False, True])
def test_own_deadline_cancels_once_and_gives_the_plain_catalog(bot: Bot, asks_tool: bool) -> None:
    # The advertised 300 seconds do not extend the time a person waits in the chat.
    broker = ChainBroker(steps_s=(90, 60, 30), asks_tool=asks_tool)

    outcome = bot.ask(broker)

    assert outcome.found is bot.plain
    bot.listings.assert_awaited_once()
    assert [answer.agent_failed for answer in bot.answers] == [True]
    assert broker.count(SUBMIT) == 1
    assert broker.count(CANCEL) == 1
    assert broker.at(CANCEL) == pytest.approx(DEADLINE_S, abs=0.1)
    assert outcome.seconds == pytest.approx(DEADLINE_S, abs=0.5)
    # The cancelled job is confirmed and never asked for again.
    assert broker.requests[-1][0].startswith("GET ") and broker.requests[-1][1] < DEADLINE_S + 0.5
    assert bot.accounted == []


def test_deadline_during_submit_does_not_submit_again(bot: Bot) -> None:
    # The job id never arrives, so there is nothing to cancel by: only a repeat is ruled out.
    broker = ChainBroker(steps_s=(5,), submit_s=60)

    outcome = bot.ask(broker)

    assert outcome.found is bot.plain
    bot.listings.assert_awaited_once()
    assert outcome.seconds == pytest.approx(DEADLINE_S, abs=0.5)
    assert broker.count(SUBMIT) == 1
    assert bot.accounted == []
