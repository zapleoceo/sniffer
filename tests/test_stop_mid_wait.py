"""Остановка посреди ожидания модели: задание брокера снято, процесс вышел, очередь цела."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import textwrap
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from structlog.testing import capture_logs

from sniffer.agent_app import collector as agent_collector
from sniffer.broker.client import BrokerClient
from sniffer.config import Settings
from sniffer.domain.records import Listing
from sniffer.runtime.service import until_stopped
from sniffer.worker import __main__ as worker_main
from sniffer.worker.screening import Screening

PRIMARY = "codex-sub/gpt-6.1-sol"
# Docker даёт десять секунд; без сети и диска остановка обязана быть почти мгновенной.
STOP_LIMIT_S = 2.0


class HangingBroker:
    """Принимает задание и не отвечает. `hangs_on` — где именно застаёт остановка."""

    def __init__(self, hangs_on: str) -> None:
        self.hangs_on = hangs_on
        self.waiting = asyncio.Event()
        self.models: list[str | None] = []
        self.cancelled: list[int] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/cancel"):
            if self.hangs_on == "timeout_cancel":
                self.waiting.set()
                await asyncio.sleep(0.05)
            self.cancelled.append(int(path.split("/")[-2]))
            return httpx.Response(200, json={"state": "cancel_requested"})
        if request.method == "POST":
            self.models.append(json.loads(request.content).get("model"))
            job = len(self.models)
            if self.hangs_on == "submit":
                self.waiting.set()
                await asyncio.sleep(0.05)
            return httpx.Response(202, json={"job_id": job})
        job = int(path.rsplit("/", 1)[1])
        if job in self.cancelled:
            return httpx.Response(200, json={"status": "cancelled"})
        if self.hangs_on == "fallback" and self.models[job - 1] == PRIMARY:
            return httpx.Response(200, json={"status": "error", "error": "limit reached"})
        if self.hangs_on != "timeout_cancel":
            self.waiting.set()
        return httpx.Response(200, json={"status": "pending", "poll_after_s": 2})


def _screening(
    fake: HangingBroker, monkeypatch: pytest.MonkeyPatch
) -> tuple[Screening, list[int], Callable[[int], Awaitable[list[Listing]]]]:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        broker_primary_model=PRIMARY,
        broker_primary_timeout_s=1 if fake.hangs_on == "timeout_cancel" else 30,
    )
    monkeypatch.setattr("sniffer.broker.client.get_settings", lambda: settings)
    card = Listing(
        id=1,
        raw_message_id=None,
        deal_type="sell",
        category="motorbike",
        city="nha_trang",
        title="Продам Honda Lead",
        summary="Продам Honda Lead",
        tg_link="https://t.me/c/1/1",
        posted_at=datetime(2026, 12, 24, tzinfo=UTC),
    )
    applied: list[int] = []

    async def unscreened(limit: int) -> list[Listing]:
        return [] if applied else [card]

    async def apply(listing_id: int, fields: dict[str, Any]) -> None:
        applied.append(listing_id)

    client = BrokerClient(httpx.AsyncClient(transport=httpx.MockTransport(fake)))
    screening = Screening(broker=client, unscreened=unscreened, apply=apply, clock=lambda: 0.0)
    return screening, applied, unscreened


async def _nothing() -> int:
    return 0


@pytest.mark.parametrize("hangs_on", ["primary", "fallback", "submit", "timeout_cancel"])
async def test_the_worker_stops_mid_wait_and_leaves_no_job_behind(
    monkeypatch: pytest.MonkeyPatch, hangs_on: str
) -> None:
    fake = HangingBroker(hangs_on)
    screening, applied, unscreened = _screening(fake, monkeypatch)
    idle = SimpleNamespace(tick=_nothing)
    for name in (
        "Retention",
        "ArchivePipeline",
        "ChototSync",
        "Expiry",
        "Recategorize",
        "ReservationSweep",
    ):
        monkeypatch.setattr(worker_main, name, lambda: idle)
    monkeypatch.setattr(worker_main, "build_monitor", lambda: idle)
    monkeypatch.setattr(
        worker_main, "Screening", lambda *source, **_kwargs: idle if source else screening
    )

    stop = asyncio.Event()
    running = asyncio.create_task(worker_main.run(stop))
    await asyncio.wait_for(fake.waiting.wait(), timeout=5)
    asked = time.monotonic()
    stop.set()
    await asyncio.wait_for(running, timeout=STOP_LIMIT_S)

    assert time.monotonic() - asked < STOP_LIMIT_S
    last = len(fake.models)
    assert fake.cancelled == [last], "снято ровно то задание, которое ждали"
    assert last == (2 if hangs_on == "fallback" else 1), "после остановки ничего не запущено"
    assert applied == [] and len(await unscreened(1)) == 1, "карточка осталась в очереди"


async def test_a_monitor_pause_after_a_failure_does_not_hold_the_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failed = asyncio.Event()

    async def broken() -> int:
        failed.set()
        raise RuntimeError("база недоступна")

    stop = asyncio.Event()
    passing = asyncio.create_task(
        until_stopped(stop, lambda: worker_main.guarded(broken, name="monitor"))
    )
    await failed.wait()
    stop.set()
    assert await asyncio.wait_for(passing, timeout=STOP_LIMIT_S) == 0


async def test_the_agent_collector_does_not_finish_a_long_task_before_stopping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, dropped = asyncio.Event(), asyncio.Event()

    class Busy:
        def __init__(self, **_kwargs: object) -> None: ...

        async def tick(self) -> int:
            started.set()
            try:
                await asyncio.sleep(180)
            finally:
                dropped.set()
            return 1

    monkeypatch.setattr(agent_collector, "Collector", Busy)
    monkeypatch.setattr(agent_collector, "new_quota", lambda: None)
    stop = asyncio.Event()
    running = asyncio.create_task(agent_collector.run(stop))
    await started.wait()
    stop.set()
    await asyncio.wait_for(running, timeout=STOP_LIMIT_S)
    assert dropped.is_set()


async def test_a_finished_or_failed_pass_is_not_changed_by_the_wrapper() -> None:
    async def done() -> int:
        return 7

    async def broken() -> int:
        raise ValueError("своя ошибка")

    stop = asyncio.Event()
    assert await until_stopped(stop, done) == 7
    with pytest.raises(ValueError, match="своя ошибка"):
        await until_stopped(stop, broken)


async def test_an_unconfirmed_withdrawal_is_logged_and_does_not_hold_the_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = HangingBroker("primary")
    screening, _applied, _unscreened = _screening(fake, monkeypatch)

    async def refuses(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/cancel"):
            return httpx.Response(500)
        return await fake(request)

    assert isinstance(screening._broker, BrokerClient)
    screening._broker._client = httpx.AsyncClient(transport=httpx.MockTransport(refuses))
    stop = asyncio.Event()
    with capture_logs() as logs:
        passing = asyncio.create_task(until_stopped(stop, screening.tick))
        await asyncio.wait_for(fake.waiting.wait(), timeout=5)
        stop.set()
        assert await asyncio.wait_for(passing, timeout=STOP_LIMIT_S) == 0
    [entry] = [item for item in logs if item["event"] == "broker.withdraw_unconfirmed"]
    assert entry["job_id"] == 1


def test_a_stopped_service_leaves_without_dismantling_the_interpreter() -> None:
    """Разбор кучи, ушедшей в своп, и держал простаивающий нотифаер до SIGKILL."""
    program = textwrap.dedent(
        """
        import atexit
        from sniffer.runtime.service import Service, run_service

        async def run(stop):
            print("worked")

        atexit.register(print, "dismantled")
        run_service(Service("probe", lambda settings: [], run))
        """
    )
    done = subprocess.run(  # noqa: S603 — своя программа, без внешнего ввода
        [sys.executable, "-c", program], capture_output=True, text=True, timeout=60, check=False
    )
    assert done.returncode == 0, done.stderr
    assert "worked" in done.stdout and "service.stopped" in done.stdout
    assert "dismantled" not in done.stdout
