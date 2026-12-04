"""Validated settings for the native CLI."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

PositiveInt = Annotated[int, Field(gt=0, strict=True)]


class DroidSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    #: The custom model's ``maxContextLimit``, the input window Droid plans against.
    context_window: PositiveInt | Literal["default"] = "default"
    #: ``compactionTokenLimit``, which Droid lowers to the input window.
    auto_compact_threshold: PositiveInt | Literal["default"] = "default"
    #: The custom model's ``maxOutputTokens``, which Droid lowers to half the input window.
    max_output_tokens: PositiveInt | Literal["default"] = "default"
    disabled_tools: tuple[str, ...] = ()
    #: The custom model's ``noImageSupport``: whether Droid withholds images from the model.
    no_image_support: StrictBool | Literal["default"] = "default"

    # --- validation ---

    @field_validator("disabled_tools")
    @classmethod
    def _nonempty_tools(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if any(not value.strip() or "," in value for value in values):
            raise ValueError("tool names must be non-empty and contain no comma")
        return values
