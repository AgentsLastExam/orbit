"""Validated settings for the native CLI."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

PositiveInt = Annotated[int, Field(gt=0, strict=True)]
Modality = Literal["image", "pdf", "audio", "video"]


class QwenCodeSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    max_session_turns: PositiveInt | Literal["default", "unlimited"] = "unlimited"
    reasoning_effort: Literal["default", "none", "low", "medium", "high", "xhigh", "max"] = (
        "default"
    )
    context_window: PositiveInt | Literal["default"] = "default"
    #: Qwen takes it as ``context.autoCompactThreshold``, a fraction of the window, so a
    #: threshold needs ``context_window``.
    auto_compact_threshold: PositiveInt | Literal["default"] = "default"
    max_output_tokens: PositiveInt | Literal["default"] = "default"
    #: Input modalities the model accepts; ``default`` keeps Qwen's detection by model name.
    modalities: tuple[Modality, ...] | Literal["default"] = "default"

    # --- validation ---

    @field_validator("modalities")
    @classmethod
    def _unique(
        cls, value: tuple[Modality, ...] | Literal["default"]
    ) -> tuple[Modality, ...] | Literal["default"]:
        if value != "default" and len(set(value)) != len(value):
            raise ValueError("modalities must be unique")
        return value

    @model_validator(mode="after")
    def _threshold_within_window(self) -> QwenCodeSettings:
        if isinstance(self.auto_compact_threshold, int) and not (
            isinstance(self.context_window, int)
            and self.auto_compact_threshold <= self.context_window
        ):
            raise ValueError("auto_compact_threshold needs a context_window at least as large")
        return self
