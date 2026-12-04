"""Validated settings for the native CLI."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

PositiveInt = Annotated[int, Field(gt=0, strict=True)]


class GrokBuildSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    max_turns: PositiveInt | Literal["default", "unlimited"] = "unlimited"
    reasoning_effort: Literal[
        "default", "none", "minimal", "low", "medium", "high", "xhigh", "max"
    ] = "high"
    disabled_tools: tuple[str, ...] = ()
    #: The model's ``context_window``; Grok assumes 200,000 for a model it does not know.
    context_window: PositiveInt | Literal["default"] = "default"
    #: The model's ``auto_compact_threshold_percent``, a whole percent of the window rounded
    #: down, so a threshold needs ``context_window``.
    auto_compact_threshold: PositiveInt | Literal["default"] = "default"
    #: The model's ``max_completion_tokens``.
    max_output_tokens: PositiveInt | Literal["default"] = "default"

    # --- validation ---

    @field_validator("disabled_tools")
    @classmethod
    def _nonempty_tools(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if any(not value.strip() for value in values):
            raise ValueError("tool names must be non-empty")
        return values

    @model_validator(mode="after")
    def _threshold_within_window(self) -> GrokBuildSettings:
        if isinstance(self.auto_compact_threshold, int) and not (
            isinstance(self.context_window, int)
            and self.auto_compact_threshold <= self.context_window
        ):
            raise ValueError("auto_compact_threshold needs a context_window at least as large")
        return self
