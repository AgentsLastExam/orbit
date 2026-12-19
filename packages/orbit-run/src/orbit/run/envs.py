"""The sandbox, presented as a stepwise environment.

This is the single place a step-driven agent touches a sandbox, which is what makes the
framework's guarantees hold no matter what is driving. Every observation is captured
here and written to the trace here; every action is recorded here before it is
dispatched. An agent cannot report a step it did not take, or take one it did not
report, because it never touches the sandbox directly.

The two guards live here for the same reason. A step past the ceiling, or one that makes
no difference several rounds running, is refused by the environment — so an agent that has
never heard of our limits is bound by them anyway.

Capture only on request. Mark frames a policy automatically supplies separately from
screenshots the model chose to request.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from hashlib import sha256
from itertools import count

from orbit.core.blob import BlobSink
from orbit.core.env import Observation, StepResult, TaskEnv
from orbit.core.trace import DesktopAction
from orbit.core.trajectory import (
    AtifContentPart,
    AtifImageSource,
    AtifObservation,
    AtifObservationResult,
    AtifStep,
    AtifToolCall,
    TrajectoryBuilder,
)

__all__ = ["DEFAULT_MAX_STEPS", "DEFAULT_STALL_LIMIT", "SandboxEnv"]

DEFAULT_MAX_STEPS = 100

#: Rounds without a difference that count as no progress. Two could be a slow redraw.
DEFAULT_STALL_LIMIT = 3


class SandboxEnv(TaskEnv):
    """A live sandbox behind the stepwise contract."""

    def __init__(
        self,
        sandbox: object,
        *,
        instruction: str,
        trajectory: TrajectoryBuilder,
        blobs: BlobSink,
        max_steps: int = DEFAULT_MAX_STEPS,
        stall_limit: int = DEFAULT_STALL_LIMIT,
    ) -> None:
        self._sandbox = sandbox
        self._instruction = instruction
        self._trajectory = trajectory
        self._blobs = blobs
        self.max_steps = max_steps
        self.stall_limit = stall_limit

        self.step_index = 0
        self._previous: str | None = None
        self._previous_actions: str | None = None
        self._stalled = 0
        self._closed = False
        self._done = False
        self._batches = count(1)
        self._last = Observation(step=0)

    @property
    def trajectory_steps(self) -> tuple[AtifStep, ...]:
        return self._trajectory.steps

    async def reset(self, *, screenshot: bool = False) -> Observation:
        if self._closed:
            raise RuntimeError("cannot reset a closed environment")
        self._done = False
        self.step_index = 0
        self._previous = None
        self._previous_actions = None
        self._stalled = 0
        png = None
        if screenshot:
            png = await self._sandbox.screenshot()  # type: ignore[attr-defined]
            self._record([DesktopAction(type="screenshot")], 0, png, automatic=True, initial=True)
        self._last = Observation(step=0, instruction=self._instruction, screenshot_png=png)
        return self._last

    async def step(
        self,
        actions: Sequence[DesktopAction],
        *,
        message: str = "",
        response_id: str | None = None,
        screenshot: bool = False,
    ) -> StepResult:
        if self._closed or self._done:
            raise RuntimeError("cannot step a finished environment")
        # An empty batch is how an agent says it is finished. It is answering the
        # observation it was just given, so that is what the terminal result carries.
        extra = {"orbit": {"native_event_ids": [response_id]}} if response_id else None
        if not actions:
            if message or extra:
                self._trajectory.add(source="agent", message=message, extra=extra)
            self._done = True
            return StepResult(
                observation=self._last,
                terminated=True,
                info={"reason": "the agent returned no actions"},
            )

        # `screenshot` is served here rather than dispatched: it asks the environment for
        # an observation, it does not do anything to the desktop. Sending it onward would
        # reach a guest that has no such action and record it as rejected.
        dispatched = [action for action in actions if action.type != "screenshot"]
        automatic = screenshot and len(dispatched) == len(actions)
        if automatic:
            actions = [*actions, DesktopAction(type="screenshot")]

        applied = (
            await self._sandbox.inject_input(dispatched)  # type: ignore[attr-defined]
            if dispatched
            else 0
        )
        png = None
        try:
            # Input acknowledgement can precede the window's redraw. Give it a frame
            # before returning an automatic observation to the next model call.
            if screenshot and dispatched and dispatched[-1].type != "wait":
                await asyncio.sleep(0.3)
            if len(dispatched) < len(actions):
                png = await self._sandbox.screenshot()  # type: ignore[attr-defined]
        finally:
            self._record(actions, applied, png, message=message, extra=extra, automatic=automatic)

        self.step_index += 1
        observation = Observation(step=self.step_index, screenshot_png=png)
        self._last = observation
        self._note_progress(actions, observation)
        info: dict[str, int | str] = {"applied": applied}
        if self.step_index >= self.max_steps:
            info["reason"] = f"reached the {self.max_steps}-step ceiling"
        elif self._stalled >= self.stall_limit:
            info["reason"] = f"no progress for {self.stall_limit} consecutive steps"
        self._done = "reason" in info
        return StepResult(observation=observation, truncated=self._done, info=info)

    def _record(
        self,
        actions: Sequence[DesktopAction],
        applied: int,
        png: bytes | None,
        *,
        automatic: bool,
        initial: bool = False,
        message: str = "",
        extra: dict | None = None,
    ) -> None:
        index = 0
        calls: list[AtifToolCall] = []
        results: list[AtifObservationResult] = []
        screenshot_ref = None
        if png is not None:
            screenshot_ref = self._blobs.put(png, media_type="image/png")
        # Reset restarts the step budget, but the trajectory still contains earlier calls.
        batch = next(self._batches)
        for action in actions:
            call_id = f"policy-{batch}-{len(calls) + 1}"
            if action.type == "screenshot":
                accepted = png is not None
                rejection = None if accepted else "capture interrupted"
            else:
                accepted = index < applied
                rejection = None if accepted else "not dispatched by the guest"
                index += 1
            calls.append(
                AtifToolCall(
                    tool_call_id=call_id,
                    function_name=f"orbit__desktop__{action.type}",
                    arguments=action.model_dump(mode="json", exclude_none=True),
                    extra={
                        "orbit": {
                            "normalized_action": action.model_dump(mode="json", exclude_none=True),
                            "accepted": accepted,
                            **(
                                {"automatic": True}
                                if automatic and action.type == "screenshot"
                                else {}
                            ),
                            **({"rejection": rejection} if rejection else {}),
                        }
                    },
                )
            )
            if action.type == "screenshot" and screenshot_ref is not None:
                content: str | list[AtifContentPart] = [
                    AtifContentPart(
                        type="image",
                        source=AtifImageSource(media_type="image/png", path=screenshot_ref.path),
                    )
                ]
            else:
                content = "accepted" if accepted else rejection or "not dispatched"
            results.append(AtifObservationResult(source_call_id=call_id, content=content))

        self._trajectory.add(
            source="agent",
            message=message,
            extra=extra,
            llm_call_count=0 if initial else None,
            tool_calls=calls,
            observation=AtifObservation(results=results),
        )

    async def close(self) -> None:
        self._closed = True

    # --- internals ---

    def _note_progress(self, actions: Sequence[DesktopAction], observation: Observation) -> None:
        """Decide whether this step changed anything, without assuming a screenshot.

        The screen is the better signal and wins whenever there is one: an agent may
        repeat an identical action deliberately — scrolling down, clicking through pages —
        and as long as the screen keeps changing it is making progress. Judging such a run
        by its actions would cut it off for doing exactly the right thing.

        Only when the agent did not look is there nothing else to go on, and then a batch
        identical to the last counts as no progress. That covers the case the screen signal
        cannot see at all: an agent looping without ever opening its eyes.

        Either signal differing resets the count. A stall is a run of sameness, not a tally.
        """
        signature = repr([action.model_dump(mode="json") for action in actions])
        previous_actions, self._previous_actions = self._previous_actions, signature

        if observation.screenshot_png is not None:
            digest = sha256(observation.screenshot_png).hexdigest()
            previous, self._previous = self._previous, digest
            stalled = previous is not None and digest == previous
        else:
            stalled = signature == previous_actions

        self._stalled = self._stalled + 1 if stalled else 0
