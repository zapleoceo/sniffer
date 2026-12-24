"""One bounded subscription job; never fall back while its outcome is uncertain."""

from __future__ import annotations

import asyncio
from typing import Any, Literal
from uuid import uuid4

import httpx
import structlog

from sniffer.broker.agent import agent_headers

log = structlog.get_logger(__name__)

# Брокер начинает этим текстом отказ, когда платный путь проекту закрыт.
CAP_ERROR = "daily budget cap reached"
# Так он уточняет, что лимит проекта равен нулю: ничего не потрачено и в 00:00 UTC
# ничего не изменится, просто бесплатные модели сейчас не ответили.
# Запятая отличает ноль от дробного лимита («$0.50»).
ZERO_CAP = "the cap is $0,"

CapReason = Literal["cap", "zero_cap"]


def cap_reason(text: str) -> CapReason | None:
    """Единственное место, где отказ по лимиту узнаётся по тексту брокера."""
    if CAP_ERROR not in text:
        return None
    return "zero_cap" if ZERO_CAP in text else "cap"


class PrimaryStopped(RuntimeError):
    def __init__(self, reason: Literal["cap", "zero_cap", "access", "uncertain"]) -> None:
        self.reason = reason
        super().__init__(f"subscription attempt stopped: {reason}")


def _guard(response: httpx.Response) -> None:
    if response.status_code >= 400 and (capped := cap_reason(response.text)):
        raise PrimaryStopped(capped)
    if response.status_code in {401, 403}:
        raise PrimaryStopped("access")


async def _submit(
    client: httpx.AsyncClient,
    base_url: str,
    headers: dict[str, str],
    capability: str,
    payload: dict[str, Any],
) -> int | None:
    """The job id; None is an explicit admission rejection, before a job was created."""
    response = await client.post(
        f"{base_url}/v1/jobs",
        params={"capability": capability},
        headers={**headers, **agent_headers(payload["labels"]), "Idempotency-Key": str(uuid4())},
        json=payload,
    )
    _guard(response)
    if response.status_code in {400, 404, 422, 429, 503}:
        return None
    if response.status_code != 202:
        raise PrimaryStopped("uncertain")
    value = response.json().get("job_id")
    if type(value) is not int or value <= 0:
        raise PrimaryStopped("uncertain")
    return value


async def attempt(
    client: httpx.AsyncClient,
    base_url: str,
    key: str,
    capability: str,
    payload: dict[str, Any],
    *,
    timeout_s: float,
    cancel_timeout_s: float,
) -> tuple[dict[str, Any], int] | None:
    """None permits the old route; access/cap/ambiguous submit never do.

    max_tokens/temperature are deliberately absent: the subscription contract
    does not forward them. The original API payload retains both controls.
    """
    headers = {"X-Project-Key": key}
    job_id: int | None = None
    # Shielded: a caller that goes away mid-submit still needs the id to withdraw the job.
    submit = asyncio.ensure_future(_submit(client, base_url, headers, capability, payload))
    try:
        async with asyncio.timeout(timeout_s):
            job_id = await asyncio.shield(submit)
            if job_id is None:
                return None
            while True:
                response = await client.get(f"{base_url}/v1/jobs/{job_id}", headers=headers)
                _guard(response)
                response.raise_for_status()
                body = response.json()
                if body.get("status") == "done":
                    return body, job_id
                if body.get("status") in {"error", "failed", "cancelled"}:
                    if capped := cap_reason(str(body.get("error", ""))):
                        raise PrimaryStopped(capped)
                    return None
                if body.get("tool_calls"):
                    # Subscription tools pause a live CLI and require /tool-results,
                    # unlike our stateless native API turns. Never expose an
                    # unconsumed callback or leave it running beside the fallback.
                    break
                await asyncio.sleep(min(2.0, max(0.1, float(body.get("poll_after_s", 2)))))
    except (TimeoutError, httpx.HTTPError, ValueError, TypeError, AttributeError):
        if job_id is None:
            # The submit may have reached Broker. Never resubmit or start a paid
            # fallback without a job id with which to resolve that uncertainty.
            submit.cancel()
            raise PrimaryStopped("uncertain") from None
    except asyncio.CancelledError:
        await withdraw(client, base_url, headers, submit, cancel_timeout_s)
        raise
    # A known job must become terminal before the old route may start. A mere
    # cancel_requested means the CLI can still be running and is insufficient.
    stopping = asyncio.ensure_future(
        cancel_job(client, base_url, headers, job_id, cancel_timeout_s)
    )
    try:
        return await asyncio.shield(stopping)
    except asyncio.CancelledError:
        # The cancel request itself is not torn off half-way; it has its own deadline.
        await asyncio.gather(stopping, return_exceptions=True)
        raise


async def withdraw(
    client: httpx.AsyncClient,
    base_url: str,
    headers: dict[str, str],
    submit: asyncio.Future[int | None] | asyncio.Future[int],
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
            job_id = await submit
            if job_id is None:
                return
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
                    raise PrimaryStopped(capped)
                if body.get("status") == "done":
                    return body, job_id
                if body.get("status") in {"error", "failed", "cancelled"}:
                    return None
                await asyncio.sleep(0.1)
    except (TimeoutError, httpx.HTTPError, ValueError, TypeError, AttributeError):
        raise PrimaryStopped("uncertain") from None
