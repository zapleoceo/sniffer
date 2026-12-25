"""Клиент AIbroker.

Чат у брокера только асинхронный: submit возвращает 202 с job_id, ответ
забирается поллингом. Синхронный /v1/chat отдаёт 410 Gone — держать
соединение нельзя, потому что цепочка фолбэков может идти дольше любого
разумного read-timeout.

Каждое задание идёт по цепочке моделей агента (`broker/jobs.py`, `QUEUE`): модель
и запасные выбирает владелец в брокере, здесь модель не называется.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

import httpx
import structlog

from sniffer.broker.agent import AgentPrompt, PromptSource, agent_headers
from sniffer.broker.catalog_job import CatalogJobError, CatalogToolJob
from sniffer.broker.contracts import UsageSink
from sniffer.broker.jobs import (
    CAP_ERROR,
    JobStopped,
    SubmitError,
    cancel_job,
    cap_reason,
    submit,
    withdraw,
)
from sniffer.broker.output import InvalidOutput, OutputReason, check_schema, parse_object
from sniffer.config import get_settings

log = structlog.get_logger(__name__)


class BrokerError(RuntimeError):
    """Брокер не смог выполнить запрос."""


class BrokerCapError(BrokerError):
    """Брокер отказал по дневному лимиту проекта; сразу не ретраить.

    Исчерпанный лимит ждёт 00:00 UTC. `zero_cap` — лимит равен нулю: полночь
    ничего не меняет, ждать надо, пока снова ответят бесплатные модели. Так же
    помечен отказ, когда на задание не ответила ни одна модель цепочки.
    `after_answers` ставит тот, кто вёл серию запросов: до отказа модель уже отвечала.
    """

    after_answers = False

    def __init__(self, message: str = CAP_ERROR, *, zero_cap: bool = False) -> None:
        self.zero_cap = zero_cap
        super().__init__(message)


class BrokerOutputError(BrokerError):
    """Paid output rejected locally; safe diagnostics never contain model text."""

    def __init__(self, reason: OutputReason, result: BrokerResult) -> None:
        self.reason = reason
        self.request_id = result.request_id
        self.job_id = result.job_id
        self.provider = result.provider
        self.finish_reason = result.finish_reason
        super().__init__(
            f"structured output rejected: {reason}; provider={self.provider}; "
            f"request_id={self.request_id}; job_id={self.job_id}"
        )


@dataclass(slots=True)
class BrokerResult:
    """Ответ брокера целиком, вместе с учётными полями.

    `request_id` — идентификатор строки в `usage_log` брокера. Без него связать
    наш запрос с расходом можно только по времени, то есть неверно при
    параллельных запросах (docs/dashboard.md). Ради него результат и расширен:
    раньше он нёс только текст, провайдера и стоимость.
    """

    text: str
    provider: str | None = None
    cost_usd: float | None = None
    request_id: int | None = None
    model: str | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    latency_ms: int | None = None
    job_id: int | None = None
    finish_reason: str | None = None
    refusal: bool = False
    tool_calls: list[dict[str, Any]] | None = None


class BrokerClient:
    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        usage: UsageSink | None = None,
        catalog_agent: bool = False,
        prompt_source: PromptSource | None = None,
    ) -> None:
        settings = get_settings()
        self._base_url = settings.broker_url.rstrip("/")
        self._key = settings.broker_project_key
        self._timeout_s = settings.broker_timeout_s
        self._settings = settings
        self._client = client or httpx.AsyncClient(timeout=30.0)
        self._catalog_job = (
            CatalogToolJob(
                self._client, self._base_url, self._key, settings.broker_cancel_timeout_s
            )
            if catalog_agent
            else None
        )
        # Приёмник учёта внедряется и только внедряется. Раньше здесь стояло
        # «None означает учёт по умолчанию», и `default_usage_sink` брался
        # импортом из `broker.usage` — а тот тянет `db.engine` и репозитории.
        # То есть контракт обещал независимость от базы, а импорт клиента
        # тянул SQLAlchemy: `pytest` без Postgres, маленькая утилита, любой
        # процесс без БД платили за это на ровном месте. Кто хочет учёт —
        # передаёт приёмник (`broker/usage.py::default_usage_sink`).
        self._usage = usage
        # Сколько раз модель ответила этому клиенту, включая негодные ответы.
        self.answers = 0
        self._prompt_source = prompt_source

    async def _prompt(self) -> AgentPrompt:
        if self._prompt_source is None:
            return AgentPrompt()
        try:
            return await self._prompt_source()
        except Exception as exc:
            log.warning("broker.agent_unavailable", kind=type(exc).__name__)
            raise BrokerError("Sniffer agent settings unavailable") from None

    async def aclose(self) -> None:
        try:
            if self._catalog_job is not None:
                await self._catalog_job.cancel()
        except JobStopped as exc:
            log.warning("broker.catalog_cancel_unconfirmed", reason=exc.reason)
        finally:
            await self._client.aclose()

    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        capability: str = "chat:fast",
        response_format: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.7,
    ) -> BrokerResult:
        """`capability` — метка для учёта расходов; полосу и модели задаёт цепочка."""
        if self._catalog_job is not None:
            if (
                capability != "chat:sales"
                or tools is None
                or tool_choice not in (None, "auto")
                or response_format is not None
            ):
                raise BrokerError("unsupported catalog agent request")
            try:
                async with asyncio.timeout(self._timeout_s):
                    body, job_id = await self._catalog_job.turn(
                        messages, tools, max_tokens, temperature, self._prompt
                    )
            except (CatalogJobError, TimeoutError) as exc:
                raise BrokerError(str(exc) or "catalog broker timed out") from None
            result = _result(body, job_id)
            if body["status"] == "done":
                await self._account(capability, result)
                log.info(
                    "broker.catalog_job_completed",
                    job_id=job_id,
                    provider=result.provider,
                    model_served=body.get("model_served"),
                )
            return result
        return await self._chat(
            messages,
            agent=await self._prompt(),
            capability=capability,
            response_format=response_format,
            tools=tools,
            tool_choice=tool_choice,
            max_tokens=max_tokens,
            temperature=temperature,
        )

    async def _chat(
        self,
        messages: list[dict[str, Any]],
        *,
        agent: AgentPrompt,
        capability: str,
        response_format: dict[str, Any] | None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        max_tokens: int,
        temperature: float,
    ) -> BrokerResult:
        if tools is not None and (not tools or response_format is not None):
            raise ValueError("tools must be nonempty and cannot accompany response_format")
        if tool_choice is not None and tools is None:
            raise ValueError("tool_choice requires tools")
        payload: dict[str, Any] = {
            "messages": agent.messages(
                messages, (response_format or {}).get("json_schema", {}).get("name", capability)
            ),
            "labels": agent.labels(),
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if response_format is not None:
            payload["response_format"] = response_format
        if tools is not None:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice if tool_choice is not None else "auto"

        result = await self._run(payload)
        await self._account(capability, result)
        return result

    async def _run(self, payload: dict[str, Any]) -> BrokerResult:
        """One job from submit to a terminal state. A stopped caller leaves no job behind."""
        headers = {"X-Project-Key": self._key}
        cancel_timeout_s = self._settings.broker_cancel_timeout_s
        submitted = asyncio.ensure_future(submit(self._client, self._base_url, self._key, payload))
        try:
            # Shielded: a caller that goes away mid-submit still needs the id to withdraw the job.
            job_id, wait_s = await asyncio.shield(submitted)
            result = await self._poll(job_id, max(self._timeout_s, wait_s))
        except SubmitError as exc:
            raise _refused(str(exc)) from None
        except asyncio.CancelledError:
            await withdraw(self._client, self._base_url, headers, submitted, cancel_timeout_s)
            raise
        if result is not None:
            return result
        stopping = asyncio.ensure_future(
            cancel_job(self._client, self._base_url, headers, job_id, cancel_timeout_s)
        )
        try:
            late = await asyncio.shield(stopping)
        except asyncio.CancelledError:
            # The cancel request itself is not torn off half-way; it has its own deadline.
            await asyncio.gather(stopping, return_exceptions=True)
            raise
        except JobStopped as exc:
            if exc.reason in {"cap", "zero_cap"}:
                raise BrokerCapError(zero_cap=exc.reason == "zero_cap") from None
            raise BrokerError(f"job {job_id}: {exc}") from None
        if late is None:
            raise BrokerCapError(f"job {job_id}: no model answered in time", zero_cap=True)
        # The job finished while it was being cancelled: the answer is as good as any.
        return _result(*late)

    async def structured(
        self,
        prompt: str,
        *,
        schema: dict[str, Any],
        schema_name: str,
        capability: str = "structured",
        system: str | None = None,
        max_tokens: int = 2048,
    ) -> dict[str, Any]:
        """Request a schema, then independently validate the paid response.

        Provider constraints do not prevent truncation or refusal. Never repair
        output and never resubmit: the broker checks the same schema and moves on to the
        next model of the chain by itself.
        """
        check_schema(schema)
        messages: list[dict[str, Any]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        response_format = {
            "type": "json_schema",
            "json_schema": {"name": schema_name, "strict": True, "schema": schema},
        }
        result = await self._chat(
            messages,
            agent=await self._prompt(),
            capability=capability,
            max_tokens=max_tokens,
            temperature=0.1,
            response_format=response_format,
        )
        return _validated(result, schema)

    async def transcribe(self, audio: bytes, *, filename: str = "voice.ogg") -> str:
        """Голос → текст. Синхронный запрос: у брокера это прокси, не очередь.

        Отдельным методом, а не через `chat`, потому что это другой протокол:
        multipart с файлом вместо JSON с сообщениями, и свой эндпоинт
        `/v1/transcribe`. Общего у них только ключ проекта и учёт расходов.
        Цепочка агента сюда не подходит: в ней текстовые модели, звук они не читают.

        Ответ отдаёт `request_id` из `usage_log` брокера — тот же якорь, по
        которому связываются расходы обычных вызовов (docs/dashboard.md).
        """
        agent = await self._prompt()
        response = await self._client.post(
            f"{self._base_url}/v1/transcribe",
            headers={"X-Project-Key": self._key, **agent_headers(agent.labels())},
            params={"workflow": "sniffer-voice"},
            data={
                "context": "SnifferBot: голосовой запрос пользователя для поиска.",
                "task": "Дословно расшифруй запись на языке оригинала.",
                "prompt": agent.prompt,
            },
            files={"file": (filename, audio, "application/octet-stream")},
            timeout=self._timeout_s,
        )
        if response.status_code >= 400:
            raise BrokerError(f"transcribe {response.status_code}: {response.text[:200]}")
        body = response.json()
        await self._account(
            "transcription",
            BrokerResult(
                text="",
                provider=body.get("provider"),
                cost_usd=body.get("cost_usd"),
                request_id=_as_int(body.get("request_id")),
                model=body.get("model"),
                latency_ms=_as_int(body.get("latency_ms")),
            ),
        )
        return str(body.get("text") or "").strip()

    async def _poll(self, job_id: int, timeout_s: float) -> BrokerResult | None:
        """The finished job, or None when it is still running at the deadline."""
        deadline = time.monotonic() + timeout_s
        pause_s = 2.0
        while time.monotonic() < deadline:
            await asyncio.sleep(pause_s)
            try:
                response = await self._client.get(
                    f"{self._base_url}/v1/jobs/{job_id}", headers={"X-Project-Key": self._key}
                )
            except httpx.TransportError as exc:
                # The job lives on without us: a lost poll must not turn into a second job.
                log.warning("broker.poll_lost", job_id=job_id, kind=type(exc).__name__)
                continue
            if response.status_code >= 500:
                log.warning("broker.poll_lost", job_id=job_id, kind=str(response.status_code))
                continue
            if response.status_code >= 400:
                raise BrokerError(f"poll {response.status_code}: {response.text[:300]}")
            body = response.json()
            status = body.get("status")
            if status == "done":
                return _result(body, job_id)
            if status in {"error", "failed", "cancelled"}:
                raise _refused(str(body.get("error") or f"job {job_id} {status}"))
            pause_s = min(2.0, max(0.1, float(body.get("poll_after_s") or 2)))
        return None

    async def _account(self, capability: str, result: BrokerResult) -> None:
        """Записать расход. Ошибка учёта не отменяет полученный ответ.

        Учёт — служебная запись, а ответ модели уже оплачен: падать здесь
        значило бы выбрасывать то, за что заплатили, из-за недоступной базы.
        Поэтому ошибка идёт в лог, а не наружу.
        """
        self.answers += 1
        if self._usage is None:
            return
        try:
            await self._usage(capability, result)
        # Широкий except намеренно: см. докстринг — ответ уже оплачен.
        except Exception as exc:
            log.warning("broker.usage_not_recorded", kind=type(exc).__name__, error=str(exc))


def _refused(error: str) -> BrokerError:
    if capped := cap_reason(error):
        log.warning("broker.cap_reached", kind=capped)
        return BrokerCapError(error, zero_cap=capped == "zero_cap")
    return BrokerError(error)


def _result(body: dict[str, Any], job_id: int) -> BrokerResult:
    return BrokerResult(
        text=body.get("text", ""),
        provider=body.get("provider"),
        cost_usd=body.get("cost_usd"),
        request_id=_as_int(body.get("request_id")),
        model=body.get("model"),
        tokens_in=_as_int(body.get("tokens_in")) or 0,
        tokens_out=_as_int(body.get("tokens_out")) or 0,
        latency_ms=_as_int(body.get("latency_ms")),
        job_id=job_id,
        finish_reason=body.get("finish_reason"),
        refusal=bool(body.get("refusal")),
        tool_calls=body.get("tool_calls"),
    )


def _validated(result: BrokerResult, schema: dict[str, Any]) -> dict[str, Any]:
    if result.refusal:
        raise BrokerOutputError("refusal", result)
    if result.finish_reason is not None and (
        not isinstance(result.finish_reason, str)
        or result.finish_reason.lower() not in {"stop", "end_turn", "completed"}
    ):
        raise BrokerOutputError("incomplete", result)
    try:
        return parse_object(result.text, schema)
    except InvalidOutput as exc:
        # Do not chain jsonschema's exception: it contains the raw instance.
        raise BrokerOutputError(exc.reason, result) from None


def _as_int(value: Any) -> int | None:
    """Число из ответа брокера. Провайдеры присылают то `12`, то `"12"`."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
