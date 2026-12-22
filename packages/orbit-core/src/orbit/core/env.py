"""The stepwise view of a sandbox.

A ``TaskEnv`` is what a step-driven agent is handed: reset it, then step it with actions
until it reports the episode over. The shape is deliberately the one the surrounding
ecosystem already speaks — gymnasium, cua-lite and verifiers all look like this — so an
agent written against any of them plugs in without an adapter.

**The agent drives, and the framework still witnesses everything.** Those are not in
tension: the guarantee comes from the environment being ours, not from who calls whom.
Every ``reset`` and ``step`` passes through our code, so every observation and every
action is recorded whatever is driving. The earlier design had the framework call
``decide(observation)`` instead, and it bought nothing — the recording happened in the
same place either way, while every agent that wanted to drive needed a queue-based
inversion to be adapted.

The environment enforces the step ceiling and any explicitly configured stall limit.

This is not gymnasium's five-tuple. Our reward comes from the verify stage, after the
agent phase ends, so a per-step reward would be a field that is always zero; a shape that
lies for the sake of familiarity is worse than one that needs an adapter. ``reward``
exists and stays ``None`` until something genuinely produces per-step rewards.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from orbit.core.trace import DesktopAction

__all__ = [
    "ActionResult",
    "Handoff",
    "ModelInput",
    "Observation",
    "PolicyAction",
    "PolicyCommand",
    "StepResult",
    "TaskEnv",
]

_FROZEN = ConfigDict(frozen=True, extra="forbid")


class PolicyCommand(BaseModel):
    """An opt-in command executed as the agent in the same desktop sandbox."""

    model_config = _FROZEN
    type: Literal["tool"] = "tool"
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    arguments: dict[str, JsonValue]


type PolicyAction = DesktopAction | PolicyCommand


class ActionResult(BaseModel):
    """One non-capture action's outcome, in dispatch order."""

    model_config = _FROZEN
    ok: bool
    text: str


class Handoff(BaseModel):
    model_config = _FROZEN
    response_id: str | None
    prompt_version: str
    kept_turns: int = Field(ge=1)
    summary: str
    frames: tuple[int, ...]


class ModelInput(BaseModel):
    """Which observations reached a policy decision, indexed from reset at zero."""

    model_config = _FROZEN
    frames: tuple[int, ...]
    image_format: Literal["png", "webp"]
    action_space: str
    compaction: Handoff | None = None
    compaction_mode: Literal["native", "orbit"] | None = None
    native_compacted: bool = False
    """Whether a provider compaction replaced earlier history during this decision."""
    native_summary: str | None = None
    """The provider's summary text when available. Opaque state stays with the response."""


class Observation(BaseModel):
    """The observed screen and ordered results of the preceding non-capture actions."""

    model_config = _FROZEN

    step: int = Field(ge=0)
    screenshot_png: bytes | None = None
    text: str | None = None
    instruction: str | None = Field(
        default=None, description="Present on the first observation only"
    )
    results: tuple[ActionResult, ...] = ()
    extras: dict[str, Any] = Field(default_factory=dict)


class StepResult(BaseModel):
    """What one step produced."""

    model_config = _FROZEN

    observation: Observation
    terminated: bool = False
    """A natural end: the agent said it was finished."""

    truncated: bool = False
    """A limit ended it — the step ceiling, or no progress for several rounds."""

    reward: float | None = Field(
        default=None,
        description="Reserved. Scoring happens in the verify stage, after this phase.",
    )
    info: dict[str, Any] = Field(default_factory=dict)

    @property
    def done(self) -> bool:
        return self.terminated or self.truncated


class TaskEnv(ABC):
    """A sandbox, presented one step at a time."""

    @abstractmethod
    async def reset(self, *, screenshot: bool = False) -> Observation:
        """Begin with the instruction and, if requested, a frame outside the step budget."""

    @abstractmethod
    async def step(
        self,
        actions: Sequence[PolicyAction],
        *,
        message: str = "",
        response_id: str | None = None,
        model_input: ModelInput | None = None,
        screenshot: bool = False,
    ) -> StepResult:
        """Dispatch a batch of actions and return what followed.

        A batch rather than one action, because that is how agents decide: "click here,
        then type this" is a single thought. An empty batch means the agent considers
        the task finished and yields a terminated result. The public message and provider
        response ID belong to this decision. Request a post-action frame with screenshot
        when the protocol supplies one automatically.
        """

    async def close(self) -> None:
        """Release per-episode state. Idempotent."""
        return None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()
