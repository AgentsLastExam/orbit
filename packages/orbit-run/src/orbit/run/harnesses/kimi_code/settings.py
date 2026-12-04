"""Validated settings for the native CLI."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

PositiveInt = Annotated[int, Field(gt=0, strict=True)]
Capability = Literal[
    "thinking",
    "always_thinking",
    "image_in",
    "video_in",
    "audio_in",
    "tool_use",
    "dynamically_loaded_tools",
]


class KimiCodeSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    #: Kimi requires every model to declare its context window; there is no native default.
    context_window: PositiveInt = 262144
    #: Kimi's ``loop_control.reserved_context_size``, the window less this threshold, with
    #: ``compaction_trigger_ratio`` at its highest, 0.99, so that the reserve decides.
    auto_compact_threshold: PositiveInt | Literal["default"] = "default"
    #: The model's ``max_output_size``.
    max_output_tokens: PositiveInt | Literal["default"] = "default"
    capabilities: tuple[Capability, ...] = ()
    thinking_effort: Literal["default", "off", "low", "medium", "high", "xhigh", "max"] = "default"
    max_steps_per_turn: PositiveInt | Literal["default", "unlimited"] = "unlimited"

    # --- validation ---

    @model_validator(mode="after")
    def _effort_needs_thinking(self) -> KimiCodeSettings:
        if self.thinking_effort not in {"default", "off"} and not {
            "thinking",
            "always_thinking",
        } & set(self.capabilities):
            raise ValueError("thinking_effort requires the thinking or always_thinking capability")
        if len(set(self.capabilities)) != len(self.capabilities):
            raise ValueError("capabilities must be unique")
        if (
            isinstance(self.auto_compact_threshold, int)
            and self.auto_compact_threshold >= self.context_window
        ):
            # Kimi ignores a reserve that is not smaller than the window.
            raise ValueError("auto_compact_threshold must be below context_window")
        return self
