"""Validated settings for the native CLI."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool

PositiveInt = Annotated[int, Field(gt=0, strict=True)]


class HermesSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    max_turns: PositiveInt | Literal["default"] = "default"
    reasoning_effort: Literal[
        "default", "none", "minimal", "low", "medium", "high", "xhigh", "max"
    ] = "default"
    #: ``model.supports_vision``: whether the model takes images.
    supports_vision: StrictBool | Literal["default"] = "default"
    #: ``model.context_length``.
    context_window: PositiveInt | Literal["default"] = "default"
    #: ``compression.threshold_tokens``, with ``compression.threshold`` at 1 so that
    #: Hermes' own fraction of the window falls back to 85% of it.
    auto_compact_threshold: PositiveInt | Literal["default"] = "default"
