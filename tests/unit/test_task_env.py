"""The stepwise contract, and the guards that live inside it.

The property worth protecting: an agent drives, but it cannot take a step the framework
did not see, and it cannot exceed a limit by ignoring one — because the environment is
the only thing that touches the sandbox and the only thing that counts.

A fake sandbox stands in for a real one, so these need no container.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from orbit.core.env import Observation, StepResult
from orbit.core.harness import HarnessSession, StepwisePolicy
from orbit.core.trace import DesktopAction
from orbit.core.trajectory import AtifAgent, TrajectoryBuilder
from orbit.run.envs import SandboxEnv
from orbit.run.recording import BlobStore

pytestmark = pytest.mark.unit

CLICK = [DesktopAction(type="click", coordinate=(10, 20))]
SHOOT = DesktopAction(type="screenshot")
#: A click and a look, which is what a step that wants to see the result looks like.
CLICK_AND_LOOK = [*CLICK, SHOOT]


def session() -> HarnessSession:
    return HarnessSession(episode_id="e", token="t", gateway_url="http://gw", model="m")


class FakeSandbox:
    """Returns a different screen each step unless told to freeze."""

    def __init__(self, *, frozen: bool = False, accept: int | None = None) -> None:
        self.frozen = frozen
        self.accept = accept
        self.dispatched: list[list[DesktopAction]] = []
        self._frame = 0

    async def screenshot(self) -> bytes:
        if not self.frozen:
            self._frame += 1
        return f"frame-{self._frame}".encode()

    async def inject_input(self, actions: list[DesktopAction]) -> int:
        self.dispatched.append(list(actions))
        return len(actions) if self.accept is None else self.accept


def make_env(tmp_path: Path, sandbox: FakeSandbox, **kwargs: object) -> SandboxEnv:
    return SandboxEnv(
        sandbox,
        instruction="do the thing",
        trajectory=TrajectoryBuilder(
            agent=AtifAgent(name="test-policy", version="1"),
            trajectory_id="trajectory-e",
        ),
        blobs=BlobStore(tmp_path),
        **kwargs,  # type: ignore[arg-type]
    )


class TestStepping:
    @pytest.mark.asyncio
    async def test_reset_carries_the_instruction_and_no_picture(self, tmp_path: Path) -> None:
        """An agent that wants to see the screen asks, on this step like any other."""
        env = make_env(tmp_path, FakeSandbox())
        first = await env.reset()
        assert first.instruction == "do the thing"
        assert first.screenshot_png is None

        following = await env.step(CLICK)
        assert following.observation.instruction is None

    @pytest.mark.asyncio
    async def test_a_screenshot_arrives_only_when_asked_for(self, tmp_path: Path) -> None:
        env = make_env(tmp_path, FakeSandbox())
        await env.reset()

        assert (await env.step(CLICK)).observation.screenshot_png is None
        assert (await env.step([SHOOT])).observation.screenshot_png is not None

    @pytest.mark.asyncio
    async def test_asking_for_a_screenshot_touches_nothing(self, tmp_path: Path) -> None:
        """It is a request to the environment, not something done to the desktop."""
        sandbox = FakeSandbox()
        env = make_env(tmp_path, sandbox)
        await env.reset()

        await env.step([SHOOT])
        assert sandbox.dispatched == []

    @pytest.mark.asyncio
    async def test_a_batch_is_dispatched_as_one(self, tmp_path: Path) -> None:
        """ "Click here, then type this" is a single decision, not two steps."""
        sandbox = FakeSandbox()
        env = make_env(tmp_path, sandbox)
        await env.reset()

        batch = [
            DesktopAction(type="click", coordinate=(1, 2)),
            DesktopAction(type="type", text="hello"),
        ]
        result = await env.step(batch)

        assert sandbox.dispatched == [batch]
        assert not result.done
        assert env.step_index == 1

    @pytest.mark.asyncio
    async def test_an_empty_batch_ends_the_episode(self, tmp_path: Path) -> None:
        env = make_env(tmp_path, FakeSandbox())
        await env.reset()

        result = await env.step([])
        assert result.terminated and not result.truncated
        assert result.done

    @pytest.mark.asyncio
    async def test_scoring_is_not_this_phase_s_business(self, tmp_path: Path) -> None:
        """Reward comes from the verify stage; a per-step number would be a lie."""
        env = make_env(tmp_path, FakeSandbox())
        await env.reset()
        assert (await env.step(CLICK)).reward is None


class TestGuards:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("stop", ["empty", "ceiling", "stall", "close"])
    async def test_finished_environment_rejects_input(self, tmp_path: Path, stop: str) -> None:
        sandbox = FakeSandbox()
        env = make_env(tmp_path, sandbox, max_steps=1 if stop == "ceiling" else 5, stall_limit=1)
        await env.reset()
        await env.step(CLICK)
        if stop == "empty":
            await env.step([])
        elif stop == "stall":
            await env.step(CLICK)
        elif stop == "close":
            await env.close()
            with pytest.raises(RuntimeError, match="closed"):
                await env.reset()
        before = len(sandbox.dispatched)
        with pytest.raises(RuntimeError, match="finished"):
            await env.step(CLICK)
        assert len(sandbox.dispatched) == before

    @pytest.mark.asyncio
    async def test_reset_preserves_unique_call_ids(self, tmp_path: Path) -> None:
        env = make_env(tmp_path, FakeSandbox(), max_steps=1)
        for _ in range(2):
            await env.reset()
            assert (await env.step(CLICK_AND_LOOK)).truncated
        calls = [call for step in env.trajectory_steps for call in step.tool_calls or ()]
        assert len({call.tool_call_id for call in calls}) == 4

    @pytest.mark.asyncio
    async def test_the_step_ceiling_truncates(self, tmp_path: Path) -> None:
        env = make_env(tmp_path, FakeSandbox(), max_steps=2)
        await env.reset()

        assert not (await env.step(CLICK)).done
        result = await env.step(CLICK)
        assert result.truncated and not result.terminated
        assert "2-step ceiling" in result.info["reason"]

    @pytest.mark.asyncio
    async def test_an_unchanging_screen_truncates(self, tmp_path: Path) -> None:
        """Acting while nothing changes is no progress, not patience.

        Judged over the screens the agent chose to look at, since those are the only ones
        that exist now.
        """
        env = make_env(tmp_path, FakeSandbox(frozen=True), max_steps=50, stall_limit=3)
        await env.reset()

        # Four looks to see three identical transitions: the first has nothing to differ
        # from, since reset no longer photographs a screen nobody asked to see.
        results = [await env.step(CLICK_AND_LOOK) for _ in range(4)]
        assert results[-1].truncated
        assert "no progress" in results[-1].info["reason"]

    @pytest.mark.asyncio
    async def test_a_repeated_batch_truncates_only_when_nobody_looked(self, tmp_path: Path) -> None:
        """The blind spot the screen signal leaves.

        An agent that never asks for a screenshot cannot be judged on what the screen
        shows, and a loop of identical actions is the same non-progress by another name.
        """
        env = make_env(tmp_path, FakeSandbox(), max_steps=50, stall_limit=3)
        await env.reset()

        results = [await env.step(CLICK) for _ in range(4)]
        assert results[-1].truncated
        assert "no progress" in results[-1].info["reason"]

    @pytest.mark.asyncio
    async def test_a_changing_screen_resets_the_stall_count(self, tmp_path: Path) -> None:
        sandbox = FakeSandbox(frozen=True)
        env = make_env(tmp_path, sandbox, max_steps=50, stall_limit=3)
        await env.reset()

        await env.step(CLICK_AND_LOOK)
        await env.step(CLICK_AND_LOOK)
        sandbox.frozen = False  # something finally happened
        await env.step(CLICK_AND_LOOK)
        sandbox.frozen = True
        assert not (await env.step(CLICK_AND_LOOK)).done

    @pytest.mark.asyncio
    async def test_repeating_an_action_is_fine_while_the_screen_moves(self, tmp_path: Path) -> None:
        """Scrolling is the same action over and over, and it is progress.

        The screen decides whenever the agent looked, precisely so that a deliberate
        repetition is not mistaken for a loop.
        """
        env = make_env(tmp_path, FakeSandbox(), max_steps=50, stall_limit=3)
        await env.reset()

        results = [await env.step(CLICK_AND_LOOK) for _ in range(6)]
        assert not any(result.done for result in results)

    @pytest.mark.asyncio
    async def test_the_guards_bind_an_agent_that_ignores_them(self, tmp_path: Path) -> None:
        """The point of putting them here: a driver cannot opt out of a ceiling."""

        stopped: list[StepResult] = []

        class Relentless(StepwisePolicy):
            name = "relentless"

            def version(self) -> str:
                return "1"

            async def decide(self, observation: Observation) -> list[DesktopAction]:
                return CLICK  # never finishes on its own

            async def finish(self, result: StepResult) -> str | None:
                stopped.append(result)
                return None

        env = make_env(tmp_path, FakeSandbox(), max_steps=4)
        await Relentless().rollout(env, session())

        # It never asked to stop; the environment stopped it.
        assert env.step_index == 4
        assert stopped[0].truncated
        assert "ceiling" in stopped[0].info["reason"]


class TestWitnessing:
    async def test_automatic_frames_and_model_decisions(self, tmp_path: Path, monkeypatch) -> None:
        delays = []

        async def redraw(delay):
            delays.append(delay)

        monkeypatch.setattr("asyncio.sleep", redraw)
        env = make_env(tmp_path, FakeSandbox(), max_steps=2)
        assert (await env.reset(screenshot=True)).screenshot_png == b"frame-1"
        result = await env.step(CLICK, screenshot=True, response_id="r1", message="Submit")
        assert result.observation.screenshot_png == b"frame-2"
        assert result.observation.step == 1 and not result.done
        assert (await env.step([], message="Submitted", response_id="r2")).terminated
        assert delays == []
        initial, decision, final = env.trajectory_steps
        assert initial.llm_call_count == 0
        assert decision.message == "Submit"
        assert decision.extra["orbit"]["native_event_ids"] == ["r1"]
        for step in (initial, decision):
            capture = step.tool_calls[-1].extra["orbit"]
            assert capture["automatic"] and capture["accepted"]
            assert "rejection" not in capture
        assert final.message == "Submitted" and final.extra["orbit"]["native_event_ids"] == ["r2"]

    async def test_capture_failure_keeps_the_dispatched_action(self, tmp_path: Path) -> None:
        class Unavailable(FakeSandbox):
            async def screenshot(self) -> bytes:
                raise TimeoutError

        env = make_env(tmp_path, Unavailable())
        await env.reset()
        with pytest.raises(TimeoutError):
            await env.step(CLICK, screenshot=True)
        click, capture = env.trajectory_steps[0].tool_calls
        assert click.extra["orbit"]["accepted"]
        assert not capture.extra["orbit"]["accepted"]
        assert capture.extra["orbit"]["rejection"] == "capture interrupted"

    @pytest.mark.asyncio
    async def test_every_observation_and_action_reaches_the_trace(self, tmp_path: Path) -> None:
        env = make_env(tmp_path, FakeSandbox())
        await env.reset()
        await env.step([DesktopAction(type="click", coordinate=(1, 2)), SHOOT])
        await env.step(
            [DesktopAction(type="type", text="x"), DesktopAction(type="key", keys=("a",))]
        )

        steps = env.trajectory_steps
        calls = [call for step in steps for call in step.tool_calls or ()]
        results = [
            result
            for step in steps
            for result in (step.observation.results if step.observation else ())
        ]

        assert len(steps) == 2
        assert len(calls) == len(results) == 4
        assert all(
            result.source_call_id == call.tool_call_id
            for call, result in zip(calls, results, strict=True)
        )

    @pytest.mark.asyncio
    async def test_screenshots_are_files_not_inlined(self, tmp_path: Path) -> None:
        """Base64 in a trace is how it becomes unreadable and unbounded."""
        env = make_env(tmp_path, FakeSandbox())
        await env.reset()
        await env.step([SHOOT])

        (result,) = env.trajectory_steps[0].observation.results
        assert isinstance(result.content, list)
        assert result.content[0].source is not None
        path = result.content[0].source.path
        assert path.startswith("blobs/image/")
        assert (tmp_path / path).is_file()

    @pytest.mark.asyncio
    async def test_an_undispatched_action_is_recorded_as_rejected(self, tmp_path: Path) -> None:
        """A trajectory has to say what did not happen, or it is not evidence."""
        env = make_env(tmp_path, FakeSandbox(accept=1))
        await env.reset()
        await env.step([DesktopAction(type="click", coordinate=(1, 2)), DesktopAction(type="wait")])

        calls = env.trajectory_steps[0].tool_calls
        assert calls is not None
        assert [call.extra["orbit"]["accepted"] for call in calls] == [True, False]
        assert calls[1].extra["orbit"]["rejection"]


class TestStepwisePolicy:
    @pytest.mark.asyncio
    async def test_it_supplies_the_loop_for_agents_that_prefer_questions(
        self, tmp_path: Path
    ) -> None:
        seen: list[int] = []

        class Counting(StepwisePolicy):
            name = "counting"

            def version(self) -> str:
                return "1"

            async def decide(self, observation: Observation) -> list[DesktopAction]:
                seen.append(observation.step)
                return CLICK if len(seen) < 3 else []

            async def finish(self, result: StepResult) -> str | None:
                return f"stopped at step {result.observation.step}"

        env = make_env(tmp_path, FakeSandbox())
        closing = await Counting().rollout(env, session())

        assert seen == [0, 1, 2]
        assert closing == "stopped at step 2"


async def test_static_screens_do_not_end_a_default_episode(tmp_path):
    env = make_env(tmp_path, FakeSandbox(frozen=True))
    await env.reset(screenshot=True)
    for _ in range(8):
        result = await env.step([DesktopAction(type="wait", duration_ms=100)], screenshot=True)
        assert not result.done


async def test_command_is_an_ordering_barrier_and_failure_skips_the_tail(tmp_path):
    from orbit.core.env import PolicyCommand
    from orbit.core.errors import AgentError
    from orbit.core.sandbox import ExecResult

    sandbox = FakeSandbox()

    async def execute(action):
        assert sandbox.dispatched == [CLICK]
        assert action.arguments == {"command": "false"}
        return ExecResult(exit_code=1, stderr="test error")

    batch = [*CLICK, PolicyCommand(name="shell", arguments={"command": "false"}), *CLICK]
    env = make_env(tmp_path, sandbox)
    await env.reset()
    with pytest.raises(AgentError, match="disabled"):
        await env.step(batch)
    assert not sandbox.dispatched
    env = make_env(tmp_path, sandbox, execute=execute)
    await env.reset()
    result = await env.step(batch, screenshot=True)
    assert sandbox.dispatched == [CLICK]
    assert [r.ok for r in result.observation.results] == [True, False, False]
    assert "test error" in result.observation.results[1].text
    assert "skipped" in result.observation.results[2].text
    assert result.observation.screenshot_png == b"frame-1"
    assert [c.extra["orbit"]["accepted"] for c in env.trajectory_steps[-1].tool_calls] == [
        True,
        False,
        False,
        True,
    ]


async def test_cursor_query_uses_the_model_frame_and_is_recorded_before_the_next_move(tmp_path):
    class Desktop(FakeSandbox):
        async def cursor_position(self):
            assert self.dispatched == [CLICK]
            return 193 / 3840 * 1000, 729 / 2160 * 1000

    desktop = Desktop()
    async with make_env(tmp_path, desktop) as env:
        await env.reset()
        step = await env.step(
            [*CLICK, DesktopAction(type="cursor_position", cursor_size=(3840, 2160)), *CLICK]
        )
        assert step.observation.results[1].text == "[193, 729]"
        assert env.trajectory_steps[-1].observation.results[1].content == "[193, 729]"
        assert desktop.dispatched == [CLICK, CLICK]
        await env.step([DesktopAction(type="key_down", keys=("shift",))])
        await env.reset()
        assert desktop.dispatched[-1] == [{"type": "release_inputs"}]


@pytest.mark.parametrize("model_calls", [False, True])
async def test_skipped_zoom_retains_the_full_screen_and_reports_failure(tmp_path, model_calls):
    from orbit.core.env import PolicyCall

    env = make_env(tmp_path, FakeSandbox(accept=0))
    zoom = DesktopAction(type="zoom", coordinate=(0, 0), to=(250, 500))
    calls = [PolicyCall("click", "a", CLICK, {}), PolicyCall("zoom", "b", [zoom], {})]
    step = await env.step([*CLICK, zoom], calls=calls if model_calls else [])
    assert step.observation.screenshot_png == b"frame-1"
    assert len(step.observation.results) == 1 and not step.observation.results[0].ok
    turn = env.trajectory_steps[-1]
    assert turn.tool_calls[-1].extra["orbit"]["accepted"] is False
    assert turn.observation.results[-1].content[-1].type == "image"


async def test_interrupted_zoom_never_claims_it_was_captured(tmp_path):
    from orbit.core.env import PolicyCall

    class Unavailable(FakeSandbox):
        async def screenshot(self):
            raise TimeoutError

    env = make_env(tmp_path, Unavailable())
    zoom = DesktopAction(type="zoom", coordinate=(0, 0), to=(250, 500))
    with pytest.raises(TimeoutError):
        await env.step([zoom], calls=[PolicyCall("zoom", "a", [zoom], {})])
    turn = env.trajectory_steps[-1]
    assert turn.tool_calls[0].extra["orbit"]["accepted"] is False
    assert turn.observation.results[0].content == "capture interrupted"
