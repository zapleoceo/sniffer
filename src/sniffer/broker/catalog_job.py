"""The catalog agent owns one live Broker job across native tool turns."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

import httpx
import structlog

from sniffer.broker.agent import PromptSource, agent_headers
from sniffer.broker.output import valid_tool_call_id
from sniffer.broker.primary import cancel_job

log = structlog.get_logger(__name__)
_TOOLS = {"catalog_search", "catalog_coverage"}
_TERMINAL = {"done", "error", "failed", "cancelled"}


class CatalogJobError(RuntimeError):
    """A safe protocol error without the Broker response body."""


class CatalogToolJob:
    def __init__(
        self, client: httpx.AsyncClient, base_url: str, key: str, cancel_timeout_s: float
    ) -> None:
        self._client = client
        self._url = f"{base_url}/v1/jobs"
        self._base_url = base_url
        self._headers = {"X-Project-Key": key}
        self._cancel_timeout_s = cancel_timeout_s
        self._job_id: int | None = None
        self._call_id: str | None = None

    async def turn(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        temperature: float,
        prompt_source: PromptSource,
    ) -> tuple[dict[str, Any], int]:
        try:
            if len(tools) != len(_TOOLS) or {tool["function"]["name"] for tool in tools} != _TOOLS:
                raise CatalogJobError("catalog tools differ from allowlist")
            if self._job_id is None:
                agent = await prompt_source()
                response = await self._client.post(
                    self._url,
                    params={"queue": "agent.sniffer"},
                    headers={
                        **self._headers,
                        **agent_headers(agent.labels()),
                        "Idempotency-Key": str(uuid4()),
                    },
                    json={
                        "messages": agent.messages(messages, "catalog search"),
                        "labels": agent.labels(),
                        "tools": tools,
                        "tool_choice": "auto",
                        "key_tier": "free",
                        "max_tokens": max_tokens,
                        "temperature": temperature,
                    },
                )
                response.raise_for_status()
                job_id = response.json()["job_id"]
                if response.status_code != 202 or type(job_id) is not int or job_id <= 0:
                    raise CatalogJobError("invalid catalog job admission")
                self._job_id = job_id
            else:
                job_id = self._job_id
                await self._continue(job_id, messages)
            return await self._poll(job_id), job_id
        except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError):
            # A timed-out submit may already have reached the broker. The caller
            # can use its deterministic catalog result without issuing another job.
            raise CatalogJobError("catalog broker request failed") from None

    async def _continue(self, job_id: int, messages: list[dict[str, Any]]) -> None:
        result = messages[-1] if messages else {}
        if (
            self._call_id is None
            or result.get("role") != "tool"
            or result.get("tool_call_id") != self._call_id
            or not isinstance(result.get("content"), str)
        ):
            raise CatalogJobError("catalog callback does not match pending tool")
        response = await self._client.post(
            f"{self._url}/{job_id}/tool-results",
            headers=self._headers,
            json={"call_id": self._call_id, "success": True, "content": result["content"]},
        )
        response.raise_for_status()
        if response.status_code != 202 or type(response.json().get("accepted")) is not bool:
            raise CatalogJobError("invalid catalog callback receipt")
        log.info("broker.catalog_callback_received", job_id=job_id)
        self._call_id = None

    async def _poll(self, job_id: int) -> dict[str, Any]:
        while True:
            response = await self._client.get(f"{self._url}/{job_id}", headers=self._headers)
            response.raise_for_status()
            body: dict[str, Any] = response.json()
            status = body["status"]
            if status in _TERMINAL:
                self._job_id = None
                if status != "done":
                    raise CatalogJobError("catalog job stopped")
                if body.get("finish_reason") == "tool_calls" and body.get("text") is None:
                    return {**body, "text": ""}
                return body
            if status != "pending":
                raise CatalogJobError("unknown catalog job status")
            if body.get("tool_calls") is not None:
                self._call_id = _callback_id(body)
                return {**body, "text": ""}
            await asyncio.sleep(min(2.0, max(0.1, float(body.get("poll_after_s") or 1))))

    async def cancel(self) -> None:
        if self._job_id is not None:
            try:
                await cancel_job(
                    self._client,
                    self._base_url,
                    self._headers,
                    self._job_id,
                    self._cancel_timeout_s,
                )
            finally:
                self._job_id = None


def _callback_id(body: dict[str, Any]) -> str:
    calls = body["tool_calls"]
    if body.get("finish_reason") != "tool_calls" or not isinstance(calls, list) or len(calls) != 1:
        raise CatalogJobError("invalid catalog callback")
    call_id = calls[0].get("id")
    if not valid_tool_call_id(call_id, max_chars=128):
        raise CatalogJobError("invalid catalog callback id")
    return call_id
