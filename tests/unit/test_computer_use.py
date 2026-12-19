"""Translating what the model asks for into what the guest dispatches.

A mistranslated click lands somewhere else and the trajectory stops describing what
happened, so each case here pins one shape of the computer-use tool's vocabulary.
"""

from __future__ import annotations

import asyncio
import struct
from collections.abc import Sequence

import pytest
from aiohttp import ClientSession, web

from orbit.core.env import Observation, StepResult, TaskEnv
from orbit.core.errors import AgentError, ConfigError
from orbit.core.harness import HarnessSession
from orbit.core.trace import DesktopAction
from orbit.run.harnesses.computer_use import (
    ComputerUseHarness,
    ask,
)
from orbit.run.harnesses.computer_use.anthropic import (
    Messages,
    _computer_tool,
    translate_action,
)
from orbit.run.harnesses.computer_use.common import GRID


@pytest.mark.parametrize("status", [200, 503])
async def test_model_error_keeps_native_cause_and_redacts_gateway_token(status: int) -> None:
    async def reply(_request: web.Request) -> web.Response:
        return web.json_response(
            {"type": "error", "error": {"message": "capacity exhausted secret-episode-key"}},
            status=status,
        )

    app = web.Application()
    app.router.add_post("/v1/messages", reply)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        port = site._server.sockets[0].getsockname()[1]
        session = HarnessSession(
            episode_id="e",
            model="model",
            gateway_url=f"http://127.0.0.1:{port}",
            token="secret-episode-key",
        )
        async with ClientSession() as http:
            with pytest.raises(AgentError) as caught:
                await ask(http, session, "/v1/messages", {})
        assert f"HTTP {status}" in str(caught.value)
        assert "capacity exhausted" in str(caught.value)
        assert "secret-episode-key" not in str(caught.value)
    finally:
        await runner.cleanup()


async def test_concurrent_rollouts_keep_their_own_conversation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str, int]] = []

    async def reply(http, session, path, payload):
        await asyncio.sleep(0.01)
        messages = payload["messages"]
        seen.append((session.episode_id, messages[0]["content"][0]["text"], len(messages)))
        return {"content": [{"type": "text", "text": "finished"}]}

    class Env(TaskEnv):
        def __init__(self, instruction):
            self.instruction = instruction

        async def reset(self, *, screenshot=False):
            return Observation(step=0, instruction=self.instruction)

        async def step(self, actions: Sequence[DesktopAction], **kwargs):
            assert kwargs["message"] == "finished"
            return StepResult(observation=Observation(step=1), terminated=not actions)

    monkeypatch.setattr("orbit.run.harnesses.computer_use.ask", reply)
    harness = ComputerUseHarness()
    sessions = [
        HarnessSession(episode_id=name, model="m", gateway_url="http://gateway", token=name)
        for name in ("a", "b")
    ]

    await asyncio.gather(
        *(harness.rollout(Env(session.episode_id), session) for session in sessions)
    )

    assert sorted(seen) == [("a", "a", 1), ("b", "b", 1)]


def test_computer_tool_uses_native_claude_and_generic_compatible_schemas() -> None:
    native = _computer_tool("claude-opus-5-5")
    assert native["type"] == "computer_toolset_20260801"
    assert not {"name", "display_width_px", "display_height_px"} & native.keys()
    assert native["configs"]["zoom"] == {"enabled": False}
    assert native["configs"]["cursor_position"] == {"enabled": False}
    generic = _computer_tool("qwen3.5-plus")
    assert "type" not in generic
    assert {"screenshot", "type", "key"} <= set(
        generic["input_schema"]["properties"]["action"]["enum"]
    )


pytestmark = pytest.mark.unit


def test_a_click_keeps_its_coordinate() -> None:
    action = translate_action({"action": "left_click", "coordinate": [512, 340]})
    assert action is not None
    assert (action.type, action.coordinate) == ("click", (512, 340))


def test_coordinates_need_no_rescaling() -> None:
    """Generic computer tools continue to use Orbit's normalized coordinate space."""
    assert GRID == 1000
    action = translate_action({"action": "mouse_move", "coordinate": [GRID, 0]})
    assert action is not None and action.coordinate == (GRID, 0)


def test_typing_carries_its_text() -> None:
    action = translate_action({"action": "type", "text": "ORBIT-38D85F"})
    assert action is not None and action.text == "ORBIT-38D85F"


def test_a_chord_becomes_a_key_sequence() -> None:
    action = translate_action({"action": "key", "text": "ctrl+s"})
    assert action is not None
    assert (action.type, action.keys) == ("key", ("ctrl", "s"))
    spaced = translate_action({"action": "key", "text": "ctrl s"})
    assert spaced is not None and spaced.keys == ("ctrl", "s")
    array = translate_action({"action": "key", "keys": ["ctrl", "s"]})
    assert array is not None and array.keys == ("ctrl", "s")
    encoded = translate_action({"action": "key", "keys": '["ctrl", "s"]'})
    assert encoded is not None and encoded.keys == ("ctrl", "s")


def test_a_screenshot_request_becomes_an_action() -> None:
    """The environment photographs the screen when asked and not otherwise.

    This used to translate to nothing, because a screenshot arrived after every step
    whether or not the model wanted one. Now the request is the only way to get one.
    """
    action = translate_action({"action": "screenshot"})
    assert action is not None
    assert action.type == "screenshot"


def test_a_drag_carries_both_ends() -> None:
    action = translate_action({"action": "left_click_drag", "coordinate": [10, 20], "to": [30, 40]})
    assert action is not None
    assert (action.coordinate, action.to) == ((10, 20), (30, 40))


def test_an_unknown_action_is_refused_not_guessed() -> None:
    with pytest.raises(AgentError, match="unsupported"):
        translate_action({"action": "teleport", "coordinate": [1, 2]})


# Only the PNG header is needed to exercise coordinate-space metadata.
PNG = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", 1440, 900)


@pytest.mark.parametrize("model", ["claude-opus-5-5", "qwen3.5-plus"])
async def test_computer_protocol_round_trip(model):
    native = model.startswith("claude")
    requests = []

    async def reply(request):
        body = await request.json()
        requests.append(body)
        assert "anthropic-beta" not in request.headers
        assert body["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
        if len(requests) == 1:
            block = {"type": "tool_use", "id": "click-1", "input": {"coordinate": [720, 450]}}
            if native:
                block.update(name="left_click", toolset_name="computer")
            else:
                block["name"] = "computer"
                block["input"]["action"] = "left_click"
            return web.json_response({"content": [block]})
        if len(requests) == 2:
            block = {
                "type": "tool_use",
                "id": "shot-2",
                "name": "computer",
                "input": {"action": "screenshot"},
            }
            if native:
                block.update(name="screenshot", toolset_name="computer", input={})
            return web.json_response({"content": [block]})
        return web.json_response({"content": [{"type": "text", "text": "done"}]})

    app = web.Application()
    app.router.add_post("/v1/messages", reply)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        port = site._server.sockets[0].getsockname()[1]
        chat = Messages(model, 2048)
        session = HarnessSession(
            episode_id="test", model=model, gateway_url=f"http://127.0.0.1:{port}", token="test"
        )
        async with ClientSession() as http:

            async def decide(observation):
                return chat.parse(
                    await ask(http, session, chat.path, chat.request(observation))
                ).actions

            actions = await decide(Observation(step=0, instruction="Click", screenshot_png=PNG))
            assert actions[0].coordinate == ((500, 500) if native else (720, 450))
            assert (await decide(Observation(step=1)))[0].type == "screenshot"
            assert await decide(Observation(step=2, screenshot_png=PNG)) == []
        result = requests[1]["messages"][-1]["content"][0]
        assert result["tool_use_id"] == "click-1"
        assert result.get("toolset_name") == ("computer" if native else None)
        assert result["content"][0]["type"] == "text"
        result = requests[2]["messages"][-1]["content"][0]
        assert result["tool_use_id"] == "shot-2"
        assert result.get("toolset_name") == ("computer" if native else None)
        assert result["content"][0]["source"]["media_type"] == "image/png"
    finally:
        await runner.cleanup()


def toolset_decision(content, screenshot=PNG):
    chat = Messages("claude-opus-5-5", 2048)
    chat.request(Observation(step=0, screenshot_png=screenshot))
    return chat.parse({"content": content}).actions


def member(name, **arguments):
    return {
        "type": "tool_use",
        "id": "tool-1",
        "toolset_name": "computer",
        "name": name,
        "input": arguments,
    }


def test_native_drag_repeat_and_wait_keep_their_meaning():
    actions = toolset_decision(
        [member("left_click_drag", start_coordinate=[144, 90], coordinate=[720, 450])]
    )
    assert actions[0].coordinate == (100, 100)
    assert actions[0].to == (500, 500)
    repeated = toolset_decision([member("key", text="Tab", repeat=3)])
    assert len(repeated) == 3 and all(a.keys == ("Tab",) for a in repeated)
    waiting = toolset_decision([member("wait", duration=1.25)])
    assert waiting[0].duration_ms == 1250


@pytest.mark.parametrize(
    "blocks",
    [
        [member("screenshot"), member("key", text="Tab")],
        [{**member("screenshot"), "toolset_name": "browser"}],
        [member("zoom", region=[0, 0, 20, 20])],
        [member("left_click", coordinate=[1440, 0])],
        [member("left_click", coordinate=[10, 10], text="shift")],
        [member("key", text="Tab", repeat=0)],
        [member("wait", duration=301)],
    ],
)
def test_unsupported_native_calls_fail_explicitly(blocks):
    with pytest.raises(AgentError):
        toolset_decision(blocks)


def test_native_coordinates_require_observed_dimensions():
    with pytest.raises(AgentError, match="screenshot"):
        toolset_decision([member("left_click", coordinate=[10, 10])], None)


@pytest.mark.parametrize("native", [True, False])
async def test_responses_drives_the_desktop_and_links_each_turn(monkeypatch, native):
    calls = []
    actions = []

    class Env(TaskEnv):
        async def reset(self, *, screenshot=False):
            assert screenshot
            return Observation(step=0, instruction="Click", screenshot_png=PNG)

        async def step(self, batch, *, message, response_id, screenshot):
            assert screenshot
            actions.append((list(batch), message, response_id))
            return StepResult(
                observation=Observation(step=len(actions), screenshot_png=PNG + b"next"),
                terminated=not batch,
                info={"applied": len(batch)},
            )

    async def reply(http, session, path, payload):
        assert path == "/v1/responses"
        assert payload["model"] == "test"
        assert payload["max_output_tokens"] == 123
        assert payload["tools"][0]["type"] == ("computer" if native else "function")
        history = payload["input"]
        calls.append(len(history))
        if len(calls) == 1:
            assert history[0]["content"][0]["text"].startswith("Click")
            call = (
                {
                    "type": "computer_call",
                    "actions": [
                        {"type": "click", "x": 720, "y": 450},
                        {"type": "keypress", "keys": ["Control", "s"]},
                    ],
                }
                if native
                else {"type": "function_call", "name": "click", "arguments": '{"x":720,"y":450}'}
            )
            return {"id": "r1", "output": [dict(call, call_id="call-1")]}
        assert history[2]["call_id"] == "call-1"
        if native:
            assert history[2]["type"] == "computer_call_output"
            image = history[2]["output"]
        else:
            assert history[2]["type"] == "function_call_output"
            image = history[3]["content"][1]
        assert image["image_url"] != history[0]["content"][1]["image_url"]
        return {
            "id": "r2",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "done"}]}],
        }

    monkeypatch.setattr("orbit.run.harnesses.computer_use.ask", reply)
    harness = ComputerUseHarness(
        "test",
        dialect="openai-responses",
        settings={
            "tools": "native" if native else "functions",
            "max_tokens": 123,
        },
    )
    session = HarnessSession(episode_id="e", model="test", gateway_url="http://gateway", token="t")
    await harness.rollout(Env(), session)
    expected = [DesktopAction(type="click", coordinate=(500, 500))]
    if native:
        expected.append(DesktopAction(type="key", keys=("ctrl", "s")))
    assert actions == [(expected, "", "r1"), ([], "done", "r2")]


def test_gemini_preserves_signatures_and_groups_results():
    chat = ComputerUseHarness("model", dialect="gemini").conversation()
    assert chat.path == "/v1beta/models/model:generateContent"
    request = chat.request(Observation(step=0, instruction="Type", screenshot_png=PNG))
    assert request["tools"][0]["computerUse"]["environment"] == "ENVIRONMENT_DESKTOP"
    turn = {
        "role": "model",
        "parts": [
            {"thought": True, "text": "private"},
            {"text": "Edit"},
            {
                "thoughtSignature": "signature",
                "functionCall": {
                    "id": "first",
                    "name": "click",
                    "args": {"x": 123, "y": 999},
                },
            },
            {
                "functionCall": {
                    "id": "second",
                    "name": "type",
                    "args": {"text": "abc", "press_enter": True},
                }
            },
        ],
    }
    decision = chat.parse({"candidates": [{"content": turn}], "responseId": "r1"})
    assert (decision.response_id, decision.text) == ("r1", "Edit")
    assert [a.type for a in decision.actions] == ["click", "type", "key"]
    assert decision.actions[0].coordinate == (123, 999)
    assert decision.actions[-1].keys == ("Return",)
    history = chat.request(Observation(step=1, screenshot_png=PNG))["contents"]
    assert history[1] == turn
    results = [p["functionResponse"] for p in history[2]["parts"]]
    assert [r["id"] for r in results] == ["first", "second"]
    assert "parts" not in results[0]
    assert results[-1]["parts"][0]["inlineData"]["mimeType"] == "image/png"


@pytest.mark.parametrize(
    "call",
    [
        {"actions": []},
        {"pending_safety_checks": [{"id": "check"}]},
        {"action": {"type": "click", "x": 1440, "y": 12}},
        {"action": {"type": "keypress", "keys": []}},
        {"action": {"type": "unknown"}},
        {"actions": [{"type": "screenshot"}, {"type": "wait"}]},
    ],
)
def test_responses_refuses_unrepresentable_actions(call):
    chat = ComputerUseHarness(dialect="openai-responses").conversation()
    chat.request(Observation(step=0, screenshot_png=PNG))
    with pytest.raises(AgentError):
        chat.parse({"output": [dict(call, type="computer_call", call_id="a")]})


def test_gemini_cannot_accept_a_confirmation():
    chat = ComputerUseHarness(dialect="gemini").conversation()
    call = {"name": "click", "args": {"x": 10, "y": 10, "safety_decision": {"decision": "ask"}}}
    with pytest.raises(AgentError, match="confirmation"):
        chat.parse({"candidates": [{"content": {"parts": [{"functionCall": call}]}}]})


@pytest.mark.parametrize(
    "options",
    [
        {"dialect": "unknown"},
        {"settings": {"tools": "functions"}},
        {"settings": {"max_tokens": 0}},
        {"settings": {"unknown": True}},
    ],
)
def test_invalid_settings_are_refused_before_rollout(options):
    with pytest.raises(ConfigError):
        ComputerUseHarness(**options)


@pytest.mark.parametrize("malformed", [True, False])
async def test_invalid_turn_or_partial_execution_stops_the_rollout(monkeypatch, malformed):
    class Env(TaskEnv):
        async def reset(self, *, screenshot=False):
            return Observation(step=0, screenshot_png=PNG)

        async def step(self, actions, **kwargs):
            assert not malformed
            return StepResult(observation=Observation(step=1), info={"applied": 0})

    async def reply(*args):
        return {
            "output": [
                {
                    "type": "computer_call",
                    "call_id": "a",
                    "action": {} if malformed else {"type": "wait"},
                }
            ]
        }

    monkeypatch.setattr("orbit.run.harnesses.computer_use.ask", reply)
    harness = ComputerUseHarness(dialect="openai-responses")
    session = HarnessSession(episode_id="e", model="test", gateway_url="http://gateway", token="t")
    with pytest.raises(AgentError, match="malformed" if malformed else "dispatch"):
        await harness.rollout(Env(), session)
