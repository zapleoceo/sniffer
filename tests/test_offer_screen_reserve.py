"""Проверка карточек, когда подписка молчит: запасная бесплатная модель на HTTP-подделке."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from sniffer.broker.client import BrokerClient
from sniffer.config import Settings
from sniffer.domain.records import Listing
from sniffer.verifier.offer_screen import SCREEN_BATCH
from sniffer.worker.screening import Screening

PRIMARY = "codex-sub/gpt-6.1-sol"
RESERVE = "gemini/gemini-3.5-flash-lite"
CAP = "daily budget cap reached — retry after 00:00 UTC"
# Самый длинный вердикт запасной модели на одну карточку, замер по журналу 24.12.2026.
LONGEST_VERDICT_TOKENS = 268


def _verdicts(count: int) -> str:
    row = {
        "kind": "offer",
        "category": "motorbike",
        "deal": "sell",
        "power": "fuel",
        "brand": "honda",
        "engine_cc": "125",
        "rooms": "",
        "district_evidence": "",
        "bedrooms_evidence": "",
        "why": "продают скутер",
    }
    return json.dumps({"verdicts": [{"n": n, **row} for n in range(1, count + 1)]})


class Broker:
    """Подписка исчерпана; запасная модель отвечает, отказывает или пишет негодное."""

    def __init__(self, reserve: str) -> None:
        self.reserve = reserve
        self.jobs: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            self.jobs.append(json.loads(request.content))
            return httpx.Response(202, json={"job_id": len(self.jobs)})
        job = self.jobs[int(request.url.path.rsplit("/", 1)[1]) - 1]
        if job.get("model") == PRIMARY:
            return self._error("subscription limit reached")
        if self.reserve == "refused":
            return self._error(CAP)
        text = _verdicts(SCREEN_BATCH)
        if self.reserve == "cut":
            text = text[: len(text) // 2]
        elif self.reserve == "wrong_shape":
            text = json.dumps({"verdicts": [{"n": 1, "kind": "junk"}]})
        elif job["max_tokens"] < LONGEST_VERDICT_TOKENS * SCREEN_BATCH:
            # Так ведёт себя брокер: оборванный JSON — отказ, дальше платный ключ и лимит 0.
            return self._error(CAP)
        return httpx.Response(
            200,
            json={
                "status": "done",
                "text": text,
                "provider": "gemini",
                "model": RESERVE,
                "finish_reason": "stop",
            },
        )

    @staticmethod
    def _error(text: str) -> httpx.Response:
        return httpx.Response(200, json={"status": "error", "error": text})


@pytest.fixture(autouse=True)
def instant_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    async def sleep(delay: float) -> None:
        pass

    monkeypatch.setattr("sniffer.broker.client.asyncio.sleep", sleep)


def _screening(
    fake: Broker, monkeypatch: pytest.MonkeyPatch
) -> tuple[Screening, dict[int, dict[str, Any]]]:
    settings = Settings(_env_file=None, broker_primary_model=PRIMARY)  # type: ignore[call-arg]
    monkeypatch.setattr("sniffer.broker.client.get_settings", lambda: settings)
    monkeypatch.setattr("sniffer.worker.screening.get_settings", lambda: settings)
    cards = [
        Listing(
            id=n,
            raw_message_id=None,
            deal_type="sell",
            category="motorbike",
            city="nha_trang",
            title=f"Продам Honda Lead {n}",
            summary=f"Продам Honda Lead {n}",
            tg_link=f"https://t.me/c/1/{n}",
            posted_at=datetime(2026, 12, 24, tzinfo=UTC),
        )
        for n in range(1, SCREEN_BATCH + 1)
    ]
    applied: dict[int, dict[str, Any]] = {}

    async def unscreened(limit: int) -> list[Listing]:
        return [card for card in cards if card.id not in applied][:limit]

    async def apply(listing_id: int, fields: dict[str, Any]) -> None:
        applied[listing_id] = fields

    client = BrokerClient(httpx.AsyncClient(transport=httpx.MockTransport(fake)))
    screening = Screening(broker=client, unscreened=unscreened, apply=apply, clock=lambda: 0.0)
    return screening, applied


async def test_the_free_reserve_reads_a_full_batch_when_the_subscription_is_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Broker("answers")
    screening, applied = _screening(fake, monkeypatch)

    assert await screening.tick() == SCREEN_BATCH

    assert [job["model"] for job in fake.jobs] == [PRIMARY, RESERVE]
    assert len(applied) == SCREEN_BATCH
    assert all(fields["keep"] for fields in applied.values())


async def test_when_everyone_refuses_the_cards_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = Broker("refused")
    screening, applied = _screening(fake, monkeypatch)

    assert await screening.tick() == 0
    assert await screening.tick() == 0, "пауза — модель не зовём"

    assert applied == {}
    assert [job["model"] for job in fake.jobs] == [PRIMARY, RESERVE]


@pytest.mark.parametrize("reserve", ["cut", "wrong_shape"])
async def test_a_bad_reserve_answer_never_becomes_a_verdict(
    monkeypatch: pytest.MonkeyPatch, reserve: str
) -> None:
    fake = Broker(reserve)
    screening, applied = _screening(fake, monkeypatch)

    assert await screening.tick() == 0

    assert applied == {}
    # Прежний единственный повтор по цепочке брокера; подписку заново не зовут.
    assert [job.get("model") for job in fake.jobs] == [PRIMARY, RESERVE, None]
