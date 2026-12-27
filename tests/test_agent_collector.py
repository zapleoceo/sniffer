"""Finite worker orchestration and source-grounded extraction without paid calls."""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from sniffer.agent_app import collector, collector_gateway, marketplace_workflow, scenario_router
from sniffer.agent_app.collector_gateway import CollectorGateway, Sessions
from sniffer.agent_app.contracts import CollectionScope
from sniffer.agent_app.extraction import Original, extract, observation
from sniffer.broker.client import BrokerCapError, BrokerClient
from sniffer.config import Settings
from sniffer.db.repositories.collection_sources import CollectionSourceRepository
from sniffer.db.repositories.collection_tasks import CollectionLease, LeaseLost
from sniffer.runtime.service import until_stopped

NOW = datetime.now(UTC)
Storage = tuple[SimpleNamespace, Sessions, list[int]]
LEASE = CollectionLease(
    11,
    "trusted",
    {
        "city": "nha_trang",
        "category": "motorbike",
        "deal_type": "sell",
        "sources": ["chotot", "archive"],
    },
    1,
    NOW + timedelta(seconds=180),
)
SOURCE = Original(
    "chotot",
    "123",
    "https://www.chotot.com/123.htm",
    "Scooter",
    "Selling scooter in Nha Trang for 5000000 VND",
    NOW,
)
FACTS: dict[str, Any] = {
    "facts": {
        "city": "nha_trang",
        "category": "motorbike",
        "deal_type": "sell",
        "price_vnd": 5000000,
        "active": True,
    },
    "evidence": [
        {"field": "city", "quote": "Nha Trang"},
        {"field": "category", "quote": "scooter"},
        {"field": "deal_type", "quote": "Selling"},
        {"field": "active", "quote": "Selling"},
        {"field": "price_vnd", "quote": "5000000 VND"},
    ],
}


@pytest.fixture
def storage(monkeypatch: pytest.MonkeyPatch) -> Storage:
    repo = SimpleNamespace(
        claim=AsyncMock(return_value=LEASE),
        claim_reply=AsyncMock(return_value=None),
        require_lease=AsyncMock(),
        complete=AsyncMock(),
        fail=AsyncMock(),
        release_after_reply=AsyncMock(),
        release=AsyncMock(),
        heartbeat=AsyncMock(),
    )
    session = SimpleNamespace(commit=AsyncMock())
    active = []

    @asynccontextmanager
    async def sessions() -> AsyncIterator[AsyncSession]:
        active.append(1)
        try:
            yield cast(AsyncSession, session)
        finally:
            active.pop()

    monkeypatch.setattr(collector, "CollectionTaskRepository", lambda _: repo)
    monkeypatch.setattr(collector_gateway, "CollectionTaskRepository", lambda _: repo)
    monkeypatch.setattr(collector, "queue_answers", AsyncMock(return_value=0))
    monkeypatch.setattr(collector, "queue_failure_answers", AsyncMock(return_value=0))
    monkeypatch.setattr(collector, "queue_cap_answers", AsyncMock(return_value=0))
    return repo, sessions, active


async def test_chotot_receives_only_structured_server_owned_criteria(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = SimpleNamespace(degraded=False, search=AsyncMock(return_value=[]), aclose=AsyncMock())
    monkeypatch.setattr(collector_gateway, "ChototSource", lambda: adapter)
    scope = CollectionScope.model_validate(
        {
            "city": "nha_trang",
            "category": "motorbike",
            "deal_type": "sell",
            "sources": ["chotot"],
            "criteria": {
                "key": "a" * 64,
                "brand": "honda",
                "model": "lead",
                "transmission": "automatic",
                "budget_min": 2_000_000,
                "budget_max": 10_000_000,
                "budget_currency": "VND",
            },
        }
    )
    assert await collector_gateway.fetch_source("chotot", scope, 6) == []
    query, params = adapter.search.await_args.args
    assert query == "honda lead"
    assert params["attributes"] == {
        "brand": "honda",
        "model": "lead",
        "transmission": "automatic",
    }
    assert params["budget"] == {"min": 2_000_000, "max": 10_000_000, "currency": "VND"}


async def test_collector_searches_the_complete_normalized_model_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = SimpleNamespace(degraded=False, search=AsyncMock(return_value=[]), aclose=AsyncMock())
    monkeypatch.setattr(collector_gateway, "ChototSource", lambda: adapter)
    scope = CollectionScope.model_validate(
        {
            "city": "nha_trang",
            "category": "motorbike",
            "deal_type": "sell",
            "sources": ["chotot"],
            "criteria": {"key": "d" * 64, "brand": "honda", "model": "air_blade"},
        }
    )

    await collector_gateway.fetch_source("chotot", scope, 6)

    assert adapter.search.await_args.args[0] == "honda air blade"


async def test_usd_budget_is_converted_before_chotot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = SimpleNamespace(degraded=False, search=AsyncMock(return_value=[]), aclose=AsyncMock())
    monkeypatch.setattr(collector_gateway, "ChototSource", lambda: adapter)
    monkeypatch.setattr(collector_gateway, "usd_vnd_rate", AsyncMock(return_value=25_000.0))
    scope = CollectionScope.model_validate(
        {
            "city": "da_nang",
            "category": "motorbike",
            "deal_type": "sell",
            "sources": ["chotot"],
            "criteria": {
                "key": "b" * 64,
                "budget_min": 100,
                "budget_max": 500,
                "budget_currency": "USD",
            },
        }
    )
    await collector_gateway.fetch_source("chotot", scope, 6)
    assert adapter.search.await_args.args[1]["budget"] == {
        "min": 2_500_000,
        "max": 12_500_000,
        "currency": "VND",
    }


async def test_stale_scope_cannot_call_chotot_for_unsupported_market(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = AsyncMock()
    monkeypatch.setattr(collector_gateway, "ChototSource", adapter)
    scope = CollectionScope.model_validate(
        {
            "city": "nha_trang",
            "category": "apartment",
            "deal_type": "rent_out",
            "sources": ["chotot"],
        }
    )
    with pytest.raises(ValueError, match="source_not_supported"):
        await collector_gateway.fetch_source("chotot", scope, 6)
    adapter.assert_not_called()


async def test_archive_query_is_narrowed_before_bounded_originals_are_read() -> None:
    result = SimpleNamespace(mappings=lambda: [])
    session = SimpleNamespace(execute=AsyncMock(return_value=result))
    scope = CollectionScope.model_validate(
        {
            "city": "nha_trang",
            "category": "apartment",
            "deal_type": "rent_out",
            "sources": ["archive"],
            "criteria": {
                "key": "c" * 64,
                "rooms": 1,
                "furnished": True,
                "districts": ["loc_tho"],
                "must_have": ["sea view"],
                "deal_breakers": ["broker"],
                "budget_max": 10_000_000,
                "budget_currency": "VND",
            },
        }
    )
    assert (
        await CollectionSourceRepository(cast(AsyncSession, session)).archive(
            scope.model_dump(mode="json"), limit=6
        )
        == []
    )
    statement, params = session.execute.await_args.args
    sql = str(statement)
    assert not sql.lstrip().startswith("#"), "Python lint comments are not SQL"
    assert "LEFT JOIN listings" in sql
    assert "r.stage IN ('extracted','duplicate')" in sql, "rejected rows are never read"
    assert "r.gate_signals @>" in sql and "r.text ~* :rental_pattern" in sql
    assert "l.attributes @>" in sql and "l.district = ANY" in sql
    assert "PARTITION BY r.text_hash" in sql
    assert "r.text ILIKE :must_0" in sql and "r.text NOT ILIKE :break_0" in sql
    assert params["budget_max"] == 10_000_000


async def test_archive_receives_usd_budget_as_live_vnd(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class Repo:
        def __init__(self, _session: object) -> None:
            pass

        async def archive(self, scope: dict[str, object], *, limit: int) -> list[object]:
            captured.update(scope)
            return [
                {
                    "chat_tg_id": 1,
                    "msg_id": 2,
                    "username": "group_name",
                    "text": "Renting a room",
                    "posted_at": NOW,
                    "ingested_at": NOW,
                    "chat_city": "nha_trang",
                }
            ]

    @asynccontextmanager
    async def sessions() -> AsyncIterator[AsyncSession]:
        yield cast(AsyncSession, SimpleNamespace())

    monkeypatch.setattr(collector_gateway, "session_scope", sessions)
    monkeypatch.setattr(collector_gateway, "CollectionSourceRepository", Repo)
    monkeypatch.setattr(collector_gateway, "usd_vnd_rate", AsyncMock(return_value=25_000.0))
    scope = CollectionScope.model_validate(
        {
            "city": "nha_trang",
            "category": "room",
            "deal_type": "rent_out",
            "sources": ["archive"],
            "criteria": {
                "key": "d" * 64,
                "budget_min": 100,
                "budget_max": 500,
                "budget_currency": "USD",
            },
        }
    )
    [original] = await collector_gateway.fetch_source("archive", scope, 6)
    assert original.chat_city == "nha_trang" and original.posted_at == NOW
    assert captured["criteria"]["budget_min"] == 2_500_000  # type: ignore[index]
    assert captured["criteria"]["budget_currency"] == "VND"  # type: ignore[index]


@pytest.mark.parametrize("currency", ["USD", "EUR", "RUB"])
async def test_archive_refuses_a_budget_it_cannot_compare(currency: str) -> None:
    """Все цены карточек лежат в донгах; бюджет в другой валюте сравнить не с чем.

    Замер 18.09.2026: репозиторий принимал бюджет в долларах и «фильтровал» его
    по колонке `price_usd_month`, которую не заполняет никто (0 из 10 250
    карточек). Условие `IS NULL OR …` пропускало всё: на «до 500 USD» 5 строк из
    12 оказались дороже потолка (14–17 млн при потолке 12.97 млн). Боевой путь
    это не задевало — gateway переводит доллары в донги раньше, — но репозиторий
    изображал фильтр, которого не было, и первый же новый вызывающий получил бы
    выдачу без бюджета. Молча не фильтровать хуже, чем отказаться: отказ виден.
    """
    session = SimpleNamespace(execute=AsyncMock())
    scope = {
        "city": "nha_trang",
        "category": "apartment",
        "deal_type": "rent_out",
        "criteria": {"key": "e" * 64, "budget_max": 500, "budget_currency": currency},
    }

    with pytest.raises(ValueError, match="archive_budget_must_be_vnd"):
        await CollectionSourceRepository(cast(AsyncSession, session)).archive(scope, limit=6)
    session.execute.assert_not_awaited()


async def test_archive_filters_a_dong_budget_by_the_stored_price() -> None:
    """Донги сравниваются с `price_amount` — единственной колонкой, где цена есть."""
    result = SimpleNamespace(mappings=lambda: [])
    session = SimpleNamespace(execute=AsyncMock(return_value=result))
    scope = {
        "city": "nha_trang",
        "category": "apartment",
        "deal_type": "rent_out",
        "criteria": {"key": "e" * 64, "budget_max": 13_000_000, "budget_currency": "VND"},
    }

    await CollectionSourceRepository(cast(AsyncSession, session)).archive(scope, limit=6)

    statement, params = session.execute.await_args.args
    assert "c.city AS chat_city" in str(statement)
    assert "l.price_amount<=:budget_max" in str(statement)
    assert "price_usd_month" not in str(statement)
    assert params["budget_max"] == 13_000_000


async def test_archive_gets_no_budget_when_there_is_no_rate_for_its_currency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Евро и рубли в донги перевести нечем — архив ищет без бюджета, явно.

    Так было и раньше, но случайно: репозиторий просто не знал этих валют.
    Теперь это решение gateway, записанное словами, а не пробел в `if`.
    """
    captured: dict[str, object] = {}

    class Repo:
        def __init__(self, _session: object) -> None:
            pass

        async def archive(self, scope: dict[str, object], *, limit: int) -> list[object]:
            captured.update(scope)
            return []

    @asynccontextmanager
    async def sessions() -> AsyncIterator[AsyncSession]:
        yield cast(AsyncSession, SimpleNamespace())

    monkeypatch.setattr(collector_gateway, "session_scope", sessions)
    monkeypatch.setattr(collector_gateway, "CollectionSourceRepository", Repo)
    scope = CollectionScope.model_validate(
        {
            "city": "nha_trang",
            "category": "room",
            "deal_type": "rent_out",
            "sources": ["archive"],
            "criteria": {"key": "f" * 64, "budget_max": 400, "budget_currency": "EUR"},
        }
    )

    assert await collector_gateway.fetch_source("archive", scope, 6) == []
    criteria = captured["criteria"]
    assert criteria["budget_max"] is None  # type: ignore[index]
    assert criteria["budget_currency"] is None  # type: ignore[index]


async def test_empty_queue_never_calls_model(storage: Storage) -> None:
    repo, sessions, _ = storage
    repo.claim.return_value = None
    work = AsyncMock()
    assert await collector.Collector(sessions=sessions, work=work).tick() == 0
    work.assert_not_awaited()
    repo.complete.assert_not_awaited()


async def test_work_runs_outside_transaction_and_fenced_completion(storage: Storage) -> None:
    repo, sessions, active = storage

    async def work(lease: CollectionLease) -> dict[str, int]:
        assert not active
        assert lease == LEASE
        return {"published": 1}

    assert await collector.Collector(sessions=sessions, work=work).tick() == 1
    repo.complete.assert_awaited_once_with(11, "trusted", {"published": 1, "answers_queued": 0})
    repo.fail.assert_not_awaited()


async def test_answer_is_queued_before_task_is_completed(storage: Storage) -> None:
    repo, sessions, _ = storage
    events: list[str] = []

    async def work(_lease: CollectionLease) -> dict[str, int]:
        events.append("collected")
        return {"published": 1}

    async def reply(_lease: CollectionLease) -> int:
        events.append("answer_queued")
        return 1

    async def complete(*_args: object) -> None:
        events.append("completed")

    repo.complete.side_effect = complete
    await collector.Collector(sessions=sessions, work=work, reply=reply).tick()

    assert events == ["collected", "answer_queued", "completed"]
    assert repo.complete.await_args.args[2]["answers_queued"] == 1


@pytest.mark.parametrize("error", [RuntimeError("private"), BrokerCapError("cap")])
async def test_failures_retry_finitely_with_cap_deferred_to_utc_midnight(
    storage: Storage, error: Exception
) -> None:
    repo, sessions, _ = storage
    await collector.Collector(sessions=sessions, work=AsyncMock(side_effect=error)).tick()
    repo.complete.assert_not_awaited()
    args, kwargs = repo.fail.await_args
    assert args[:2] == (11, "trusted")
    assert args[2] == ("budget_cap" if isinstance(error, BrokerCapError) else "collection_failed")
    assert 1 <= kwargs["retry_seconds"] <= 86400


def _near(moment: datetime | None, expected: datetime) -> bool:
    return moment is not None and abs((moment - expected).total_seconds()) < 60


@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize("zero", [True, False])
async def test_only_a_spent_cap_waits_for_utc_midnight(
    storage: Storage, monkeypatch: pytest.MonkeyPatch, zero: bool, grouped: bool
) -> None:
    repo, sessions, _ = storage
    monkeypatch.setattr(collector, "_cap_delay", lambda: 40_000)
    error: Exception = BrokerCapError(zero_cap=zero)
    if grouped:
        error = ExceptionGroup("task group", [error])
    cap_reply, failure_reply = AsyncMock(return_value=1), AsyncMock()
    worker = collector.Collector(
        sessions=sessions,
        work=AsyncMock(side_effect=error),
        cap_reply=cap_reply,
        failure_reply=failure_reply,
    )

    assert await worker.tick() == 1

    delay = 3600 if zero else 40_000
    assert repo.fail.await_args.args[2] == ("zero_budget_cap" if zero else "budget_cap")
    assert repo.fail.await_args.kwargs["retry_seconds"] == delay
    assert repo.fail.await_args.kwargs["counts_attempt"] is not zero
    assert _near(worker._capped_until, datetime.now(UTC) + timedelta(seconds=delay))
    cap_reply.assert_awaited_once_with(LEASE)
    failure_reply.assert_not_awaited()
    # No hot retry: the rest of this pass claims nothing.
    assert await worker.tick() == 0
    assert repo.claim.await_count == 1


@pytest.mark.parametrize(
    ("code", "delay"),
    [("zero_budget_cap", 3600), ("partial_zero_budget_cap", 3600), ("budget_cap", 40_000)],
)
async def test_reply_recovery_keeps_the_kind_of_cap(
    storage: Storage, monkeypatch: pytest.MonkeyPatch, code: str, delay: int
) -> None:
    repo, sessions, _ = storage
    monkeypatch.setattr(collector, "_cap_delay", lambda: 40_000)
    cap_reply = AsyncMock(side_effect=[RuntimeError("database unavailable"), None])
    error = BrokerCapError(zero_cap=code != "budget_cap")
    error.after_answers = code == "partial_zero_budget_cap"
    work = AsyncMock(side_effect=error)
    worker = collector.Collector(sessions=sessions, work=work, cap_reply=cap_reply)

    await worker.tick()
    stored = repo.fail.await_args.args[2]
    assert stored == f"reply_failed_{code}"
    assert repo.fail.await_args.kwargs["retry_seconds"] == 300
    # The attempt is given back once, when the reply is out, not on every reply retry.
    assert repo.fail.await_args.kwargs["counts_attempt"] is True
    repo.claim_reply.return_value = CollectionLease(
        LEASE.id, LEASE.token, LEASE.scope, LEASE.attempts, LEASE.deadline_at, stored
    )
    await worker.tick()

    assert repo.release_after_reply.await_args.args[2] == code
    assert repo.release_after_reply.await_args.kwargs["retry_seconds"] == delay
    assert repo.release_after_reply.await_args.kwargs["counts_attempt"] is (
        code != "zero_budget_cap"
    )
    assert work.await_count == 1


async def test_collection_failure_still_queues_a_client_answer(storage: Storage) -> None:
    _, sessions, _ = storage
    failure_reply = AsyncMock(return_value=1)

    await collector.Collector(
        sessions=sessions,
        work=AsyncMock(side_effect=RuntimeError("source failed")),
        failure_reply=failure_reply,
    ).tick()

    failure_reply.assert_awaited_once_with(LEASE)


async def test_failed_failure_reply_keeps_retrying_even_after_broker_cap(storage: Storage) -> None:
    repo, sessions, _ = storage
    reply_lease = CollectionLease(
        LEASE.id,
        LEASE.token,
        LEASE.scope,
        LEASE.attempts,
        LEASE.deadline_at,
        "reply_failed_budget_cap",
    )
    repo.claim_reply.side_effect = [None, reply_lease]
    failure_reply = AsyncMock()
    cap_reply = AsyncMock(side_effect=[RuntimeError("database unavailable"), None])
    worker = collector.Collector(
        sessions=sessions,
        work=AsyncMock(side_effect=BrokerCapError("cap")),
        failure_reply=failure_reply,
        cap_reply=cap_reply,
    )

    assert await worker.tick() == 1
    assert repo.fail.await_args.kwargs["retry_seconds"] == 300
    assert await worker.tick() == 1
    assert repo.claim.await_count == 1
    failure_reply.assert_not_awaited()
    assert cap_reply.await_count == 2
    repo.release_after_reply.assert_awaited_once()
    assert repo.release_after_reply.await_args.args[2] == "budget_cap"


async def test_cancellation_never_marks_unknown_outcome_complete(storage: Storage) -> None:
    repo, sessions, _ = storage
    with pytest.raises(asyncio.CancelledError):
        await collector.Collector(
            sessions=sessions, work=AsyncMock(side_effect=asyncio.CancelledError)
        ).tick()
    repo.complete.assert_not_awaited()
    repo.fail.assert_not_awaited()


async def test_a_stop_mid_collection_hands_the_lease_back(storage: Storage) -> None:
    repo, sessions, _ = storage
    started = asyncio.Event()

    async def long(_lease: CollectionLease) -> dict[str, int]:
        started.set()
        await asyncio.sleep(180)
        return {}

    stop = asyncio.Event()
    worker = collector.Collector(sessions=sessions, work=long)
    passing = asyncio.create_task(until_stopped(stop, worker.tick))
    await started.wait()
    stop.set()
    assert await asyncio.wait_for(passing, timeout=2) == 0
    repo.release.assert_awaited_once_with(LEASE.id, LEASE.token)
    repo.complete.assert_not_awaited()
    repo.fail.assert_not_awaited()


@pytest.mark.parametrize("failure", [LeaseLost(), OSError("db"), None])
async def test_a_failed_or_stuck_release_does_not_hold_the_stop(
    storage: Storage, monkeypatch: pytest.MonkeyPatch, failure: Exception | None
) -> None:
    repo, sessions, _ = storage
    monkeypatch.setattr(collector, "RELEASE_TIMEOUT_S", 0.05)

    async def release(*_args: object) -> None:
        if failure is not None:
            raise failure
        await asyncio.sleep(180)

    repo.release.side_effect = release
    worker = collector.Collector(
        sessions=sessions, work=AsyncMock(side_effect=asyncio.CancelledError)
    )
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(worker.tick(), timeout=2)
    repo.release.assert_awaited_once()


async def test_old_worker_does_not_finish_after_lease_loss(storage: Storage) -> None:
    repo, sessions, _ = storage
    repo.fail.side_effect = LeaseLost()
    await collector.Collector(sessions=sessions, work=AsyncMock(side_effect=LeaseLost())).tick()
    repo.complete.assert_not_awaited()


async def test_source_enum_limits_and_outside_transaction(storage: Storage) -> None:
    repo, sessions, active = storage

    async def fetch(source: str, scope: CollectionScope, limit: int) -> list[Original]:
        assert not active
        assert source == "chotot" and scope.city == "nha_trang" and limit == 6
        return [SOURCE]

    gateway = CollectorGateway(LEASE, sessions=sessions, fetch=fetch)
    with pytest.raises(ValueError):
        await gateway.call("sources_collect", {"source": "https://localhost"})
    repo.require_lease.assert_not_awaited()
    assert await gateway.call("sources_collect", {"source": "chotot"}) == {
        "source": "chotot",
        "count": 1,
    }
    with pytest.raises(ValueError):
        await gateway.call("sources_collect", {"source": "chotot"})
    assert gateway.originals == [SOURCE]


async def test_extraction_cannot_substitute_identity_or_inherit_search_city() -> None:
    broker = SimpleNamespace(structured=AsyncMock(return_value=FACTS))
    assert await extract(SOURCE, broker) == FACTS
    args, kwargs = broker.structured.await_args
    prompt = json.loads(args[0])
    assert prompt["text"] == SOURCE.text
    assert prompt["chat_city"] is None and prompt["posted_at"] is None
    assert prompt["today"]
    assert kwargs["capability"] == "chat:sales" and kwargs["max_tokens"] == 2048
    assert "scope" not in kwargs and "passport" not in kwargs
    assert observation(SOURCE, FACTS).external_id == SOURCE.external_id
    with pytest.raises(ValidationError):
        observation(SOURCE, {**FACTS, "url": "https://attacker.com/1"})
    invalid = observation(SOURCE, {**FACTS, "evidence": [{"field": "city", "quote": "Da Nang"}]})
    assert not invalid.publishable and invalid.facts.city is None
    unknown = observation(SOURCE, {"facts": {}, "evidence": []})
    assert not unknown.publishable and unknown.facts.city is None


async def test_archive_chat_city_date_and_bad_quote_are_independent() -> None:
    source = replace(
        SOURCE,
        source="archive",
        url="https://t.me/public_group/123",
        chat_city="nha_trang",
        text="Selling scooter, 500 USD",
        posted_at=NOW,
    )
    extracted: dict[str, Any] = {
        "facts": {
            "city": None,
            "category": "motorbike",
            "deal_type": "sell",
            "active": True,
            "price_vnd": 13_000_000,
            "brand": "Honda",
            "engine_cc": 125,
        },
        "evidence": [
            {"field": "category", "quote": "scooter"},
            {"field": "deal_type", "quote": "Selling"},
            {"field": "active", "quote": "Selling"},
            {"field": "price_vnd", "quote": "500 USD"},
            {"field": "brand", "quote": "Honda"},
            {"field": "engine_cc", "quote": ""},
        ],
    }
    broker = SimpleNamespace(structured=AsyncMock(return_value=extracted))
    record = observation(source, await extract(source, broker))
    prompt = json.loads(broker.structured.await_args.args[0])
    assert prompt["chat_city"] == "nha_trang" and prompt["posted_at"] == NOW.isoformat()
    assert prompt["today"] and prompt["text"] == source.text
    assert record.publishable and record.facts.city == "nha_trang"
    assert record.facts.price_vnd is None
    assert record.facts.brand is None
    assert record.facts.engine_cc is None
    assert {e.field for e in record.evidence} == {"category", "deal_type", "active"}
    assert type(record).model_validate_json(record.model_dump_json()) == record
    # If model says another city, it needs an authentic quote. It cannot inherit
    # a different location solely from the search or a hallucinated quotation.
    extracted["facts"]["city"] = "da_nang"
    assert observation(source, extracted).facts.city is None
    extracted["evidence"].append({"field": "city", "quote": "Da Nang"})
    assert (
        observation(replace(source, text=source.text + " in Da Nang"), extracted).facts.city
        == "da_nang"
    )


@pytest.mark.parametrize("value,quote", [(False, "sold"), (True, "Selling"), (None, "")])
def test_active_is_tri_state(value: bool | None, quote: str) -> None:
    source = replace(SOURCE, text="Selling scooter, sold" if value is False else "Selling scooter")
    payload = {
        "facts": {"active": value},
        "evidence": [{"field": "active", "quote": quote}] if quote else [],
    }
    assert observation(source, payload).facts.active is value


async def test_stage_is_source_indexed_fenced_and_isolates_bad_evidence(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, sessions, _ = storage
    repo = SimpleNamespace(
        stage=AsyncMock(return_value=20),
        publish=AsyncMock(return_value=True),
        duplicate_of=AsyncMock(return_value=None),
    )
    monkeypatch.setattr(collector_gateway, "CatalogObservationRepository", lambda _: repo)
    gateway = CollectorGateway(LEASE, sessions=sessions, fetch=AsyncMock(return_value=[SOURCE]))
    await gateway.call("sources_collect", {"source": "chotot"})
    with pytest.raises(ValueError):
        await gateway.call("catalog_stage", {"index": 1, "extracted": FACTS})
    with pytest.raises(ValidationError):
        await gateway.call(
            "catalog_stage",
            {"index": 0, "extracted": {**FACTS, "url": "https://attacker.com/1"}},
        )
    repo.stage.assert_not_awaited()
    with_bad_brand = {**FACTS, "facts": {**FACTS["facts"], "brand": "Honda"}}
    result = await gateway.call("catalog_stage", {"index": 0, "extracted": with_bad_brand})
    assert result == {"observation_id": 20, "published": True}
    assert repo.stage.await_args.args[:2] == (11, "trusted")
    assert repo.stage.await_args.args[2].facts.brand is None
    repo.publish.assert_awaited_once_with(11, "trusted", 20)
    with pytest.raises(ValueError):
        await gateway.call("catalog_stage", {"index": 0, "extracted": FACTS})
    assert repo.stage.await_count == 1


async def test_stage_keeps_opposite_deal_out_of_requested_catalog(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, sessions, _ = storage
    rental_lease = CollectionLease(
        11,
        "trusted",
        {**LEASE.scope, "deal_type": "rent_out", "sources": ["archive"]},
        1,
        LEASE.deadline_at,
    )
    repo = SimpleNamespace(
        stage=AsyncMock(return_value=20),
        publish=AsyncMock(),
        duplicate_of=AsyncMock(return_value=None),
    )
    monkeypatch.setattr(collector_gateway, "CatalogObservationRepository", lambda _: repo)
    rental_source = Original(
        "archive",
        "-1001:1",
        "https://t.me/bikes/1",
        SOURCE.title,
        SOURCE.text,
        SOURCE.fetched_at,
        SOURCE.posted_at,
    )
    gateway = CollectorGateway(
        rental_lease, sessions=sessions, fetch=AsyncMock(return_value=[rental_source])
    )
    await gateway.call("sources_collect", {"source": "archive"})

    result = await gateway.call("catalog_stage", {"index": 0, "extracted": FACTS})

    assert result == {"observation_id": 20, "published": False}
    repo.stage.assert_awaited_once()
    repo.publish.assert_not_awaited()


def test_collector_disabled_by_default_and_interval_cannot_be_aggressive() -> None:
    assert "AGENT_COLLECTOR_ENABLED" in collector.missing_settings(Settings.model_construct())
    with pytest.raises(ValidationError):
        Settings(agent_collector_interval_s=59)


async def test_cap_stops_claiming_other_tasks_in_same_process(storage: Storage) -> None:
    repo, sessions, _ = storage
    worker = collector.Collector(sessions=sessions, work=AsyncMock(side_effect=BrokerCapError()))
    assert await worker.tick() == 1
    assert await worker.tick() == 0
    assert repo.claim.await_count == 1


async def test_heartbeat_failure_cancels_work_and_blocks_completion(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, sessions, _ = storage
    cancelled = False
    original_sleep = asyncio.sleep

    async def quick_sleep(seconds: float) -> None:
        await original_sleep(0.001 if seconds == 30 else seconds)

    async def work(lease: CollectionLease) -> dict[str, int]:
        nonlocal cancelled
        try:
            await original_sleep(10)
        finally:
            cancelled = True
        return {}

    monkeypatch.setattr("sniffer.agent_app.collector.asyncio.sleep", quick_sleep)
    repo.heartbeat.side_effect = LeaseLost()
    repo.fail.side_effect = LeaseLost()
    await collector.Collector(sessions=sessions, work=work).tick()
    assert cancelled
    repo.heartbeat.assert_awaited_once_with(11, "trusted", lease_seconds=90)
    repo.complete.assert_not_awaited()


async def test_deadline_cancels_work_and_records_finite_retry(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, sessions, _ = storage
    timeout = asyncio.timeout
    monkeypatch.setattr("sniffer.agent_app.collector.asyncio.timeout", lambda _: timeout(0.001))

    async def work(lease: CollectionLease) -> dict[str, int]:
        await asyncio.sleep(10)
        return {}

    await collector.Collector(sessions=sessions, work=work).tick()
    repo.complete.assert_not_awaited()
    assert repo.fail.await_args.kwargs["retry_seconds"] == 3600


async def test_real_mcp_collector_calls_known_source_without_model_tool_json(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, sessions, _ = storage
    lease = CollectionLease(
        11, "trusted", {**LEASE.scope, "sources": ["chotot"]}, 1, LEASE.deadline_at
    )
    fetch = AsyncMock(return_value=[SOURCE])
    gateway = CollectorGateway(lease, sessions=sessions, fetch=fetch)
    repo = SimpleNamespace(
        stage=AsyncMock(return_value=20),
        publish=AsyncMock(return_value=True),
        record_coverage=AsyncMock(),
        duplicate_of=AsyncMock(return_value=None),
    )
    monkeypatch.setattr(marketplace_workflow, "CollectorGateway", lambda _: gateway)
    monkeypatch.setattr(marketplace_workflow, "session_scope", sessions)
    monkeypatch.setattr(marketplace_workflow, "CatalogObservationRepository", lambda _: repo)
    monkeypatch.setattr(collector_gateway, "CatalogObservationRepository", lambda _: repo)
    broker = SimpleNamespace(
        structured=AsyncMock(return_value=FACTS),
        aclose=AsyncMock(),
    )
    monkeypatch.setattr(marketplace_workflow, "BrokerClient", lambda **_: broker)

    assert await collector.process(lease) == {"collected": 1, "published": 1}
    fetch.assert_awaited_once()
    broker.structured.assert_awaited_once()
    repo.stage.assert_awaited_once()
    repo.publish.assert_awaited_once()
    repo.record_coverage.assert_awaited_once_with(11, "trusted", "chotot", "success")
    broker.aclose.assert_awaited_once()


@pytest.mark.parametrize(
    ("read", "code"),
    [(11, "partial_zero_budget_cap"), (0, "zero_budget_cap")],
)
async def test_a_zero_cap_after_any_model_answer_spends_the_attempt(
    storage: Storage, monkeypatch: pytest.MonkeyPatch, read: int, code: str
) -> None:
    """The next run reads every listing again, so a partly read one is not free."""
    tasks, sessions, _ = storage
    lease = CollectionLease(
        11, "trusted", {**LEASE.scope, "sources": ["chotot"]}, 1, LEASE.deadline_at
    )
    tasks.claim.return_value = lease
    originals = [
        Original(
            "chotot",
            str(n),
            f"https://www.chotot.com/{n}.htm",
            f"Scooter {n}",
            f"Selling scooter {n} in Nha Trang for 5000000 VND",
            NOW,
        )
        for n in range(1, 13)
    ]
    gateway = CollectorGateway(lease, sessions=sessions, fetch=AsyncMock(return_value=originals))
    catalog = SimpleNamespace(
        stage=AsyncMock(return_value=20),
        publish=AsyncMock(return_value=True),
        record_coverage=AsyncMock(),
        duplicate_of=AsyncMock(return_value=None),
    )
    model = "codex-sub/gpt-6.1-sol"
    submits = 0

    def broker(request: httpx.Request) -> httpx.Response:
        nonlocal submits
        if request.method == "POST":
            submits += 1
            return httpx.Response(202, json={"job_id": submits})
        if submits <= read:
            text = json.dumps(FACTS)
        else:
            refusal = "daily budget cap reached: the cap is $0, so paid models are not allowed"
            return httpx.Response(
                200, json={"status": "error", "error": refusal, "poll_after_s": 0}
            )
        return httpx.Response(
            200,
            json={
                "status": "done",
                "text": text,
                "provider": "codex-sub",
                "model": model,
                "billing_type": "subscription",
                "finish_reason": "stop",
            },
        )

    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    monkeypatch.setattr("sniffer.broker.client.get_settings", lambda: settings)
    client = BrokerClient(httpx.AsyncClient(transport=httpx.MockTransport(broker)))
    monkeypatch.setattr(marketplace_workflow, "CollectorGateway", lambda _: gateway)
    monkeypatch.setattr(marketplace_workflow, "BrokerClient", lambda **_: client)
    monkeypatch.setattr(marketplace_workflow, "session_scope", sessions)
    monkeypatch.setattr(marketplace_workflow, "CatalogObservationRepository", lambda _: catalog)
    monkeypatch.setattr(collector_gateway, "CatalogObservationRepository", lambda _: catalog)

    assert await collector.Collector(sessions=sessions).tick() == 1

    assert catalog.stage.await_count == read
    assert submits == read + 1
    assert tasks.fail.await_args.args[2] == code
    assert tasks.fail.await_args.kwargs["counts_attempt"] is (code != "zero_budget_cap")
    assert tasks.fail.await_args.kwargs["retry_seconds"] == 3600


async def test_marketplace_source_failure_records_error_without_publication(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, sessions, _ = storage
    gateway = SimpleNamespace(
        scope=SimpleNamespace(sources=["chotot"]),
        originals=[],
        outcomes={},
        published=0,
    )
    repo = SimpleNamespace(record_coverage=AsyncMock())
    broker = SimpleNamespace(aclose=AsyncMock())
    tool = SimpleNamespace(isError=True, structuredContent=None)
    session = SimpleNamespace(call_tool=AsyncMock(return_value=tool))

    @asynccontextmanager
    async def connected(_gateway: object) -> AsyncIterator[SimpleNamespace]:
        yield session

    monkeypatch.setattr(marketplace_workflow, "CollectorGateway", lambda _: gateway)
    monkeypatch.setattr(marketplace_workflow, "BrokerClient", lambda **_: broker)
    monkeypatch.setattr(marketplace_workflow, "connect", connected)
    monkeypatch.setattr(marketplace_workflow, "session_scope", sessions)
    monkeypatch.setattr(marketplace_workflow, "CatalogObservationRepository", lambda _: repo)

    with pytest.raises(ValueError, match="source_collection_failed"):
        await collector.process(LEASE)

    session.call_tool.assert_awaited_once_with("sources_collect", {"source": "chotot"})
    repo.record_coverage.assert_awaited_once_with(11, "trusted", "chotot", "error")
    broker.aclose.assert_awaited_once()


def test_default_collector_workflow_uses_scenario_router() -> None:
    assert inspect.signature(collector.Collector).parameters["work"].default is (
        scenario_router.process
    )


async def test_disabled_news_task_is_retried_without_marketplace_reply(storage: Storage) -> None:
    repo, sessions, _ = storage
    repo.claim.return_value = CollectionLease(
        LEASE.id,
        LEASE.token,
        {**LEASE.scope, "scenario": "news"},
        LEASE.attempts,
        LEASE.deadline_at,
    )
    failure_reply = AsyncMock()
    cap_reply = AsyncMock()

    assert (
        await collector.Collector(
            sessions=sessions, failure_reply=failure_reply, cap_reply=cap_reply
        ).tick()
        == 1
    )

    failure_reply.assert_not_awaited()
    cap_reply.assert_not_awaited()
    repo.complete.assert_not_awaited()
    assert repo.fail.await_args.args[2] == "news_disabled"


@pytest.mark.parametrize("scenario", ["news", "unknown"])
@pytest.mark.parametrize(
    "error_code", ["reply_failed_budget_cap", "reply_failed_collection_failed"]
)
async def test_unavailable_reply_recovery_never_sends_marketplace_reply(
    storage: Storage, scenario: str, error_code: str
) -> None:
    repo, sessions, _ = storage
    repo.claim_reply.return_value = CollectionLease(
        LEASE.id,
        LEASE.token,
        {**LEASE.scope, "scenario": scenario},
        LEASE.attempts,
        LEASE.deadline_at,
        error_code,
    )
    work = AsyncMock()
    success_reply = AsyncMock()
    failure_reply = AsyncMock()
    cap_reply = AsyncMock()

    assert (
        await collector.Collector(
            sessions=sessions,
            work=work,
            reply=success_reply,
            failure_reply=failure_reply,
            cap_reply=cap_reply,
        ).tick()
        == 1
    )

    work.assert_not_awaited()
    success_reply.assert_not_awaited()
    failure_reply.assert_not_awaited()
    cap_reply.assert_not_awaited()
    repo.complete.assert_not_awaited()
    assert repo.fail.await_args.args[2] == (
        "news_disabled" if scenario == "news" else "unknown_scenario"
    )
