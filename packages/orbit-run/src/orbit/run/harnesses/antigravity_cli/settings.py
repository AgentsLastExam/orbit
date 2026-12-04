"""Validated settings for the native CLI."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

PositiveInt = Annotated[int, Field(gt=0, strict=True)]


class AntigravityCliSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    #: agy's ``--effort``, which agy and the model check; ``default`` omits it.
    effort: str = "high"
    #: ``AGY_CLI_AUTO_COMPACT_OVERRIDE``.
    auto_compact_threshold: PositiveInt | Literal["default"] = "default"
    #: ``AGY_CLI_MODEL_MAX_OUTPUT_TOKENS``, which agy applies only to a model outside its
    #: catalog.
    max_output_tokens: PositiveInt | Literal["default"] = "default"
