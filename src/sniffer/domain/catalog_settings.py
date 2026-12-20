"""Validated, owner-editable model loop. Scope, credentials and tools stay server-owned."""

from pydantic import BaseModel, ConfigDict, Field, field_validator


class CatalogSettings(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, str_strip_whitespace=True)

    enabled: bool = True
    prompt: str = Field(
        default="Read catalog_search and catalog_coverage for the bound request. "
        "Do not invent or modify search conditions. Summarize availability.",
        min_length=1,
        max_length=3000,
    )
    max_turns: int = Field(default=3, ge=2, le=8)
    max_calls: int = Field(default=4, ge=1, le=12)
    deadline_s: int = Field(default=18, ge=1, le=60)

    @field_validator("prompt")
    @classmethod
    def printable(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("invalid_prompt")
        return value
