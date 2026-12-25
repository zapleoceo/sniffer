"""One broker job on the agent's model chain: submit, withdraw, confirmed cancel.

Which models serve it, in what order and for how long is the owner's choice, kept in the
broker's queue. Sniffer names the queue and never a model.
"""

from __future__ import annotations

import asyncio
from typing import Any, Literal
from uuid import uuid4

import httpx
import structlog

from sniffer.broker.agent import agent_headers

log = structlog.get_logger(__name__)

QUEUE = "agent.sniffer"
SUBMIT_TRIES = 3
SUBMIT_PAUSE_S = 1.0
# Сколько ждать задание, когда у вызывающего нет своего срока: один проход цепочки с полным
# временем каждого шага. Срок наш, а не из ответа: на повтор с тем же ключом Брокер отдаёт
# состояние задания, без `wait_s`.
CHAIN_WAIT_S = 300.0

# Брокер начинает этим текстом отказ, когда платный путь проекту закрыт.
CAP_ERROR = "daily budget cap reached"
# Так он уточняет, что лимит проекта равен нулю: ничего не потрачено и в 00:00 UTC
# ничего не изменится, просто бесплатные модели сейчас не ответили.
# Запятая отличает ноль от дробного лимита («$0.50»).
ZERO_CAP = "the cap is $0,"
# Так кончается задание, на которое не ответила ни одна модель цепочки: подписки
# исчерпаны, а у бесплатной нет свободного ключа. Для нас это то же, что нулевой лимит.
UNANSWERED = (
    "no provider available for ",
    f"route queue {QUEUE}: deadline elapsed",
    f"route queue {QUEUE}: no step answered",
)

CapReason = Literal["cap", "zero_cap"]


def cap_reason(text: str) -> CapReason | None:
    """Единственное место, где отказ по лимиту узнаётся по тексту брокера."""
    if text.startswith(UNANSWERED):
        return "zero_cap"
    if CAP_ERROR not in text:
        return None
    return "zero_cap" if ZERO_CAP in text else "cap"


class SubmitError(RuntimeError):
    """The broker did not accept the job."""


class JobStopped(RuntimeError):
    def __init__(self, reason: Literal["cap", "zero_cap", "access", "uncertain"]) -> None:
        self.reason = reason
        super().__init__(f"broker job stopped: {reason}")


def _guard(response: httpx.Response) -> None:
    if response.status_code >= 400 and (capped := cap_reason(response.text)):
        raise JobStopped(capped)
    if response.status_code in {401, 403}:
        raise JobStopped("access")


async def submit(
    client: httpx.AsyncClient, base_url: str, key: str, payload: dict[str, Any]
) -> int:
    """The only place that creates a model job. Returns its id.

    A lost reply is asked for again under the same Idempotency-Key: the broker then
    returns the job it already has instead of starting a second one.
    """
    headers = {
        "X-Project-Key": key,
        **agent_headers(payload["labels"]),
        "Idempotency-Key": str(uuid4()),
    }
    failure = ""
    for attempt in range(SUBMIT_TRIES):
        if attempt:
            await asyncio.sleep(SUBMIT_PAUSE_S)
        try:
            response = await client.post(
                f"{base_url}/v1/jobs", params={"queue": QUEUE}, headers=headers, json=payload
            )
        except httpx.TransportError as exc:
            failure = f"submit lost: {type(exc).__name__}"
            continue
        if response.status_code >= 400:
            failure = f"submit {response.status_code}: {response.text[:300]}"
            if response.status_code >= 500:
                continue
            raise SubmitError(failure)
        try:
            job_id = response.json()["job_id"]
        except (ValueError, TypeError, KeyError):
            raise SubmitError("submit reply is malformed") from None
        if type(job_id) is not int or job_id <= 0:
            raise SubmitError("submit reply has no job id")
        return job_id
    raise SubmitError(failure)


async def withdraw(
    client: httpx.AsyncClient,
    base_url: str,
    headers: dict[str, str],
    submitted: asyncio.Future[int],
    timeout_s: float,
) -> None:
    """Cancel the job of a caller that is itself cancelled (shutdown, its own deadline).

    A submit still in flight is awaited first: its job would otherwise live on at the broker
    with nobody to read it. Nothing starts after this, so the terminal state is not awaited.
    Never raises on failure: the caller must go on with its own cancellation.
    """
    job_id: int | None = None
    try:
        async with asyncio.timeout(timeout_s):
            job_id = await submitted
            response = await client.post(f"{base_url}/v1/jobs/{job_id}/cancel", headers=headers)
            response.raise_for_status()
    except Exception as exc:
        log.warning("broker.withdraw_unconfirmed", job_id=job_id, kind=type(exc).__name__)
    else:
        log.info("broker.job_withdrawn", job_id=job_id)


async def cancel_job(
    client: httpx.AsyncClient,
    base_url: str,
    headers: dict[str, str],
    job_id: int,
    timeout_s: float,
) -> tuple[dict[str, Any], int] | None:
    try:
        async with asyncio.timeout(timeout_s):
            response = await client.post(f"{base_url}/v1/jobs/{job_id}/cancel", headers=headers)
            _guard(response)
            response.raise_for_status()
            while True:
                response = await client.get(f"{base_url}/v1/jobs/{job_id}", headers=headers)
                _guard(response)
                response.raise_for_status()
                body = response.json()
                if body.get("status") in {"error", "failed"} and (
                    capped := cap_reason(str(body.get("error", "")))
                ):
                    raise JobStopped(capped)
                if body.get("status") == "done":
                    return body, job_id
                if body.get("status") in {"error", "failed", "cancelled"}:
                    return None
                await asyncio.sleep(0.1)
    except (TimeoutError, httpx.HTTPError, ValueError, TypeError, AttributeError):
        raise JobStopped("uncertain") from None
