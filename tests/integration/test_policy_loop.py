"""The stepwise path against a real desktop.

The unit tests cover the environment's logic with a fake sandbox; what these add is that
it works against an actual X server — a real screenshot, real input dispatch through
the Cua Driver, real blobs on disk. The guards are verified in both places on purpose: they are
the part an agent could otherwise walk past.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from pathlib import Path

import pytest
from aiohttp import web

from orbit.core.config import LoggingPolicy
from orbit.core.errors import AgentError, IncompleteTrainingDataError
from orbit.core.trace import DesktopAction
from orbit.core.trajectory import AtifTrajectory
from orbit.core.verdict import Status
from orbit.run.episode import run_episode
from orbit.run.exporters import computer_use_samples
from orbit.run.gateway.server import Gateway
from orbit.run.harnesses.builtin import ScriptedPolicyHarness
from orbit.run.harnesses.computer_use import ComputerUseHarness
from orbit.run.protocol.episode_protocol import EpisodeProtocol
from orbit.run.providers.docker import DockerProvider
from orbit.run.tasksets.manifest import load_tasks
from tests.support import provider_registry

pytestmark = [pytest.mark.integration, pytest.mark.needs_docker, pytest.mark.needs_gui]


class FixedRewardProtocol(EpisodeProtocol):
    async def _verify(self, task, ctx, sandbox):  # type: ignore[no-untyped-def]
        return {"reward": 0.0}


def gui_repo(write_repo: Callable[..., Path], root: Path) -> Path:
    return write_repo(root)


async def run_policy(task_root: Path, run_dir: Path, harness: ScriptedPolicyHarness, **kwargs):  # type: ignore[no-untyped-def]
    task = load_tasks(task_root)[0]
    return await run_episode(
        task,
        FixedRewardProtocol(harness, **kwargs),
        provider_registry(DockerProvider()),
        run_dir=run_dir,
    )


@pytest.mark.asyncio
async def test_every_step_is_witnessed_by_the_framework(
    tmp_path: Path, write_repo: Callable[..., Path]
) -> None:
    """Observations and actions are recorded because they passed through the loop."""
    task_root = gui_repo(write_repo, tmp_path / "repo")
    harness = ScriptedPolicyHarness(
        [
            [DesktopAction(type="click", coordinate=(500, 500)), DesktopAction(type="screenshot")],
            [DesktopAction(type="type", text="hello"), DesktopAction(type="key", keys=("Return",))],
        ]
    )

    result = await run_policy(
        task_root,
        tmp_path / "runs",
        harness,
        instruction_prefix="First.",
        instruction_suffix="Last.",
    )

    assert result.verdict.status is Status.COMPLETED, result.verdict.failure
    trajectory = AtifTrajectory.model_validate_json(
        (result.run_dir / "trajectory.json").read_text()
    )
    agent_steps = [step for step in trajectory.steps if step.source == "agent"]
    calls = [call for step in agent_steps for call in step.tool_calls or ()]
    results = [
        item
        for step in agent_steps
        for item in (step.observation.results if step.observation else ())
    ]

    # One observation: the one step that asked to see. The other step acted without
    # looking, which is now a thing an agent can choose and the trace can show.
    assert len(agent_steps) == 3
    assert agent_steps[-1].message.startswith("scripted harness ran 2 step")
    assert len(calls) == len(results) == 4

    # Screenshots are files referenced by path, never inlined into the trace.
    screenshot = next(
        item
        for item in results
        if isinstance(item.content, list) and item.content[0].type == "image"
    )
    assert screenshot.content[0].source is not None
    assert (result.run_dir / screenshot.content[0].source.path).is_file()

    # The harness saw the instruction exactly once, on the first step, between the Run's
    # prefix and suffix, as the trajectory records it.
    instruction = load_tasks(task_root)[0].spec.instruction
    given = f"First.\n\n{instruction}" + ("\n" if instruction.endswith("\n") else "\n\n") + "Last."
    assert harness.observations[0].instruction == given
    assert all(o.instruction is None for o in harness.observations[1:])
    assert trajectory.steps[0].source == "user" and trajectory.steps[0].message == given


@pytest.mark.asyncio
async def test_a_stalled_agent_ends_the_episode(
    tmp_path: Path, write_repo: Callable[..., Path]
) -> None:
    """Acting without the screen ever changing is no progress, not patience."""
    task_root = gui_repo(write_repo, tmp_path / "repo")
    # A harmless action that cannot change anything, repeated forever.
    harness = ScriptedPolicyHarness([[DesktopAction(type="wait", duration_ms=10)]] * 50)

    result = await run_policy(task_root, tmp_path / "runs", harness, stall_limit=3)

    # Truncation is a normal ending, not an error: the episode is scored on what the
    # agent achieved before it stopped making progress.
    assert result.verdict.status is Status.COMPLETED, result.verdict.failure
    assert len(harness.observations) < 10


async def test_interruption_preserves_the_witnessed_prefix(tmp_path, write_repo):
    class Interrupted(ScriptedPolicyHarness):
        async def rollout(self, env, session):
            await env.reset(screenshot=True)
            await env.step([DesktopAction(type="click", coordinate=(250, 250))], screenshot=True)
            raise AgentError("interrupted")

    result = await run_policy(
        gui_repo(write_repo, tmp_path / "repo"), tmp_path / "runs", Interrupted()
    )
    record = AtifTrajectory.model_validate_json((result.run_dir / "trajectory.json").read_text())
    assert record.extra["orbit"]["incomplete_reason"] == "agent_interrupted"
    assert record.steps[-1].tool_calls[0].arguments["type"] == "click"
    assert record.steps[-1].observation.results[-1].content[0].type == "image"


async def test_chat_policy_returns_the_recorded_screen_through_the_gateway(tmp_path, write_repo):
    requests = []

    operations = [
        ("shell", {"command": "whoami"}),
        ("write_file", {"path": "policy.txt", "content": "before"}),
        ("edit_file", {"path": "policy.txt", "old": "before", "new": "after"}),
        ("read_file", {"path": "policy.txt", "start_line": 1}),
        ("glob", {"path": ".", "pattern": "policy.*"}),
        ("grep", {"path": "policy.txt", "pattern": "^after$"}),
        ("echo_json", {"text": "$(echo literal)", "count": 2}),
        ("click", {"x": 500, "y": 500}),
        ("zoom", {"region": [500, 0, 1000, 1000]}),
    ]
    custom = {
        "name": "echo_json",
        "description": "Echo a JSON value",
        "parameters": {"text": "string", "count": "integer"},
        "argv": ["/bin/echo"],
    }

    async def complete(request):
        requests.append(await request.json())
        turn = len(requests)
        message = {"role": "assistant", "content": "done"}
        if turn == 2:
            message["content"] = "Checked user and clicked"
        if turn == 1:
            message = {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": name,
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)},
                    }
                    for name, args in operations
                ],
            }
        return web.json_response(
            {
                "id": f"turn-{turn}",
                "orbit_token_data": {"prompt_token_ids": [turn], "completion_token_ids": [11]},
                "choices": [
                    {
                        "finish_reason": "tool_calls" if turn == 1 else "stop",
                        "message": message,
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 10},
            }
        )

    app = web.Application(client_max_size=16 * 1024 * 1024)
    app.router.add_post("/v1/chat/completions", complete)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        gateway = Gateway(
            api_key="test",
            upstream=f"http://127.0.0.1:{runner.addresses[0][1]}",
            dialect="openai-chat-completions",
            host="127.0.0.1",
        )
        await gateway.start()
        try:
            harness = ComputerUseHarness(
                "requested",
                dialect="openai-chat-completions",
                settings={
                    "extra_tools": [*[name for name, _ in operations[:-3]], custom],
                    "compact_threshold": 110,
                },
            )
            result = await run_episode(
                load_tasks(gui_repo(write_repo, tmp_path / "repo"))[0],
                FixedRewardProtocol(harness),
                provider_registry(DockerProvider()),
                run_dir=tmp_path / "runs",
                gateway_url=gateway.base_url,
                gateway=gateway,
                model="imposed",
                logging_policy=LoggingPolicy(token_data="exact"),
            )
        finally:
            await gateway.stop()
    finally:
        await runner.cleanup()

    assert result.verdict.status is Status.COMPLETED, result.verdict.failure
    assert [r["model"] for r in requests] == ["imposed"] * 3
    assert requests[1]["tool_choice"] == "none"
    assert "Checked user and clicked" in requests[2]["messages"][0]["content"][0]["text"]
    record = AtifTrajectory.model_validate_json((result.run_dir / "trajectory.json").read_text())
    prompt, initial, click, summary, copy, final = record.steps
    assert prompt.message == requests[0]["messages"][0]["content"][0]["text"]
    assert record.agent.tool_definitions == requests[0]["tools"]
    assert initial.llm_call_count == 0
    assert click.tool_calls[0].function_name == "shell"
    before = requests[1]["messages"][2:-1]
    assert requests[2]["messages"][2:] == before
    assert [r["tool_call_id"] for r in before] == [name for name, _ in operations]
    outputs = [r["content"][0]["text"] for r in before]
    assert "stdout: user" in outputs[0]
    assert "1: after" in outputs[3]
    assert "policy.txt" in outputs[4]
    assert "policy.txt:1:after" in outputs[5]
    assert json.loads(outputs[6].split("stdout: ", 1)[1]) == operations[6][1]
    assert click.tool_calls[-2].arguments == {"x": 500, "y": 500}
    assert click.tool_calls[-2].extra["orbit"]["normalized_action"]["coordinate"] == [500, 500]
    assert click.tool_calls[-1].function_name == "zoom"
    assert click.tool_calls[-1].extra["orbit"]["normalized_action"]["coordinate"] == [500, 0]
    assert all(c.extra["orbit"]["accepted"] for c in click.tool_calls)
    assert final.message == "done"
    assert summary.source == "system" and summary.llm_call_count == 1
    assert summary.extra["context_management"] == {"type": "compaction", "boundary": "replace"}
    assert (
        summary.observation.results[0].content == requests[2]["messages"][0]["content"][0]["text"]
    )
    assert copy.is_copied_context and not copy.metrics and not copy.extra
    assert copy.observation == click.observation
    assert final.llm_call_count == 1 and "model_input" not in final.extra["orbit"]
    for request, step in zip([requests[0], requests[2]], [initial, click], strict=True):
        image = request["messages"][-1]["content"][-1]["image_url"]["url"]
        path = step.observation.results[-1].content[-1].source.path
        assert base64.b64decode(image.split(",", 1)[1]) == (result.run_dir / path).read_bytes()
    from PIL import Image

    original = initial.observation.results[-1].content[-1].source.path
    with Image.open(result.run_dir / original) as full, Image.open(result.run_dir / path) as crop:
        assert crop.size == (full.width - round(full.width / 2), full.height)
    trace = (result.run_dir / "trace.transport.jsonl").read_text().splitlines()
    calls = [record["call_id"] for line in trace if (record := json.loads(line))["kind"] == "call"]
    assert [step.extra["orbit"]["transport_call_ids"] for step in [click, summary, final]] == [
        [call] for call in calls
    ]
    assert final.metrics.prompt_token_ids == [3]
    tokens = result.run_dir / "logs/gateway/tokens"
    assert [p.stem for p in tokens.glob("*.json")] == [calls[1]]
    assert json.loads((tokens / f"{calls[1]}.json").read_bytes())["prompt_token_ids"] == [2]
    assert not list(result.run_dir.glob("logs/gateway/*.request.json"))
    samples = list(computer_use_samples(result.run_dir))
    assert [s.target.step_id for s in samples] == [click.step_id, final.step_id]
    assert samples[0].context == (prompt, initial)
    assert samples[0].target.observation is None
    assert samples[-1].context == (summary, copy)
    assert samples[-1].target.message == "done"
    (result.run_dir / path).unlink()
    with pytest.raises(IncompleteTrainingDataError, match="missing screenshot"):
        list(computer_use_samples(result.run_dir))


@pytest.mark.asyncio
async def test_the_step_ceiling_ends_the_episode(
    tmp_path: Path, write_repo: Callable[..., Path]
) -> None:
    """A run-level ceiling binds an agent that was never written to respect one."""
    task_root = gui_repo(write_repo, tmp_path / "repo")
    harness = ScriptedPolicyHarness([[DesktopAction(type="wait", duration_ms=10)]] * 50)

    # A stall limit above the step ceiling isolates the ceiling as the cause.
    result = await run_policy(task_root, tmp_path / "runs", harness, max_steps=2, stall_limit=99)

    assert result.verdict.status is Status.COMPLETED, result.verdict.failure
    assert len(harness.observations) == 2


@pytest.mark.asyncio
async def test_held_input_survives_guest_calls_and_releases_on_close(tmp_path: Path) -> None:
    """Query X11 independently, including across observation and command boundaries."""
    from orbit.core.sandbox import Identity, SandboxRequest
    from orbit.core.taskspec import NetworkPolicy, Resources
    from orbit.core.trajectory import AtifAgent, TrajectoryBuilder
    from orbit.run import guestd
    from orbit.run.envs import SandboxEnv
    from orbit.run.recording import BlobStore
    from tests.support import CONTAINER_BASE, prepare_reference

    provider = DockerProvider()
    request = SandboxRequest(
        episode_id="held-input",
        user="user",
        sudo=False,
        prepared_image=await prepare_reference(provider, CONTAINER_BASE),
        resources=Resources(cpus=2, memory_mb=4096),
        network=NetworkPolicy(mode="block"),
    )
    async with await provider.create(request) as sandbox:

        async def mask() -> int:
            probe = """
import ctypes as c
x = c.CDLL("libX11.so.6")
x.XOpenDisplay.restype = c.c_void_p
d = c.c_void_p(x.XOpenDisplay(None))
assert d, "no X display"
root = x.XDefaultRootWindow(d)
args = [c.c_ulong() for _ in range(7)]
assert x.XQueryPointer(d, root, *(c.byref(v) for v in args))
print(args[-1].value & 0x105)  # Shift, Control, button 1
"""
            result = await sandbox.exec(
                [guestd.PYTHON["linux"], "-I", "-c", probe], identity=Identity.AGENT
            )
            assert result.ok, result.stderr
            return int(result.stdout)

        builder = TrajectoryBuilder(agent=AtifAgent(name="test", version="1"), trajectory_id="held")
        async with SandboxEnv(
            sandbox, instruction="drag", trajectory=builder, blobs=BlobStore(tmp_path)
        ) as env:
            await env.reset(screenshot=True)
            await env.step(
                [
                    DesktopAction(type="move", coordinate=(450, 450)),
                    DesktopAction(type="key_down", keys=("shift",)),
                    DesktopAction(type="mouse_down", button="left"),
                ],
                screenshot=True,
            )
            assert await mask() == 0x101
            step = await env.step(
                [
                    DesktopAction(type="hold_key", keys=("shift", "ctrl"), duration_ms=50),
                    DesktopAction(type="move", coordinate=(600, 600)),
                    DesktopAction(type="cursor_position"),
                    DesktopAction(type="move", coordinate=(500, 500)),
                    DesktopAction(type="mouse_up", button="left"),
                ]
            )
            assert step.observation.results[2].text == "[600, 600]"
            assert await mask() == 1
            path = await env.step(
                [
                    DesktopAction(
                        type="drag",
                        coordinate=(400, 400),
                        via=((500, 500),),
                        to=(600, 600),
                        keys=("shift", "ctrl"),
                    ),
                    DesktopAction(type="cursor_position"),
                ]
            )
            assert path.observation.results[-1].text == "[600, 600]"
            assert await mask() == 1
            await env.step([DesktopAction(type="key_up", keys=("shift",))])
            assert await mask() == 0
            await env.step([DesktopAction(type="key_down", keys=("ctrl",))])
            assert await mask() == 4
        assert await mask() == 0
