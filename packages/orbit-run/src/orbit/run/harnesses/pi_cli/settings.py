"""Validated settings for the native CLI."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

PositiveInt = Annotated[int, Field(gt=0, strict=True)]


class PiCliSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    #: Pi clamps ``xhigh`` and ``max`` to ``high`` for a custom model without a level
    #: map, so only levels it sends as requested are accepted.
    thinking: Literal["default", "off", "minimal", "low", "medium", "high"] = "default"
    context_window: PositiveInt | Literal["default"] = "default"
    #: Pi takes it as ``compaction.reserveTokens``, the window less the threshold, so a
    #: threshold needs ``context_window``.
    auto_compact_threshold: PositiveInt | Literal["default"] = "default"
    max_output_tokens: PositiveInt | Literal["default"] = "default"
    disabled_tools: tuple[str, ...] = ()
    #: The model's ``input``: what it takes besides text.
    input: tuple[Literal["text", "image"], ...] | Literal["default"] = "default"

    # --- validation ---

    @field_validator("disabled_tools")
    @classmethod
    def _nonempty_tools(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if any(not value.strip() or "," in value for value in values):
            raise ValueError("tool names must be non-empty and contain no comma")
        return values

    @field_validator("input")
    @classmethod
    def _input(
        cls, value: tuple[str, ...] | Literal["default"]
    ) -> tuple[str, ...] | Literal["default"]:
        if value != "default" and (not value or len(set(value)) != len(value)):
            raise ValueError("input must name each modality once")
        return value

    @model_validator(mode="after")
    def _threshold_within_window(self) -> PiCliSettings:
        if isinstance(self.auto_compact_threshold, int) and not (
            isinstance(self.context_window, int)
            and self.auto_compact_threshold <= self.context_window
        ):
            raise ValueError("auto_compact_threshold needs a context_window at least as large")
        return self
