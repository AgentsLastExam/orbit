"""Validated settings for the native CLI."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class AntigravityCliSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    #: agy's ``--effort``, which agy and the model check; ``default`` omits it.
    effort: str = "high"
