"""Hourly bounded collection worker; leases and publication use short transactions."""

from __future__ import annotations

import argparse
import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from functools import partial

import structlog

from sniffer.agent_app.collector_gateway import Sessions
from sniffer.agent_app.followup import queue_answers, queue_cap_answers, queue_failure_answers
from sniffer.agent_app.scenario_router import process as process
from sniffer.agent_app.scenario_router import require_available
from sniffer.bot.quota import QuotaService
from sniffer.bot.quota_ledger import new_quota
from sniffer.broker.client import BrokerCapError
from sniffer.config import Settings, get_settings
from sniffer.db.engine import session_scope
from sniffer.db.repositories.collection_tasks import (
    CollectionLease,
    CollectionTaskRepository,
    LeaseLost,
)
from sniffer.domain.scenarios import ScenarioUnavailable
from sniffer.runtime.service import Service, run_service, sleep_or_stop, until_stopped

log = structlog.get_logger(__name__)
Process = Callable[[CollectionLease], Awaitable[dict[str, int]]]
Reply = Callable[[CollectionLease], Awaitable[int]]
# Имена оканчиваются одинаково: по окончанию выбирается ответ без вызова брокера.
CAP_CODE, ZERO_CAP_CODE = "budget_cap", "zero_budget_cap"
# Нулевой лимит посреди сбора: модель уже отвечала, такой запуск тратит попытку.
PARTIAL_ZERO_CAP_CODE = "partial_zero_budget_cap"
# Освобождение аренды при остановке: с отменой задания брокера (до 5 с) влезает в 10 с Docker.
RELEASE_TIMEOUT_S = 2.0


class Collector:
    def __init__(
        self,
        *,
        sessions: Sessions = session_scope,
        work: Process = process,
        reply: Reply | None = None,
        failure_reply: Reply | None = None,
        cap_reply: Reply | None = None,
        quota: QuotaService | None = None,
    ) -> None:
        self._sessions, self._work = sessions, work
        # With a quota every recipient is shown only what their allowance lets them see; the
        # cap reply carries no cards, so there is nothing to meter there.
        self._reply = reply or (partial(queue_answers, quota=quota) if quota else queue_answers)
        self._failure_reply = failure_reply or (
            partial(queue_failure_answers, quota=quota) if quota else queue_failure_answers
        )
        self._cap_reply = cap_reply or queue_cap_answers
        self._capped_until: datetime | None = None

    async def tick(self) -> int:
        held: list[CollectionLease] = []
        try:
            return await self._tick(held)
        except asyncio.CancelledError:
            for lease in held:
                await self._release(lease)
            raise

    async def _tick(self, held: list[CollectionLease]) -> int:
        """`held` tells the caller which lease a cancelled pass leaves behind."""
        capped = self._capped_until is not None and datetime.now(UTC) < self._capped_until
        async with self._sessions() as session:
            repo = CollectionTaskRepository(session)
            lease = await repo.claim_reply(lease_seconds=90, max_run_seconds=180)
            reply_only = lease is not None
            if lease is None and not capped:
                lease = await repo.claim(lease_seconds=90, max_run_seconds=180)
            if lease is not None:
                held.append(lease)
            await session.commit()
        if lease is None:
            return 0
        try:
            require_available(lease.scope)
        except ScenarioUnavailable as exc:
            await self._fail(lease, str(exc), delay=86400)
            return 1
        if reply_only:
            await self.retry_failure_reply(lease)
            return 1
        try:
            async with asyncio.timeout(180):
                result = await self._with_heartbeat(lease)
            async with self._sessions() as session:
                await CollectionTaskRepository(session).complete(lease.id, lease.token, result)
                await session.commit()
        except Exception as exc:
            unavailable = _scenario_unavailable(exc)
            if unavailable is not None:
                # A disabled workflow must never invoke marketplace failure replies.
                error_code, delay = str(unavailable), 86400
            else:
                cap_code = _cap_code(exc)
                failure = cap_code or "collection_failed"
                try:
                    async with asyncio.timeout(70):
                        reply = self._cap_reply if cap_code else self._failure_reply
                        await reply(lease)
                except Exception as reply_exc:
                    log.exception(
                        "collector.failure_reply_failed",
                        task_id=lease.id,
                        kind=type(reply_exc).__name__,
                    )
                    error_code, delay = f"reply_failed_{failure}", 300
                else:
                    error_code, delay = failure, _retry_delay(failure)
                if cap_code:
                    self._capped_until = datetime.now(UTC) + timedelta(
                        seconds=_retry_delay(cap_code)
                    )
            await self._fail(lease, error_code, delay=delay)
        return 1

    async def _release(self, lease: CollectionLease) -> None:
        """Without this the first pass after a restart still sees the 90 s lease and the task
        waits for the next hourly one. An unreleased lease expires as before."""
        try:
            async with asyncio.timeout(RELEASE_TIMEOUT_S), self._sessions() as session:
                await CollectionTaskRepository(session).release(lease.id, lease.token)
                await session.commit()
        except LeaseLost:
            log.info("collector.lease_lost", task_id=lease.id)
        except Exception as exc:
            log.warning("collector.release_failed", task_id=lease.id, kind=type(exc).__name__)
        else:
            log.info("collector.lease_released", task_id=lease.id)

    async def _fail(self, lease: CollectionLease, error_code: str, *, delay: int) -> None:
        async with self._sessions() as session:
            try:
                await CollectionTaskRepository(session).fail(
                    lease.id,
                    lease.token,
                    error_code,
                    retry_seconds=delay,
                    counts_attempt=error_code != ZERO_CAP_CODE,
                )
                await session.commit()
            except LeaseLost:
                log.info("collector.lease_lost", task_id=lease.id)

    async def retry_failure_reply(self, lease: CollectionLease) -> None:
        error_code = lease.error_code or "reply_failed_collection_failed"
        capped = error_code.endswith(CAP_CODE)
        original_error = error_code.removeprefix("reply_failed_") if capped else "collection_failed"
        try:
            async with asyncio.timeout(70):
                reply = self._cap_reply if capped else self._failure_reply
                await reply(lease)
        except Exception as exc:
            log.exception(
                "collector.failure_reply_failed", task_id=lease.id, kind=type(exc).__name__
            )
            async with self._sessions() as session:
                try:
                    await CollectionTaskRepository(session).fail(
                        lease.id, lease.token, error_code, retry_seconds=300
                    )
                    await session.commit()
                except LeaseLost:
                    log.info("collector.lease_lost", task_id=lease.id)
            return
        async with self._sessions() as session:
            try:
                await CollectionTaskRepository(session).release_after_reply(
                    lease.id,
                    lease.token,
                    original_error,
                    retry_seconds=_retry_delay(original_error),
                    counts_attempt=original_error != ZERO_CAP_CODE,
                )
                await session.commit()
            except LeaseLost:
                log.info("collector.lease_lost", task_id=lease.id)

    async def _with_heartbeat(self, lease: CollectionLease) -> dict[str, int]:
        async def execute() -> dict[str, int]:
            result = await self._work(lease)
            result["answers_queued"] = await self._reply(lease)
            return result

        async def heartbeat() -> None:
            while True:
                await asyncio.sleep(30)
                async with self._sessions() as session:
                    await CollectionTaskRepository(session).heartbeat(
                        lease.id, lease.token, lease_seconds=90
                    )
                    await session.commit()

        async with asyncio.TaskGroup() as group:
            pulse = group.create_task(heartbeat())
            work = group.create_task(execute())
            try:
                result = await work
            finally:
                pulse.cancel()
        return result


def _cap_code(exc: BaseException) -> str | None:
    if isinstance(exc, BrokerCapError):
        if not exc.zero_cap:
            return CAP_CODE
        return PARTIAL_ZERO_CAP_CODE if exc.after_answers else ZERO_CAP_CODE
    if isinstance(exc, BaseExceptionGroup):
        return next((code for child in exc.exceptions if (code := _cap_code(child))), None)
    return None


def _retry_delay(error_code: str) -> int:
    """До 00:00 UTC ждёт только исчерпанный лимит: нулевой полночь не пополняет."""
    return _cap_delay() if error_code == CAP_CODE else 3600


def _scenario_unavailable(exc: BaseException) -> ScenarioUnavailable | None:
    if isinstance(exc, ScenarioUnavailable):
        return exc
    if isinstance(exc, BaseExceptionGroup):
        return next(
            (
                found
                for child in exc.exceptions
                if (found := _scenario_unavailable(child)) is not None
            ),
            None,
        )
    return None


def _cap_delay() -> int:
    now = datetime.now(UTC)
    midnight = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), tzinfo=UTC)
    return max(1, min(86400, int((midnight - now).total_seconds()) + 1))


def missing_settings(settings: Settings) -> list[str]:
    return (["AGENT_COLLECTOR_ENABLED"] if not settings.agent_collector_enabled else []) + (
        ["BROKER_PROJECT_KEY"] if not settings.broker_project_key else []
    )


async def run(stop: asyncio.Event) -> None:
    collector = Collector(quota=new_quota())
    while not stop.is_set():
        started = time.monotonic()
        # Each hourly pass has a hard finite task budget; no hot-loop on retries.
        for _ in range(10):
            if stop.is_set() or not await until_stopped(stop, collector.tick):
                break
        remaining = get_settings().agent_collector_interval_s - (time.monotonic() - started)
        await sleep_or_stop(stop, max(0, remaining))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if args.once:
        if missing_settings(get_settings()):
            raise SystemExit("collector_disabled_or_unconfigured")
        asyncio.run(Collector(quota=new_quota()).tick())
    else:
        run_service(Service("agent-collector", missing_settings, run))


if __name__ == "__main__":
    main()
