"""Validated settings for the native CLI."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, PositiveInt


class CodexCliSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    reasoning_effort: Literal[
        "default", "none", "minimal", "low", "medium", "high", "xhigh", "max"
    ] = "default"
    #: OpenAI's hosted web search, used only when the Task's network is open.
    web_search: bool = True
    #: ``model_context_window``, which Codex lowers to the model's catalog maximum.
    context_window: PositiveInt | Literal["default"] = "default"
    #: ``model_auto_compact_token_limit``, which Codex lowers to 90% of the context window.
    auto_compact_threshold: PositiveInt | Literal["default"] = "default"
