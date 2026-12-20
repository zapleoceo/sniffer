"""Owner-only settings for the shared Sniffer role."""

from typing import Any

from sniffer.broker.agent import AGENT, AgentPrompt
from sniffer.broker.usage import current_prompt
from sniffer.db.engine import session_scope
from sniffer.db.repositories.broker_prompts import PromptRepository


def _view(value: AgentPrompt) -> dict[str, Any]:
    return dict(
        id=AGENT,
        name="Sniffer",
        workflow="sniffer",
        queue=None,
        prompt=value.prompt,
        version=value.version,
    )


async def agents() -> dict[str, Any]:
    return {"items": [_view(await current_prompt())]}


async def update(agent_id: str, prompt: str, expected_version: int) -> dict[str, Any]:
    if agent_id != AGENT:
        return {"error": "not_found"}
    if (
        type(expected_version) is not int
        or not 0 <= expected_version < 2**63 - 1
        or not isinstance(prompt, str)
        or not 1 <= len(prompt.strip()) <= 20000
        or "\x00" in prompt
    ):
        return {"error": "invalid_settings"}
    async with session_scope() as session:
        version = await PromptRepository(session).append(expected_version, prompt.strip())
        if version is None:
            return {"error": "version_conflict"}
        await session.commit()
        return _view(AgentPrompt(version, prompt.strip()))
