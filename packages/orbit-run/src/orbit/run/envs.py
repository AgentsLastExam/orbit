"""The stepwise environment witnesses sandbox input, commands and screenshots.

The environment records partial batches on interruption. Automatic captures and
model-requested screenshots are distinguished in the trajectory.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from hashlib import sha256
from io import BytesIO
from itertools import count

from PIL import Image

from orbit.core.blob import BlobSink
from orbit.core.env import (
    ActionResult,
    Observation,
    PolicyAction,
    PolicyCall,
    PolicyCommand,
    StepResult,
    TaskEnv,
    is_capture,
    policy_results,
)
from orbit.core.errors import AgentError
from orbit.core.sandbox import ExecResult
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

#: Zero disables stall detection. A static screen can be a valid observation.
DEFAULT_STALL_LIMIT = 0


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
        screenshot_size: Callable[[int, int], tuple[int, int]] | None = None,
        execute: Callable[[PolicyCommand], Awaitable[ExecResult]] | None = None,
    ) -> None:
        self._sandbox = sandbox
        self._execute = execute
        self._screenshot_size = screenshot_size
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
        self._held_input = False
        self._done = False
        self._batches = count(1)
        # Observation numbers are local to the policy. Persist only ATIF step IDs.
        self._turns: dict[int, AtifStep] = {}
        self._screens: dict[int, int] = {}
        self._last = Observation(step=0)

    @property
    def trajectory_steps(self) -> tuple[AtifStep, ...]:
        return self._trajectory.steps

    async def reset(self, *, screenshot: bool = False) -> Observation:
        if self._closed:
            raise RuntimeError("cannot reset a closed environment")
        await self._release_inputs()
        self._done = False
        self.step_index = 0
        self._turns.clear()
        self._screens.clear()
        self._previous = None
        self._previous_actions = None
        self._stalled = 0
        png = None
        if screenshot:
            png = await self._capture()
            initial = self._record(
                [DesktopAction(type="screenshot")], [], png, automatic=True, llm_calls=0
            )
            self._screens[0] = initial.step_id
        self._last = Observation(step=0, instruction=self._instruction, screenshot_png=png)
        return self._last

    async def _capture(self, zoom: DesktopAction | None = None) -> bytes:
        png = await self._sandbox.screenshot()  # type: ignore[attr-defined]
        if zoom is None and self._screenshot_size is None:
            return png
        return await asyncio.to_thread(self._render, png, zoom)

    def _render(self, png: bytes, zoom: DesktopAction | None) -> bytes:
        # Crop a fresh native capture before fitting it to the model's full-frame bounds.
        with Image.open(BytesIO(png), formats=["PNG"]) as image:
            w, h = image.size
            bounds = self._screenshot_size(w, h) if self._screenshot_size else image.size
            if zoom is not None:
                assert zoom.coordinate and zoom.to
                x, y = zoom.coordinate
                right, bottom = zoom.to
                left = min(w - 1, round(x * w / 1000))
                top = min(h - 1, round(y * h / 1000))
                box = (
                    left,
                    top,
                    max(left + 1, round(right * w / 1000)),
                    max(top + 1, round(bottom * h / 1000)),
                )
                image = image.crop(box)
                scale = min(bounds[0] / image.width, bounds[1] / image.height)
                bounds = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
            elif bounds == image.size:
                return png
            out = BytesIO()
            image.resize(bounds, Image.Resampling.LANCZOS).save(out, "PNG")
            return out.getvalue()

    def record_prompt(self, text: str, tools: list[dict]) -> None:
        self._trajectory.record_prompt(text, tools)

    def prune_images(self, removed: Sequence[int]) -> None:
        ids = [self._screens.pop(index) for index in removed]
        self._trajectory.add(
            source="system",
            message="Removed older screenshots from context.",
            llm_call_count=0,
            extra={
                "context_management": {"type": "pruning", "boundary": "truncate"},
                "orbit": {"removed_image_steps": ids},
            },
        )

    def compact(
        self,
        replacement: str | None,
        *,
        retained: Sequence[int] = (),
        response_id: str | None = None,
        prompt_version: str | None = None,
    ) -> None:
        # ATIF replace discards the *entire* prefix. Replay only retained turns,
        # with no inference metrics, call links or previously evicted images.
        native = prompt_version is None
        details: dict = {"native": True} if native else {"prompt_version": prompt_version}
        if response_id:
            details["native_event_ids"] = [response_id]
        if replacement is None:
            details["opaque"] = True
        self._trajectory.add(
            source="system",
            message="Provider compacted context within the preceding response."
            if native
            else "Compacted context.",
            llm_call_count=0 if native else 1,
            observation=AtifObservation(results=[AtifObservationResult(content=replacement)])
            if replacement is not None
            else None,
            extra={
                "context_management": {"type": "compaction", "boundary": "replace"},
                "orbit": details,
            },
        )
        self._turns = {n: self._turns[n] for n in retained}
        self._screens = {n: sid for n, sid in self._screens.items() if n in self._turns}
        for n, turn in self._turns.items():
            assert turn.observation is not None
            results = []
            for result in turn.observation.results:
                content = result.content
                if n not in self._screens and isinstance(content, list):
                    content = [part for part in content if part.type != "image"]
                results.append(
                    AtifObservationResult(source_call_id=result.source_call_id, content=content)
                )
            copy = self._trajectory.add(
                source="agent",
                message=turn.message,
                is_copied_context=True,
                llm_call_count=0,
                tool_calls=[
                    call.model_copy(update={"extra": {"orbit": {"accepted": False}}})
                    if (call.extra or {}).get("orbit", {}).get("accepted") is False
                    else call.model_copy(update={"extra": None})
                    for call in turn.tool_calls or ()
                ],
                observation=AtifObservation(results=results),
            )
            if n in self._screens:
                self._screens[n] = copy.step_id

    async def step(
        self,
        actions: Sequence[PolicyAction],
        *,
        message: str = "",
        response_id: str | None = None,
        calls: Sequence[PolicyCall] = (),
        screenshot: bool = False,
    ) -> StepResult:
        if self._closed or self._done:
            raise RuntimeError("cannot step a finished environment")
        # An empty batch is how an agent says it is finished. It is answering the
        # observation it was just given, so that is what the terminal result carries.
        details: dict = {}
        if response_id:
            details["native_event_ids"] = [response_id]
        if calls and [action for call in calls for action in call.actions] != list(actions):
            raise AgentError("policy tool calls do not match the dispatched actions")
        extra = {"orbit": details} if details else None
        if not actions:
            if calls:
                self._record_calls(calls, [], None, message, extra)
            elif message or extra:
                self._trajectory.add(
                    source="agent",
                    message=message,
                    extra=extra,
                    llm_call_count=1
                    if response_id or self._trajectory.agent.tool_definitions
                    else None,
                )
            self._done = True
            return StepResult(
                observation=self._last,
                terminated=True,
                info={"reason": "the agent returned no actions"},
            )

        if any(is_capture(action) for action in actions[:-1]):
            raise AgentError("only the final screen of a batch is observable")
        dispatched = [action for action in actions if not is_capture(action)]
        automatic = screenshot and len(dispatched) == len(actions)
        if automatic:
            actions = [*actions, DesktopAction(type="screenshot")]

        if not self._execute and any(isinstance(a, PolicyCommand) for a in dispatched):
            raise AgentError("commands are disabled for this policy")
        results: list[ActionResult] = []
        png = None
        try:
            # Flush adjacent desktop actions together. A command is an ordering barrier.
            while len(results) < len(dispatched):
                current = dispatched[len(results)]
                if current.type == "cursor_position":
                    assert isinstance(current, DesktopAction)
                    x, y = await self._sandbox.cursor_position()  # type: ignore[attr-defined]
                    if current.cursor_size:
                        width, height = current.cursor_size
                        x = min(width - 1, round(x * width / 1000))
                        y = min(height - 1, round(y * height / 1000))
                    results.append(ActionResult(ok=True, text=f"[{round(x)}, {round(y)}]"))
                elif isinstance(current, PolicyCommand):
                    assert self._execute is not None
                    result = await self._execute(current)
                    text = f"exit={result.exit_code}" + (" timed out" if result.timed_out else "")
                    for label, data in (("stdout", result.stdout), ("stderr", result.stderr)):
                        if data:
                            text += f"\n{label}: {data[:8192]}"
                    if result.truncated or max(len(result.stdout), len(result.stderr)) > 8192:
                        text += "\n[truncated]"
                    results.append(ActionResult(ok=result.ok, text=text))
                    if not result.ok:
                        break
                else:
                    group: list[DesktopAction] = []
                    for item in dispatched[len(results) :]:
                        if isinstance(item, PolicyCommand) or item.type == "cursor_position":
                            break
                        group.append(item)
                    if any(a.type in {"key_down", "mouse_down"} for a in group):
                        self._held_input = True
                    count_applied = await self._sandbox.inject_input(group)  # type: ignore[attr-defined]
                    if not 0 <= count_applied <= len(group):
                        raise AgentError("invalid guest input acknowledgment")
                    results.extend(
                        ActionResult(ok=True, text="accepted") for _ in range(count_applied)
                    )
                    if count_applied < len(group):
                        results.append(ActionResult(ok=False, text="not dispatched by the guest"))
                        break
            if len(dispatched) < len(actions):
                last = actions[-1]
                zoom = last if isinstance(last, DesktopAction) and last.type == "zoom" else None
                png = await self._capture(zoom if all(r.ok for r in results) else None)
        finally:
            while len(results) < len(dispatched):
                skipped = bool(results and not results[-1].ok)
                results.append(
                    ActionResult(
                        ok=False,
                        text="skipped after earlier failure" if skipped else "dispatch interrupted",
                    )
                )
            if calls:
                turn = self._record_calls(calls, results, png, message, extra)
                self._turns[self.step_index + 1] = turn
                if png is not None:
                    self._screens[self.step_index + 1] = turn.step_id
            else:
                self._record(
                    actions, results, png, message=message, extra=extra, automatic=automatic
                )

        applied = sum(r.ok for r in results)
        self.step_index += 1
        observation = Observation(step=self.step_index, screenshot_png=png, results=tuple(results))
        self._last = observation
        if self.stall_limit:
            self._note_progress(actions, observation)
        info: dict[str, int | str] = {"applied": applied}
        if self.step_index >= self.max_steps:
            info["reason"] = f"reached the {self.max_steps}-step ceiling"
        elif self.stall_limit and self._stalled >= self.stall_limit:
            info["reason"] = f"no progress for {self.stall_limit} consecutive steps"
        self._done = "reason" in info
        return StepResult(observation=observation, truncated=self._done, info=info)

    def _record_calls(
        self,
        calls: Sequence[PolicyCall],
        outcomes: Sequence[ActionResult],
        png: bytes | None,
        message: str,
        extra: dict | None,
    ) -> AtifStep:
        """Retain one call per model output, even when it dispatched multiple inputs."""
        tools = []
        results = []
        batch = next(self._batches)
        screen = next((call for call in calls if call.receives_screen), calls[-1])
        for i, result in enumerate(policy_results(calls, outcomes)):
            call = result.call
            ident = call.id or f"policy-{batch}-{i + 1}"
            normalized = [a.model_dump(mode="json", exclude_none=True) for a in call.actions]
            details: dict = {}
            if len(normalized) == 1 and isinstance(call.actions[0], DesktopAction):
                details["normalized_action"] = normalized[0]
            elif len(normalized) > 1:
                details["normalized_actions"] = normalized
            interrupted = call is screen and png is None and not call.terminal
            if not call.terminal:
                details["accepted"] = result.ok and not (
                    interrupted and is_capture(call.actions[-1])
                )
            tools.append(
                AtifToolCall(
                    tool_call_id=ident,
                    function_name=call.name,
                    arguments=call.arguments,
                    extra={"orbit": details} if details else None,
                )
            )
            if call.terminal:
                continue
            content: str | list[AtifContentPart] = result.text
            if call is screen:
                if png is not None:
                    ref = self._blobs.put(png, media_type="image/png")
                    content = [
                        AtifContentPart(type="text", text=result.text),
                        AtifContentPart(
                            type="image",
                            source=AtifImageSource(media_type="image/png", path=ref.path),
                        ),
                    ]
                else:
                    content = (
                        "capture interrupted"
                        if content == "captured"
                        else content + "\ncapture interrupted"
                    )
            results.append(AtifObservationResult(source_call_id=ident, content=content))
        return self._trajectory.add(
            source="agent",
            message=message,
            extra=extra,
            llm_call_count=1,
            tool_calls=tools,
            observation=AtifObservation(results=results) if results else None,
        )

    def _record(
        self,
        actions: Sequence[PolicyAction],
        outcomes: list[ActionResult],
        png: bytes | None,
        *,
        automatic: bool,
        llm_calls: int | None = None,
        message: str = "",
        extra: dict | None = None,
    ) -> AtifStep:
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
            if is_capture(action):
                skipped = action.type == "zoom" and any(not r.ok for r in outcomes)
                accepted = png is not None and not skipped
                rejection = None
                if not accepted:
                    rejection = (
                        "skipped after earlier failure" if skipped else "capture interrupted"
                    )
            else:
                accepted = outcomes[index].ok
                rejection = None if accepted else outcomes[index].text
                index += 1
            calls.append(
                AtifToolCall(
                    tool_call_id=call_id,
                    function_name=f"orbit__{action.name}"
                    if isinstance(action, PolicyCommand)
                    else f"orbit__desktop__{action.type}",
                    arguments=action.arguments
                    if isinstance(action, PolicyCommand)
                    else action.model_dump(mode="json", exclude_none=True),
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
            if is_capture(action) and screenshot_ref is not None:
                content: str | list[AtifContentPart] = [
                    AtifContentPart(
                        type="image",
                        source=AtifImageSource(media_type="image/png", path=screenshot_ref.path),
                    )
                ]
            elif isinstance(action, PolicyCommand) or action.type == "cursor_position":
                content = outcomes[index - 1].text
            else:
                content = "accepted" if accepted else rejection or "not dispatched"
            results.append(AtifObservationResult(source_call_id=call_id, content=content))

        return self._trajectory.add(
            source="agent",
            message=message,
            extra=extra,
            llm_call_count=llm_calls,
            tool_calls=calls,
            observation=AtifObservation(results=results),
        )

    async def _release_inputs(self) -> None:
        if self._held_input:
            await self._sandbox.inject_input([{"type": "release_inputs"}])  # type: ignore[attr-defined]
            self._held_input = False

    async def close(self) -> None:
        self._closed = True
        await self._release_inputs()

    # --- internals ---

    def _note_progress(self, actions: Sequence[PolicyAction], observation: Observation) -> None:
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
