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

from atif.v2 import Action, ContentPart, Step, StepMetrics, ToolDefinition
from PIL import Image

from orbit.core.blob import BlobSink
from orbit.core.context_replay import remove_images, replace_prefix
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
from orbit.core.trajectory import ORBIT, TrajectoryBuilder, content_parts, media_source
from orbit.run.desktop_actions import policy_action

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
        self._head: list[Step] = []
        self._turns: dict[int, Step] = {}
        self._screens: dict[int, int] = {}
        self._last = Observation(step=0)

    @property
    def trajectory_steps(self) -> tuple[Step, ...]:
        return self._trajectory.steps

    async def reset(self, *, screenshot: bool = False) -> Observation:
        if self._closed:
            raise RuntimeError("cannot reset a closed environment")
        await self._release_inputs()
        self._done = False
        self.step_index = 0
        self._head.clear()
        self._turns.clear()
        self._screens.clear()
        self._previous = None
        self._previous_actions = None
        self._stalled = 0
        png = None
        if screenshot:
            png = await self._capture()
            initial = self._trajectory.add(source="system", content=[self._image(png)])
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

    def _image(self, png: bytes) -> ContentPart:
        blob = self._blobs.put(png, media_type="image/png")
        return ContentPart(type="image", source=media_source(blob))

    def record_prompt(self, text: str, tools: list[ToolDefinition]) -> None:
        self._trajectory.record_prompt(text, tools)
        self._head = list(self._trajectory.steps)

    def prune_images(self, removed: Sequence[int]) -> None:
        ids = [self._screens.pop(index) for index in removed]
        # Only the initial frame occupies a step of its own.
        self._head = [s for s in self._head if s.step_id not in ids]
        for change in remove_images(ids):
            self._trajectory.add(source="system", compaction=change)

    def compact(
        self,
        replacement: str | None,
        *,
        retained: Sequence[int] = (),
        response_id: str | None = None,
    ) -> None:
        # The current header can be newer than the turns after it. Replace its
        # range last, leaving every retained turn in place under its original ID.
        kept = {n: self._turns[n] for n in retained}
        prefix = [*self._head, *(s for n, s in self._turns.items() if n not in kept)]
        *drops, change = replace_prefix(prefix, replacement)
        for drop in drops:
            self._trajectory.add(source="system", compaction=drop)
        header = self._trajectory.add(
            source="system",
            compaction=change.model_copy(update={"trigger": "limit"}),
            event_ids=[response_id] if response_id else [],
            metrics=StepMetrics(response_id=response_id) if response_id else None,
        )
        self._head = [header]
        self._turns = kept
        self._screens = {n: sid for n, sid in self._screens.items() if n in kept}

    async def step(
        self,
        actions: Sequence[PolicyAction],
        *,
        message: str | list[ContentPart] = "",
        response_id: str | None = None,
        calls: Sequence[PolicyCall] = (),
        screenshot: bool = False,
    ) -> StepResult:
        if self._closed or self._done:
            raise RuntimeError("cannot step a finished environment")
        # An empty batch is how an agent says it is finished. It is answering the
        # observation it was just given, so that is what the terminal result carries.
        event_ids = [response_id] if response_id else []
        if calls and [action for call in calls for action in call.actions] != list(actions):
            raise AgentError("policy tool calls do not match the dispatched actions")
        if not actions:
            if calls:
                self._record_calls(calls, [], None, message, event_ids)
            elif message or event_ids:
                self._trajectory.add(source="agent", content=message, event_ids=event_ids)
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
                turn = self._record_calls(
                    calls, results, png, message, event_ids, screenshot=screenshot
                )
                self._turns[self.step_index + 1] = turn
                if png is not None:
                    self._screens[self.step_index + 1] = turn.step_id
            else:
                self._record(
                    actions, results, png, message=message, event_ids=event_ids, automatic=automatic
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
        message: str | list[ContentPart],
        event_ids: list[str],
        *,
        screenshot: bool = False,
    ) -> Step:
        """Retain one call per model output, even when it dispatched multiple inputs."""
        tools = []
        batch = next(self._batches)
        screen = next((call for call in calls if call.receives_screen), calls[-1])
        for i, result in enumerate(policy_results(calls, outcomes)):
            call = result.call
            output = [] if call.terminal else content_parts(result.text)
            errored = None if call.terminal else not result.ok
            if call is screen and not call.terminal:
                if png is not None:
                    if call.receives_screen and result.ok:
                        # Native Responses computer results contain only the image.
                        output.clear()
                    output.append(self._image(png))
                elif is_capture(call.actions[-1]):
                    errored = True
                    output = content_parts("capture interrupted")
                elif screenshot:
                    output.extend(content_parts("capture interrupted"))
            tools.append(
                Action(
                    type="tool",
                    action_id=call.id or f"policy-{batch}-{i + 1}",
                    name=call.name,
                    arguments=call.arguments,
                    canonical=policy_action(call.actions, call.terminal),
                    output=output,
                    errored=errored,
                )
            )
        return self._trajectory.add(
            source="agent", content=message, event_ids=event_ids, actions=tools
        )

    def _record(
        self,
        actions: Sequence[PolicyAction],
        outcomes: list[ActionResult],
        png: bytes | None,
        *,
        automatic: bool,
        message: str | list[ContentPart],
        event_ids: list[str],
    ) -> Step:
        # A policy without model calls sends individual actions directly.
        batch = next(self._batches)
        calls = []
        for index, action in enumerate(actions):
            output = []
            if is_capture(action):
                skipped = action.type == "zoom" and any(not r.ok for r in outcomes)
                errored = png is None or skipped
                if errored:
                    output = content_parts(
                        "skipped after earlier failure" if skipped else "capture interrupted"
                    )
                if png is not None:
                    output.append(self._image(png))
            else:
                errored = not outcomes[index].ok
                output = content_parts(outcomes[index].text)
            if isinstance(action, PolicyCommand):
                name, args = f"orbit__{action.name}", action.arguments
            else:
                name = f"orbit__desktop__{action.type}"
                args = action.model_dump(mode="json", exclude_none=True)
            calls.append(
                Action(
                    action_id=f"policy-{batch}-{index + 1}",
                    type="tool",
                    name=name,
                    arguments=args,
                    canonical=policy_action([action]),
                    errored=errored,
                    output=output,
                    extensions={ORBIT: {"automatic": True}}
                    if automatic and is_capture(action)
                    else None,
                )
            )
        return self._trajectory.add(
            source="agent", content=message, event_ids=event_ids, actions=calls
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
