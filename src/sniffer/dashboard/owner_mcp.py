"""Vera's owner-only view of the existing Sniffer operations."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any, Literal

import structlog
from fastapi.encoders import jsonable_encoder
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, SkipValidation

from sniffer.catalog_mcp.address import OWNER_PATH, PUBLIC_HOST
from sniffer.config import get_settings
from sniffer.dashboard import auth, catalog_settings, data, reauth
from sniffer.dashboard import broker_agents as prompts
from sniffer.dashboard.inventory import TEXT_PREVIEW

log = structlog.get_logger(__name__)
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True)
RETRY = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True)
REAUTH = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False)


class SessionStatus(BaseModel):
    sessions: list[dict[str, Any]]
    ttl_s: int
    can_reauth: bool


class SessionStep(BaseModel):
    status: Literal["code_required", "password_required", "saved", "error"]
    flow_id: str | None = None
    ttl_s: int | None = None
    error_code: Literal["invalid_input", "start_failed", "verify_failed"] | None = None
    message: str | None = None


def authorized(token: str) -> bool:
    configured = get_settings().owner_mcp_token.get_secret_value()
    return bool(configured and token) and secrets.compare_digest(
        token.encode(), configured.encode()
    )


def _wire(value: object) -> Any:
    return jsonable_encoder(value, custom_encoder={Decimal: str})


def make_server() -> FastMCP:
    owner = FastMCP(
        "SnifferBot Owner",
        streamable_http_path=OWNER_PATH,
        stateless_http=True,
        json_response=True,
        max_request_body_size=262144,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[PUBLIC_HOST, f"{PUBLIC_HOST}:443"],
            allowed_origins=[f"https://{PUBLIC_HOST}"],
        ),
    )
    read_slots = asyncio.Semaphore(2)

    async def read[T](operation: Callable[[], Awaitable[T]], *, budget_s: float = 5) -> T:
        try:
            async with asyncio.timeout(budget_s), read_slots:
                return await operation()
        except Exception as exc:
            log.warning(
                "owner_mcp.read_failed", operation=operation.__name__, kind=type(exc).__name__
            )
            raise RuntimeError("Sniffer owner data is temporarily unavailable.") from None

    @owner.tool(annotations=READ_ONLY)
    async def overview() -> dict[str, Any]:
        """Recent requests, users, collection totals, spend and current userbot state."""

        async def owner_overview() -> data.Overview:
            return await data.overview(bounded_raw_count=True)

        return dict(_wire(await read(owner_overview, budget_s=15)))

    @owner.tool(annotations=READ_ONLY)
    async def inventory() -> dict[str, Any]:
        """Collection inventory and delivery, chat registry, joins and retry eligibility."""
        snapshot = await read(data.inventory, budget_s=10)
        result = dict(_wire(snapshot))
        # Keep the old screen's preview for raw Telegram posts.
        result["raw"] = [
            {
                "chat_tg_id": row.chat_tg_id,
                "msg_id": row.msg_id,
                "posted_at": row.posted_at.isoformat(),
                "has_media": row.has_media,
                "stage": row.stage,
                "text": row.text[:TEXT_PREVIEW],
            }
            for row in snapshot.raw
        ]
        return result

    @owner.tool(annotations=READ_ONLY)
    async def request_detail(request_id: int) -> dict[str, Any]:
        """One request, timing, costs and dialogue."""
        return {"item": _wire(await read(lambda: data.request_detail(request_id)))}

    @owner.tool(annotations=READ_ONLY)
    async def user_detail(user_id: int) -> dict[str, Any]:
        """One user with the most recent dialogue."""
        return {"item": _wire(await read(lambda: data.user_detail(user_id)))}

    @owner.tool(annotations=READ_ONLY)
    async def session_status() -> SessionStatus:
        """Userbot session metadata and reauthorization availability."""
        return SessionStatus(
            sessions=_wire(await read(data.session_states)),
            ttl_s=reauth.FLOW_TTL_S,
            can_reauth=not reauth.missing_settings(),
        )

    @owner.tool(annotations=RETRY)
    async def reject_retry(key: str, request_id: str) -> dict[str, Any]:
        """Queue the retry of one eligible rejection using a stable request ID."""
        try:
            result = await data.request_retry(
                key, idempotency_key=request_id, requested_by=auth.owner_id()
            )
        except Exception as exc:
            log.warning("owner_mcp.retry_failed", kind=type(exc).__name__)
            raise RuntimeError("Sniffer could not queue the retry.") from None
        log.info(
            "owner_mcp.reject_retry",
            status=result.status.value,
            code=result.decision.code.value,
            attempt=result.record.id if result.record else None,
        )
        return dict(_wire(result))

    @owner.tool(annotations=REAUTH)
    async def session_start(phone: SkipValidation[str] = "") -> SessionStep:
        """Have Telegram send the owner's one-time userbot reauthorization code."""
        if not isinstance(phone, str):
            return SessionStep(status="error", error_code="invalid_input", message="Укажите номер.")
        try:
            flow_id = await reauth.start(phone)
        except Exception as exc:
            log.warning("owner_mcp.session_start_failed", kind=type(exc).__name__)
            return SessionStep(
                status="error",
                error_code="start_failed",
                message="Не удалось запросить код Telegram.",
            )
        return SessionStep(status="code_required", flow_id=flow_id, ttl_s=reauth.FLOW_TTL_S)

    @owner.tool(annotations=REAUTH)
    async def session_verify(
        flow_id: SkipValidation[str] = "",
        code: SkipValidation[str] = "",
        password: SkipValidation[str] = "",
    ) -> SessionStep:
        """Verify the one-time code or, when prompted, the Telegram cloud password."""
        # The framework's ordinary validation errors can contain supplied inputs.
        if not all(isinstance(value, str) for value in (flow_id, code, password)) or not flow_id:
            return SessionStep(status="error", error_code="invalid_input", message="Введите код.")
        try:
            await reauth.verify(flow_id, code=code, password=password)
        except reauth.NeedsPassword:
            return SessionStep(status="password_required", flow_id=flow_id, ttl_s=reauth.FLOW_TTL_S)
        except Exception as exc:
            log.warning("owner_mcp.session_verify_failed", kind=type(exc).__name__)
            return SessionStep(
                status="error",
                error_code="verify_failed",
                message="Проверьте код или пароль. Если срок вышел, начните заново.",
            )
        return SessionStep(status="saved")

    @owner.tool(annotations=READ_ONLY)
    async def agent_settings() -> dict[str, Any]:
        """Read the current catalogue model settings and deployment scope."""
        return await read(catalog_settings.current)

    @owner.tool(annotations=REAUTH)
    async def agent_settings_update(
        expected_version: SkipValidation[int],
        enabled: SkipValidation[bool],
        prompt: SkipValidation[str],
        max_turns: SkipValidation[int],
        max_calls: SkipValidation[int],
        deadline_s: SkipValidation[int],
    ) -> dict[str, Any]:
        """Save a complete catalogue configuration if the displayed version is current."""
        try:
            async with asyncio.timeout(5):
                return await catalog_settings.update(
                    expected_version,
                    enabled=enabled,
                    prompt=prompt,
                    max_turns=max_turns,
                    max_calls=max_calls,
                    deadline_s=deadline_s,
                )
        except Exception as exc:
            log.warning("owner_mcp.settings_failed", kind=type(exc).__name__)
            raise RuntimeError("Sniffer owner settings unavailable.") from None

    @owner.tool(annotations=READ_ONLY)
    async def broker_agents() -> dict[str, Any]:
        """Read the named Sniffer role used across model requests."""
        return await read(prompts.agents)

    @owner.tool(annotations=REAUTH)
    async def update_broker_agent(
        agent_id: SkipValidation[str],
        prompt: SkipValidation[str],
        expected_version: SkipValidation[int],
    ) -> dict[str, Any]:
        """Append one owner prompt revision if the displayed version is current."""
        try:
            async with asyncio.timeout(5):
                return await prompts.update(agent_id, prompt, expected_version)
        except Exception as exc:
            log.warning("owner_mcp.prompt_update_failed", kind=type(exc).__name__)
            raise RuntimeError("Sniffer settings unavailable.") from None

    return owner
