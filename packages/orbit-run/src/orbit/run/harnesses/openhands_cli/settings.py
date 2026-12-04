"""Validated settings for the native CLI."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

PositiveInt = Annotated[int, Field(gt=0, strict=True)]


class OpenHandsCliSettings(BaseModel):
    """OpenHands CLI headless mode takes its model only from the environment; a setting
    here persists the CLI's default agent with that setting changed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    #: The condenser's ``max_tokens``.
    auto_compact_threshold: PositiveInt | Literal["default"] = "default"
    #: ``max_output_tokens`` of the agent's model and of the condenser's.
    max_output_tokens: PositiveInt | Literal["default"] = "default"
