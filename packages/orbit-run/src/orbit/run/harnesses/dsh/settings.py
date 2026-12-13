"""Validated settings for the native CLI."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

PositiveInt = Annotated[int, Field(gt=0, strict=True)]


class DshSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    #: Declared as the model's one reasoning level and sent on every request, or with a
    #: ``catalog``, one of the levels its entry offers. ``off`` is absent: dsh sends nothing
    #: for it, the same request as ``default``.
    reasoning_effort: Literal["default", "minimal", "low", "medium", "high", "xhigh", "max"] = (
        "default"
    )
    #: The model's ``contextWindow``; dsh assumes 1,000,000 for a model it does not know.
    context_window: PositiveInt | Literal["default"] = "default"
    #: dsh takes it as its compaction ``thresholdRatio``, a fraction of the window, so a
    #: threshold needs ``context_window``.
    auto_compact_threshold: PositiveInt | Literal["default"] = "default"
    #: The model's ``maxTokens``, asked for on every request; dsh otherwise asks for 128,000.
    max_output_tokens: PositiveInt | Literal["default"] = "default"
    #: The model's ``input``: what it takes besides text; dsh otherwise takes text only.
    input: tuple[Literal["text", "image"], ...] | Literal["default"] = "default"
    #: The route's ``maxRequestImages``: how many images one request carries; past it dsh
    #: replaces the oldest with text placeholders. dsh's default is 50.
    max_request_images: PositiveInt | Literal["default"] = "default"
    #: The pi-ai catalog the route is named after, whose entry for the model sets its wire
    #: format, reasoning levels and limits; ``default`` is a route of Orbit's own, which
    #: pi-ai treats as a plain OpenAI-compatible endpoint.
    catalog: Literal["default", "deepseek"] = "default"

    # --- validation ---

    @field_validator("input")
    @classmethod
    def _input(
        cls, value: tuple[str, ...] | Literal["default"]
    ) -> tuple[str, ...] | Literal["default"]:
        if value != "default" and (not value or len(set(value)) != len(value)):
            raise ValueError("input must name each modality once")
        return value

    @model_validator(mode="after")
    def _threshold_within_window(self) -> DshSettings:
        if isinstance(self.auto_compact_threshold, int) and not (
            isinstance(self.context_window, int)
            and self.auto_compact_threshold <= self.context_window
        ):
            raise ValueError("auto_compact_threshold needs a context_window at least as large")
        return self
