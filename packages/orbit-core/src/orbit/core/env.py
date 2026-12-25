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
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Self

from atif.v2 import ContentPart, ToolDefinition
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from orbit.core.trace import DesktopAction

__all__ = [
    "ActionResult",
    "Observation",
    "PolicyAction",
    "PolicyCall",
    "PolicyCommand",
    "PolicyResult",
    "StepResult",
    "TaskEnv",
    "is_capture",
    "policy_results",
]

_FROZEN = ConfigDict(frozen=True, extra="forbid")


class PolicyCommand(BaseModel):
    """An opt-in command executed as the agent in the same desktop sandbox."""

    model_config = _FROZEN
    type: Literal["tool"] = "tool"
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    arguments: dict[str, JsonValue]


type PolicyAction = DesktopAction | PolicyCommand


def is_capture(action: PolicyAction) -> bool:
    """Captures are observations, never guest input."""
    return action.type in {"screenshot", "zoom"}


class ActionResult(BaseModel):
    """One non-capture action's outcome, in dispatch order."""

    model_config = _FROZEN
    ok: bool
    text: str


@dataclass(frozen=True)
class PolicyCall:
    """A model tool call and the ordered actions it expands to on the desktop."""

    name: str
    id: str | None
    actions: list[PolicyAction]
    arguments: dict[str, JsonValue]
    terminal: str | None = None
    receives_screen: bool = False


@dataclass(frozen=True)
class PolicyResult:
    call: PolicyCall
    ok: bool
    text: str


def policy_results(
    calls: Sequence[PolicyCall], outcomes: Sequence[ActionResult]
) -> Iterator[PolicyResult]:
    """Give the model and the trajectory the same result for each original call."""
    results = iter(outcomes)
    failed = False
    for call in calls:
        batch = [
            next(results, ActionResult(ok=True, text="accepted"))
            for action in call.actions
            if not is_capture(action)
        ]
        if failed:
            yield PolicyResult(
                call, False, "Not executed: an earlier computer action in this turn failed."
            )
            continue
        failed = any(not r.ok for r in batch)
        yield PolicyResult(call, not failed, "\n".join(r.text for r in batch) or "captured")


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

    def record_prompt(self, text: str, tools: list[ToolDefinition]) -> None:
        """Record the rendered instruction and available tools once, before inference."""
        return None

    def prune_images(self, removed: Sequence[int]) -> None:
        """Record which observations left the visual context, indexed from reset."""
        return None

    def compact(
        self,
        replacement: str | None,
        *,
        retained: Sequence[int] = (),
        response_id: str | None = None,
    ) -> None:
        """Record a prefix replacement while keeping the indicated complete turns.

        A provider-internal boundary has no separate summary prompt or inference.
        """
        return None

    @abstractmethod
    async def step(
        self,
        actions: Sequence[PolicyAction],
        *,
        message: str | list[ContentPart] = "",
        response_id: str | None = None,
        calls: Sequence[PolicyCall] = (),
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
