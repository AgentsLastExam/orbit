"""Translating what the model asks for into what the guest dispatches.

A mistranslated click lands somewhere else and the trajectory stops describing what
happened, so each case here pins one shape of the computer-use tool's vocabulary.
"""

from __future__ import annotations

import asyncio
import json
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
            assert kwargs["message"][0].text == "finished"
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


def test_computer_tool_uses_native_claude_schema() -> None:
    native = _computer_tool()
    assert native["type"] == "computer_toolset_20260801"
    assert not {"name", "display_width_px", "display_height_px"} & native.keys()
    assert "configs" not in native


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
        assert "tool_choice" not in body
        if len(requests) == 1:
            block = {"type": "tool_use", "id": "click-1", "input": {"coordinate": [720, 450]}}
            if native:
                block.update(name="left_click", toolset_name="computer")
            else:
                block.update(name="click", input={"x": 720, "y": 450})
            return web.json_response({"content": [block]})
        if len(requests) == 2:
            block = {
                "type": "tool_use",
                "id": "shot-2",
                "name": "wait",
                "input": {"seconds": 1},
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
        chat = ComputerUseHarness(model).conversation()
        session = HarnessSession(
            episode_id="test", model=model, gateway_url=f"http://127.0.0.1:{port}", token="test"
        )
        async with ClientSession() as http:

            async def decide(observation):
                return chat.parse(
                    await ask(http, session, chat.path, chat.request(observation))
                ).actions

            actions = await decide(Observation(step=0, instruction="Click", screenshot_png=PNG))
            assert actions[0].coordinate == (500, 500)
            assert (await decide(Observation(step=1)))[0].type == (
                "screenshot" if native else "wait"
            )
            assert await decide(Observation(step=2, screenshot_png=PNG)) == []
        result = requests[1]["messages"][-1]["content"][0]
        assert result["tool_use_id"] == "click-1"
        assert result.get("toolset_name") == ("computer" if native else None)
        assert result["content"][0]["type"] == "text"
        result = requests[2]["messages"][-1]["content"][0]
        assert result["tool_use_id"] == "shot-2"
        assert result.get("toolset_name") == ("computer" if native else None)
        assert result["content"][-1]["source"]["media_type"] == "image/png"
    finally:
        await runner.cleanup()


def toolset_decision(content, screenshot=PNG):
    chat = ComputerUseHarness("claude-opus-5-5").conversation()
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
        [member("zoom", region=[0, 0, 1441, 20])],
        [member("zoom", region=[0, 0, 20, 20]), dict(member("wait", duration=1), id="b")],
        [member("left_click", coordinate=[1440, 0])],
        [member("left_click", coordinate=[10, 10], text="unknown")],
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

        async def step(self, batch, *, message, response_id, screenshot, calls):
            assert screenshot
            actions.append((list(batch), "".join(p.text or "" for p in message), response_id))
            return StepResult(
                observation=Observation(step=len(actions), screenshot_png=PNG + b"next"),
                terminated=not batch,
                info={"applied": len(batch)},
            )

    async def reply(http, session, path, payload):
        assert path == "/v1/responses"
        assert payload["model"] == "gpt-5.4"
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
            image = history[2]["output"][1]
        assert image["image_url"] != history[0]["content"][1]["image_url"]
        return {
            "id": "r2",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "done"}]}],
        }

    monkeypatch.setattr("orbit.run.harnesses.computer_use.ask", reply)
    harness = ComputerUseHarness(
        "gpt-5.4",
        dialect="openai-responses",
        settings={
            "native_cua": native,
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
    chat = ComputerUseHarness("gemini-3.5-flash", dialect="gemini").conversation()
    assert chat.path == "/v1beta/models/gemini-3.5-flash:generateContent"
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
    chat = ComputerUseHarness("gpt-5.4", dialect="openai-responses").conversation()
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
        {"settings": {"tools": "bad"}},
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
    harness = ComputerUseHarness("gpt-5.4", dialect="openai-responses")
    session = HarnessSession(episode_id="e", model="test", gateway_url="http://gateway", token="t")
    with pytest.raises(AgentError, match="malformed" if malformed else "dispatch"):
        await harness.rollout(Env(), session)


def function(name, call_id, **arguments):
    return {
        "type": "function",
        "id": call_id,
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


def completion(*calls, text="", tokens=100):
    return {
        "id": "response",
        "usage": {"total_tokens": tokens},
        "choices": [
            {
                "finish_reason": "tool_calls" if calls else "stop",
                "message": {"role": "assistant", "content": text, "tool_calls": list(calls)},
            }
        ],
    }


def chat_policy(**settings):
    return ComputerUseHarness("vision", dialect="openai-chat-completions", settings=settings)


@pytest.mark.parametrize(
    "settings",
    [
        {"image_overlap": 1},
        {"image_window": 0},
        {"image_window": 2, "image_overlap": 2},
        {"image_window": True},
        {"image_overlap": -1},
        {"image_format": "jpeg"},
        {"family": "ui-tars"},
        {"extra_tools": ["unknown"]},
        {"extra_tools": ["shell", "shell"]},
        {"compact_threshold": 0},
        {"compact_keep_turns": -1},
        {"compact_keep_turns": True},
        {"native_cua": "true"},
    ],
)
def test_invalid_context_or_tools(settings):
    with pytest.raises(ConfigError):
        chat_policy(**settings)


@pytest.mark.parametrize(
    "window, overlap, sizes",
    [
        (None, 0, [1, 2, 3, 4, 5, 6, 7]),
        (3, 0, [1, 2, 3, 1, 2, 3, 1]),
        (3, 1, [1, 2, 3, 2, 3, 2, 3]),
        (3, 2, [1, 2, 3, 3, 3, 3, 3]),
    ],
)
def test_chat_image_window_preserves_calls_and_text(window, overlap, sizes):
    chat = chat_policy(image_window=window, image_overlap=overlap).conversation()
    for step, size in enumerate(sizes):
        payload = chat.request(
            Observation(step=step, screenshot_png=PNG, instruction="Submit" if not step else None)
        )
        messages = payload["messages"]
        assert chat.frame_steps == tuple(range(step + 1 - size, step + 1))
        assert json.dumps(messages).count("data:image/png;base64,") == size
        assert messages[0]["content"][0]["text"].startswith("Submit")
        assert len(messages) == 3 * step + 1
        if step:
            assert messages[-2]["tool_call_id"] == "a"
            assert messages[-2]["content"] == [{"type": "text", "text": "accepted"}]
            assert messages[-1]["tool_call_id"] == "b"
            assert messages[-1]["content"][-1]["type"] == "image_url"
        decision = chat.parse(
            completion(function("click", "a", x=411, y=515), function("wait", "b", seconds=2))
        )
        assert decision.actions[0].coordinate == (411, 515)
        assert decision.actions[1].duration_ms == 2000


def test_lossless_webp_is_only_used_on_the_wire():
    import base64
    from io import BytesIO

    from PIL import Image

    source = Image.new("RGBA", (80, 80), (255, 12, 9, 0))
    source.putpixel((0, 0), (1, 2, 3, 255))
    buf = BytesIO()
    source.save(buf, "PNG")
    obs = Observation(step=0, screenshot_png=buf.getvalue())
    chat = chat_policy(image_format="webp").conversation()
    msg = chat.request(obs)["messages"][0]
    url = msg["content"][1]["image_url"]["url"]
    assert url.startswith("data:image/webp;base64,")
    im = Image.open(BytesIO(base64.b64decode(url.split(",", 1)[1])))
    assert im.convert("RGBA").tobytes() == source.tobytes()
    assert obs.screenshot_png == buf.getvalue()


def test_extra_tools_require_an_explicit_grant_and_unique_ids():
    cmd = function("shell", "a", command="whoami")
    with pytest.raises(AgentError):
        chat_policy().conversation().parse(completion(cmd))
    chat = chat_policy(extra_tools=["read_file", "shell"]).conversation()
    spec = chat.request(Observation(step=0, screenshot_png=PNG))
    assert [s["function"]["name"] for s in spec["tools"][-2:]] == ["read_file", "shell"]
    with pytest.raises(AgentError, match="duplicate"):
        chat.parse(completion(cmd, cmd))
    decision = chat.parse(
        completion(cmd, function("read_file", "b", path="report.txt", start_line=1))
    )
    assert [a.name for a in decision.actions] == ["shell", "read_file"]


def test_claude_maps_expanded_calls_failures_and_skips_to_their_ids():
    from orbit.core.env import ActionResult

    chat = ComputerUseHarness("claude-sonnet-5").conversation()
    chat.request(Observation(step=0, screenshot_png=PNG))
    decision = chat.parse(
        {
            "content": [
                member("key", text="Tab", repeat=2),
                dict(member("type", text="abc"), id="2"),
                dict(member("key", text="Return"), id="3"),
            ]
        }
    )
    assert [a.type for a in decision.actions] == ["key", "key", "type", "key"]
    results = tuple(
        ActionResult(ok=i < 2, text=text)
        for i, text in enumerate(("ok", "ok", "rejected", "skipped"))
    )
    turn = chat.request(Observation(step=1, screenshot_png=PNG, results=results))["messages"][-1][
        "content"
    ]
    assert [r["tool_use_id"] for r in turn] == ["tool-1", "2", "3"]
    assert [r.get("is_error", False) for r in turn] == [False, True, True]
    assert turn[1]["content"][0]["text"] == "rejected"
    assert "Not executed" in turn[2]["content"][0]["text"]
    assert [len(r["content"]) for r in turn] == [1, 1, 2]
    assert turn[-1]["content"][-1]["type"] == "image"


def test_responses_native_compaction_preserves_opaque_items_in_order():
    harness = ComputerUseHarness(
        "gpt-5.4", dialect="openai-responses", settings={"compact_threshold": 80000}
    )
    assert harness.native_compaction() == [{"type": "compaction", "compact_threshold": 80000}]
    chat = harness.conversation()
    chat.request(Observation(step=0, screenshot_png=PNG))
    output = [
        {"type": "compaction", "encrypted_content": "opaque"},
        {"type": "configuration_update"},
        {"type": "computer_call", "call_id": "a", "actions": [{"type": "wait"}]},
    ]
    chat.parse({"output": output})
    history = chat.request(Observation(step=1, screenshot_png=PNG))["input"]
    assert history[:-1] == output
    assert history[-1]["call_id"] == "a"
    assert chat.frame_steps == (1,)
    with pytest.raises(ConfigError):
        ComputerUseHarness("gpt-5.4", dialect="openai-responses", settings={"image_window": 2})


@pytest.mark.parametrize("bad_summary", [True, False])
async def test_orbit_compaction_keeps_task_and_current_frame_without_dispatching_summary(
    monkeypatch, bad_summary
):
    requests = []
    steps = []
    replacements = []

    class Env(TaskEnv):
        def compact(self, text, **kwargs):
            replacements.append((text, kwargs))

        async def reset(self, **kwargs):
            return Observation(step=0, instruction="original goal", screenshot_png=PNG)

        async def step(self, actions, **kwargs):
            steps.append(kwargs)
            return StepResult(
                observation=Observation(step=1, screenshot_png=PNG + b"next"),
                terminated=not actions,
                info={"applied": len(actions)},
            )

    async def ask(http, session, path, payload):
        assert path == "/v1/chat/completions" and payload["model"] == "vision"
        requests.append(payload)
        if len(requests) == 1:
            return completion(function("click", "a", x=100, y=100))
        if len(requests) == 2:
            assert payload["tool_choice"] == "none"
            assert payload["messages"][-2]["tool_call_id"] == "a"
            if bad_summary:
                return completion(function("wait", "b", seconds=1))
            return dict(completion(text="clicked once"), id="summary")
        assert "tools" in payload
        assert len(payload["messages"]) == 3
        assert payload["messages"][-1]["tool_call_id"] == "a"
        assert json.dumps(payload["messages"]).count("data:image/") == 1
        prompt = payload["messages"][0]["content"][0]["text"]
        assert "original goal" in prompt and "clicked once" in prompt
        return completion(text="done")

    monkeypatch.setattr("orbit.run.harnesses.computer_use.ask", ask)
    session = HarnessSession(
        episode_id="e", model="vision", gateway_url="http://gateway", token="t"
    )
    run = chat_policy(compact_threshold=100).rollout(Env(), session)
    if bad_summary:
        with pytest.raises(AgentError, match="text-only"):
            await run
        assert len(steps) == 1
    else:
        await run
        assert len(steps) == 2
        assert replacements == [
            (
                requests[-1]["messages"][0]["content"][0]["text"],
                {
                    "retained": [1],
                    "response_id": "summary",
                },
            )
        ]
        assert steps[0]["calls"][0].arguments == {"x": 100, "y": 100}


def test_chat_grid_includes_boundary_and_rejects_outside_points():
    chat = chat_policy().conversation()
    action = chat.parse(completion(function("click", "a", x=1000, y=0))).actions[0]
    assert action.coordinate == (1000, 0)
    with pytest.raises(AgentError, match="grid"):
        chat.parse(completion(function("click", "a", x=1001, y=0)))


def test_responses_multiple_functions_share_one_final_frame():
    chat = ComputerUseHarness(
        dialect="openai-responses",
        settings={"native_cua": False, "extra_tools": ["shell"], "image_window": 1},
    ).conversation()
    initial = chat.request(Observation(step=0, screenshot_png=PNG, instruction="Do it"))
    assert initial.get("parallel_tool_calls", True)
    output = [
        {
            "type": "function_call",
            "name": "shell",
            "call_id": "a",
            "arguments": '{"command":"whoami"}',
        },
        {"type": "function_call", "name": "wait", "call_id": "b", "arguments": '{"seconds":2}'},
    ]
    decision = chat.parse({"output": output})
    assert decision.actions[-1].duration_ms == 2000
    history = chat.request(Observation(step=1, screenshot_png=PNG))["input"]
    assert [r["call_id"] for r in history[-2:]] == ["a", "b"]
    assert len(history[-2]["output"]) == 1
    assert history[-1]["output"][-1]["type"] == "input_image"
    assert json.dumps(history).count("data:image/png") == 1


async def test_compaction_negotiates_only_a_schema_rejection_and_retains_toolset():

    requests = []

    async def endpoint(request):
        payload = await request.json()
        requests.append(payload)
        if len(requests) == 1:
            assert request.headers["anthropic-beta"] == "compact-2026-01-12"
            assert payload["context_management"]["edits"][0]["trigger"]["value"] == 50000
            return web.json_response(
                {"error": {"message": "unsupported context_management"}}, status=400
            )
        assert "anthropic-beta" not in request.headers and "context_management" not in payload
        if len(requests) == 2:
            return web.json_response(
                {
                    "id": "r1",
                    "content": [member("wait", duration=1)],
                    "usage": {"input_tokens": 1000, "cache_read_input_tokens": 49000},
                }
            )
        if len(requests) == 3:
            assert payload["tools"] == requests[0]["tools"]
            assert payload["tool_choice"] == {"type": "none"}
            return web.json_response({"id": "s", "content": [{"type": "text", "text": "waited"}]})
        assert "waited" in payload["messages"][0]["content"][0]["text"]
        return web.json_response({"id": "r2", "content": [{"type": "text", "text": "done"}]})

    class Env(TaskEnv):
        async def reset(self, **kwargs):
            return Observation(step=0, instruction="start", screenshot_png=PNG)

        async def step(self, actions, **kwargs):
            return StepResult(
                observation=Observation(step=1, screenshot_png=PNG),
                terminated=not actions,
                info={"applied": len(actions)},
            )

    app = web.Application()
    app.router.add_post("/v1/messages", endpoint)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        session = HarnessSession(
            episode_id="e",
            model="claude",
            gateway_url=f"http://127.0.0.1:{runner.addresses[0][1]}",
            token="t",
        )
        await ComputerUseHarness("claude-sonnet-5", settings={"compact_threshold": 50000}).rollout(
            Env(), session
        )
    finally:
        await runner.cleanup()
    assert len(requests) == 4


def test_responses_summary_disables_tool_calls():
    from orbit.run.harnesses.computer_use import summary_request

    assert (
        summary_request({"input": [], "tools": [{"type": "computer"}]}, "openai-responses")[
            "tool_choice"
        ]
        == "none"
    )


_LOOKUP = {
    "name": "lookup",
    "description": "Look up an order",
    "parameters": {"id": "string", "limit": "integer"},
    "argv": ["/opt/lookup", "--json"],
}


@pytest.mark.parametrize(
    "dialect", ["anthropic", "gemini", "openai-responses", "openai-chat-completions"]
)
def test_general_actions_and_extra_tools_on_each_api(dialect):
    from orbit.core.taskspec import OperatingSystem

    harness = ComputerUseHarness(
        "claude" if dialect == "anthropic" else "vision",
        dialect=dialect,
        settings={"native_cua": False, "extra_tools": [_LOOKUP]},
    )
    chat = harness.conversation()
    payload = chat.request(Observation(step=0, screenshot_png=PNG))
    specs = payload["tools"]
    if dialect == "gemini":
        assert len(specs) == 1
        specs = specs[0]["functionDeclarations"]
    elif dialect == "openai-chat-completions":
        specs = [s["function"] for s in specs]
    names = [s["name"] for s in specs]
    assert "click" in names and "computer_use" not in names
    pixel = dialect in ("anthropic", "openai-responses")
    coords = {"x": 720, "y": 450} if pixel else {"x": 500, "y": 500}
    assert chat.function("click", "a", coords).actions[0].coordinate == (500, 500)
    assert names[-1] == "lookup" and "argv" not in json.dumps(specs)
    args = {"id": "$(echo literal)", "limit": 3}
    call = chat.function("lookup", "b", args).actions[0]
    argv = harness.extra_tools["lookup"](call, OperatingSystem.LINUX)
    assert argv[:-1] == _LOOKUP["argv"]
    assert json.loads(argv[-1]) == args


@pytest.mark.parametrize(
    "bad",
    [
        "python",
        dict(_LOOKUP, name="click"),
        dict(_LOOKUP, name="shell"),
        dict(_LOOKUP, name="computer"),
        dict(_LOOKUP, argv=[]),
        dict(_LOOKUP, name="Bad name"),
        dict(_LOOKUP, parameters={"value": "any"}),
    ],
)
def test_invalid_or_ambiguous_tool_configuration_fails_before_launch(bad):
    with pytest.raises(ConfigError):
        chat_policy(extra_tools=[bad])


@pytest.mark.parametrize(
    "args",
    [
        {"id": "a"},
        {"id": 3, "limit": 2},
        {"id": "a", "limit": True},
        {"id": "a", "limit": 1, "argv": ["other"]},
    ],
)
def test_configured_tool_enforces_argument_shape(args):
    chat = chat_policy(extra_tools=[_LOOKUP]).conversation()
    with pytest.raises(AgentError):
        chat.parse(completion(function("lookup", "x", **args)))


def test_qwen4_uses_orbit_functions_with_the_full_coordinate_grid():
    chat = ComputerUseHarness(
        "Qwen/Qwen4-35B-A3B",
        dialect="openai-chat-completions",
        settings={"extra_tools": ["write_file"]},
    ).conversation()
    request = chat.request(Observation(step=0, screenshot_png=PNG))
    names = {tool["function"]["name"] for tool in request["tools"]}
    assert {"click", "zoom", "scroll", "write_file"} <= names
    assert "0-1000" in chat.prompt
    click, command = chat.parse(
        completion(
            function("click", "a", x=1000, y=500),
            function("write_file", "b", path="report.txt", content="ok"),
        )
    ).actions
    assert click.coordinate == (1000, 500)
    assert command.name == "write_file"


def test_gemini_compaction_preserves_only_the_last_signed_turn_and_original_goal():
    from orbit.run.harnesses.computer_use import summary_request

    chat = ComputerUseHarness(
        "gemini", dialect="gemini", settings={"native_cua": False, "image_window": 2}
    ).conversation()
    chat.request(Observation(step=0, instruction="exact goal", screenshot_png=PNG))
    for step in (1, 2):
        start = len(chat.history)
        turn = {
            "role": "model",
            "parts": [
                {
                    "thoughtSignature": f"signature-{step}",
                    "functionCall": {"id": str(step), "name": "wait", "args": {"seconds": 1}},
                }
            ],
        }
        chat.parse({"candidates": [{"content": turn}]})
        payload = chat.request(Observation(step=step, screenshot_png=PNG))
        request = summary_request(payload, "gemini")
        assert "tools" not in request and "tools" in payload
        chat.turns.append((start, step))
        chat.compact(f"notes-{step}")
        header, assistant, result = payload["contents"]
        assert "exact goal" in header["parts"][0]["text"]
        assert f"notes-{step}" in header["parts"][0]["text"]
        assert f"notes-{step - 1}" not in header["parts"][0]["text"]
        assert assistant == turn
        assert result["parts"][0]["functionResponse"]["id"] == str(step)
        assert chat.frame_steps == (step,)
        assert json.dumps(payload).count("inlineData") == 1


@pytest.mark.parametrize(
    ("model", "dialect", "expected"),
    [
        ("Qwen/Qwen4-35B-A3B", "openai-chat-completions", False),
        ("claude-sonnet-5", "anthropic", True),
        ("gemini-3.5-flash", "gemini", True),
        ("gemini-3-flash-preview", "gemini", False),
        ("gpt-5.4", "openai-responses", True),
        ("gpt-4o", "openai-responses", False),
        ("generic", "gemini", False),
        ("generic", "openai-responses", False),
        ("qwen4", "anthropic", False),
    ],
)
def test_native_cua_is_scoped_to_model_and_api(model, dialect, expected):
    assert ComputerUseHarness(model, dialect=dialect).conversation().native is expected
    for value in (True, False):
        h = ComputerUseHarness(model, dialect=dialect, settings={"native_cua": value})
        assert h.conversation().native is (expected and value)


@pytest.mark.parametrize(("keep", "window"), [(0, 1), (1, None), (2, 1), (2, 2), (3, None)])
def test_keep_complete_batches_without_resurrecting_evicted_images(keep, window):
    chat = chat_policy(compact_keep_turns=keep, image_window=window).conversation()
    chat.request(Observation(step=0, instruction="goal", screenshot_png=PNG))
    for i in range(1, 7):
        chat.turns.append((len(chat.history), i))
        chat.parse(
            completion(
                function("click", f"click-{i}", x=1, y=2), function("wait", f"wait-{i}", seconds=1)
            )
        )
        req = chat.request(Observation(step=i, screenshot_png=PNG))
        before = chat.frame_steps
        chat.compact(f"note-{i}")
        assert chat.frame_steps == tuple(n for n in before if n > max(0, i - keep))
        messages = req["messages"]
        assert len(messages) == 1 + 3 * min(i, keep)
        assert [m["tool_call_id"] for m in messages if m["role"] == "tool"] == [
            f"{name}-{n}" for n in range(max(1, i - keep + 1), i + 1) for name in ("click", "wait")
        ]
        assert json.dumps(messages).count("data:image/") == len(chat.frame_steps)
        assert f"note-{i - 1}" not in json.dumps(messages)


def test_claude_keeps_the_native_boundary_only_when_it_has_a_summary():
    chat = ComputerUseHarness("claude-sonnet-5").conversation()
    chat.request(Observation(step=0, instruction="task", screenshot_png=PNG))
    for i, summary in enumerate((None, "Done once."), 1):
        block = {"type": "compaction", "content": summary}
        reply = {"content": [block, dict(member("wait", duration=1), id=str(i))]}
        chat.parse(reply)
        assert chat.native_compacted == bool(summary)
        request = chat.request(Observation(step=i, screenshot_png=PNG))
        if i == 1:
            assert chat.frame_steps == (0, 1)
        else:
            assert request["messages"][0] == {"role": "assistant", "content": reply["content"]}
            assert request["messages"][1]["content"][0]["tool_use_id"] == "2"
            assert chat.frame_steps == (2,)
    chat.parse({"content": [{"type": "text", "text": "done"}]})
    assert not chat.native_compacted


def test_orbit_cua_functions_only_offer_dispatchable_actions():
    chat = chat_policy().conversation()
    assert {spec["name"] for spec in chat.schemas()} == {
        "click",
        "double_click",
        "right_click",
        "middle_click",
        "triple_click",
        "back_click",
        "forward_click",
        "terminate",
        "zoom",
        "move",
        "drag",
        "scroll",
        "type",
        "keypress",
        "key_down",
        "key_up",
        "hold_key",
        "mouse_down",
        "mouse_up",
        "cursor_position",
        "wait",
        "screenshot",
    }
    args = dict(start_x=1, start_y=2, end_x=20, end_y=30, button="right")
    decision = chat.parse(
        completion(
            function("middle_click", "1", x=5, y=4),
            function("triple_click", "2", x=30, y=7),
            function("drag", "3", **args),
            function("screenshot", "4"),
        )
    )
    middle, triple, drag, capture = decision.actions
    assert (middle.button, triple.clicks, drag.button, capture.type) == (
        "middle",
        3,
        "right",
        "screenshot",
    )
    with pytest.raises(AgentError, match="drag button"):
        chat.parse(completion(function("drag", "5", **dict(args, button="unknown"))))


@pytest.mark.parametrize("keep", [None, 0, 1, 3, 10])
@pytest.mark.parametrize("window", [None, 2])
async def test_visible_context_can_be_read_with_only_atif_and_blobs(
    tmp_path, monkeypatch, keep, window
):
    import base64

    from orbit.core.errors import IncompleteTrainingDataError
    from orbit.core.trajectory import TrajectoryBuilder, agent_metadata, text_of
    from orbit.run.envs import SandboxEnv
    from orbit.run.exporters import computer_use_samples
    from orbit.run.recording import BlobStore

    class Sandbox:
        n = 0

        async def screenshot(self):
            self.n += 1
            # The last two captures are identical. Both positions are significant.
            return PNG + bytes([min(self.n, 4)])

        async def inject_input(self, actions):
            return len(actions)

    expected = []
    headers = []
    calls = []

    async def endpoint(http, session, path, payload):
        if payload.get("tool_choice") == "none":
            return completion(text=f"note {len(expected)}")
        headers.append(payload["messages"][0]["content"][0]["text"])
        calls.append([m["tool_call_id"] for m in payload["messages"] if m["role"] == "tool"])
        images = [
            base64.b64decode(part["image_url"]["url"].split(",")[1])
            for m in payload["messages"]
            if m["role"] != "assistant"
            for part in m["content"]
            if part["type"] == "image_url"
        ]
        expected.append(images)
        if len(expected) == 5:
            return completion(text="done")
        # Some endpoints reuse the call ID in a later response.
        response = completion(function("click", "same-id", x=10, y=20))
        response["choices"][0]["message"]["reasoning_content"] = f"turn {len(expected)}"
        return response

    monkeypatch.setattr("orbit.run.harnesses.computer_use.ask", endpoint)
    harness = chat_policy(
        image_window=window,
        image_overlap=1 if window else 0,
        compact_keep_turns=keep if keep is not None else 1,
        compact_threshold=100 if keep is not None else None,
    )
    builder = TrajectoryBuilder(
        agent=agent_metadata(name=harness.name, version=harness.version()), trajectory_id="root"
    )
    builder.add(source="user", content="goal")
    env = SandboxEnv(Sandbox(), instruction="goal", trajectory=builder, blobs=BlobStore(tmp_path))
    session = HarnessSession(episode_id="e", model="vision", gateway_url="http://gw", token="t")
    await harness.rollout(env, session)
    record = builder.build()

    raw = record.to_jsonl()
    assert b"model_input" not in raw and b"base64" not in raw
    (tmp_path / "trajectory.jsonl").write_bytes(raw)
    samples = list(computer_use_samples(tmp_path))
    assert len(samples) == len(expected) == 5
    assert len({a.action_id for step in record.root.steps for a in step.actions}) == 4
    assert sum(len(step.actions) for step in record.root.steps) == 4
    assert len(list((tmp_path / "blobs/image").iterdir())) == 4
    for turn, (sample, images, header, ids) in enumerate(
        zip(samples, expected, headers, calls, strict=True), 1
    ):
        assert not sample.target.extensions and not sample.target.metrics
        assert all(not a.output and a.errored is None for a in sample.target.actions)
        if sample.target.actions:
            thought, marker = sample.target.content
            assert thought.reasoning.text == f"turn {turn}"
            assert marker.action_id == sample.target.actions[0].action_id == "same-id"
        assert text_of(sample.context[0]) == header
        assert [a.action_id for s in sample.context for a in s.actions] == ids
        assert [
            (tmp_path / part.source.uri).read_bytes()
            for step in sample.context
            for parts in (step.content, *(a.output for a in step.actions))
            for part in parts
            if part.type == "image"
        ] == images
    if keep is None or keep >= 2:
        assert expected[-1][-2] == expected[-1][-1]
    next((tmp_path / "blobs/image").iterdir()).write_bytes(b"changed")
    with pytest.raises(IncompleteTrainingDataError, match="corrupt"):
        list(computer_use_samples(tmp_path))


@pytest.mark.parametrize("opaque", [True, False])
async def test_native_boundary_follows_the_decision_and_preserves_call_groups(
    tmp_path, monkeypatch, opaque
):
    from orbit.core.errors import IncompleteTrainingDataError
    from orbit.core.trajectory import TrajectoryBuilder, agent_metadata
    from orbit.run.envs import SandboxEnv
    from orbit.run.exporters import computer_use_samples
    from orbit.run.recording import BlobStore

    class Sandbox:
        async def screenshot(self):
            return PNG

        async def inject_input(self, actions):
            assert [a.type for a in actions] == ["key", "key", "type"]
            return 2

    boundary = {"type": "compaction"}
    boundary["encrypted_content" if opaque else "content"] = "replacement"
    blocks = [boundary, member("key", text="Tab", repeat=2), dict(member("type", text="a"), id="b")]

    async def endpoint(http, session, path, payload):
        if len(payload["messages"]) == 1:
            return {"content": blocks}
        assert payload["messages"][0]["content"] == blocks
        assert payload["messages"][-1]["content"][1]["is_error"]
        return {"content": [{"type": "text", "text": "done"}]}

    monkeypatch.setattr("orbit.run.harnesses.computer_use.ask", endpoint)
    harness = ComputerUseHarness("claude-sonnet-5", settings={"compact_threshold": 50000})
    builder = TrajectoryBuilder(
        agent=agent_metadata(name=harness.name, version=harness.version()), trajectory_id="root"
    )
    builder.add(source="user", content="goal")
    env = SandboxEnv(Sandbox(), instruction="goal", trajectory=builder, blobs=BlobStore(tmp_path))
    session = HarnessSession(
        episode_id="e", model=harness.model, gateway_url="http://gw", token="t"
    )
    await harness.rollout(env, session)
    record = builder.build()
    (tmp_path / "trajectory.jsonl").write_bytes(record.to_jsonl())
    prompt, first, decision, change, final = record.root.steps
    assert change.source == "system" and not change.metrics
    assert change.compaction.boundary == "replace"
    assert (change.compaction.step_id_start, change.compaction.step_id_end) == (1, 2)
    assert [a.extension.data["type"] for a in decision.actions[0].canonical.multi.actions] == [
        "key",
        "key",
    ]
    assert decision.actions[1].errored is True
    assert [tool.name for tool in record.root.trajectory.agent.tools] == [
        "computer_toolset_20260801"
    ]
    samples = computer_use_samples(tmp_path)
    sample = next(samples)
    assert sample.context == (prompt, first)
    assert [c.action_id for c in sample.target.actions] == ["tool-1", "b"]
    assert sample.target.actions[0].arguments == {"text": "Tab", "repeat": 2}
    assert all(not c.output and not c.extensions for c in sample.target.actions)
    if opaque:
        assert change.compaction.summary is None
        with pytest.raises(IncompleteTrainingDataError, match="opaque"):
            next(samples)
    else:
        assert change.compaction.summary == "replacement"
        (last,) = samples
        assert last.context == (change, decision)
        assert last.target.content == final.content


def test_desktop_functions_hold_inputs_and_validate_requests():
    chat = chat_policy().conversation()
    calls = chat.parse(
        completion(
            function("key_down", "a", keys=["Control_L"]),
            function("mouse_down", "b", button="right"),
            function("move", "c", x=5, y=50),
            function("mouse_up", "d", button="right"),
            function("hold_key", "e", keys=["ctrl", "a"], seconds=0.25),
            function("key_up", "f", keys=["ctrl"]),
            function("cursor_position", "g"),
        )
    ).actions
    assert [a.type for a in calls] == [
        "key_down",
        "mouse_down",
        "move",
        "mouse_up",
        "hold_key",
        "key_up",
        "cursor_position",
    ]
    assert calls[0].keys == calls[5].keys == ("ctrl",)
    assert calls[1].button == calls[3].button == "right"
    assert calls[4].duration_ms == 250
    assert calls[6].cursor_size is None
    for name, args in [
        ("mouse_down", {"button": "unknown"}),
        ("key_up", {"keys": []}),
        ("hold_key", {"keys": ["a"], "seconds": 301}),
    ]:
        with pytest.raises(AgentError):
            chat.function(name, "a", args)


def test_claude_and_gemini_preserve_native_input_semantics():
    from orbit.run.harnesses.computer_use.gemini import actions

    assert toolset_decision([member("cursor_position")])[0].cursor_size == (1440, 900)
    held = toolset_decision([member("hold_key", text="ctrl+x", duration=0.5)])[0]
    assert (held.type, held.keys, held.duration_ms) == ("hold_key", ("ctrl", "x"), 500)
    assert toolset_decision([member("triple_click", coordinate=[30, 60])])[0].clicks == 3
    assert toolset_decision([member("middle_click", coordinate=[30, 60])])[0].button == "middle"
    for direction in ("down", "up"):
        mouse = "mouse_" + direction
        assert [a.type for a in toolset_decision([member("left_" + mouse)])] == [mouse]
        move, press = actions({"name": mouse, "args": {"x": 450, "y": 510}})
        assert (move.type, move.coordinate, press.type, press.button) == (
            "move",
            (450, 510),
            mouse,
            "left",
        )
        key = "key_" + direction
        assert actions({"name": key, "args": {"key": "shift"}}) == [
            DesktopAction(type=key, keys=("shift",))
        ]


@pytest.mark.parametrize(
    "region",
    [None, [1, 2], [0, 0, 1, True], [0, 2, 1, 1], [-1, 0, 1, 1], [0, 0, 0, 1], [0, 0, 1001, 1]],
)
def test_invalid_zoom_is_rejected_before_dispatch(region):
    with pytest.raises(AgentError):
        chat_policy().conversation().function("zoom", "bad", {"region": region})


@pytest.mark.parametrize("native", [True, False])
async def test_zoom_crops_fresh_pixels_and_keeps_full_display_coordinates(tmp_path, native):
    import base64
    from io import BytesIO

    from PIL import Image

    from orbit.core.trajectory import TrajectoryBuilder, agent_metadata
    from orbit.run.envs import SandboxEnv
    from orbit.run.recording import BlobStore

    class Sandbox:
        count = 0

        async def screenshot(self):
            self.count += 1
            image = Image.new("RGB", (640, 480))
            image.paste((self.count, 120, 30), (320, 0, 640, 480))
            buf = BytesIO()
            image.save(buf, "PNG")
            return buf.getvalue()

    harness = ComputerUseHarness(settings={"native_cua": native, "image_window": 1})
    chat = harness.conversation()
    builder = TrajectoryBuilder(
        agent=agent_metadata(name="test", version="1"), trajectory_id="zoom"
    )
    env = SandboxEnv(
        Sandbox(),
        instruction="goal",
        trajectory=builder,
        blobs=BlobStore(tmp_path),
        screenshot_size=harness.screenshot_size,
    )
    chat.request(await env.reset(screenshot=True))
    for n in (1, 2):
        call = member("zoom", region=[320, 0, 640, 480])
        if not native:
            del call["toolset_name"]
        decision = chat.parse({"content": [dict(call, id=f"z{n}")]})
        assert decision.actions == [
            DesktopAction(type="zoom", coordinate=(500, 0), to=(1000, 1000))
        ]
        result = await env.step(decision.actions, calls=decision.calls, screenshot=True)
        assert not result.observation.results
        request = chat.request(result.observation)
        assert chat.size == (640, 480) and chat.frame_steps == (n,)
        tool = request["messages"][-1]["content"][0]
        assert tool["tool_use_id"] == f"z{n}"
        data = base64.b64decode(tool["content"][-1]["source"]["data"])
        recorded = builder.steps[-1].actions[0].output[-1].source
        assert data == (tmp_path / recorded.uri).read_bytes()
        with Image.open(BytesIO(data)) as image:
            assert image.size == (320, 480)
            assert image.getpixel((0, 0)) == (n + 1, 120, 30)
    if native:
        follow = chat.parse({"content": [member("left_click", coordinate=[480, 120])]})
        assert follow.actions[0].coordinate == (750, 250)
    else:
        assert chat.function("click", "f", {"x": 480, "y": 120}).actions[0].coordinate == (750, 250)


def test_zoom_is_available_on_every_general_function_dialect():
    for dialect in ("openai-chat-completions", "gemini", "anthropic", "openai-responses"):
        chat = ComputerUseHarness("model", dialect=dialect).conversation()
        chat.request(Observation(step=0, screenshot_png=PNG))
        region = [720, 450, 1440, 900] if chat.pixel_functions else [500, 500, 1000, 1000]
        assert chat.function("zoom", "z", {"region": region}).actions == [
            DesktopAction(type="zoom", coordinate=(500, 500), to=(1000, 1000))
        ]


def test_large_claude_screens_meet_both_image_limits():
    from orbit.run.harnesses.computer_use.anthropic import fit_screenshot

    assert fit_screenshot(1920, 1080) == (1920, 1080)
    for w, h in [(3840, 2160), (2560, 1600), (1920, 2400), (7680, 1080)]:
        x, y = fit_screenshot(w, h)
        assert max(x, y) <= 2576
        assert ((x + 27) // 28) * ((y + 27) // 28) <= 4784
        assert x / y == pytest.approx(w / h, rel=0.005)


def test_responses_preserves_the_drag_path_held_keys_wheel_buttons_and_both_scroll_axes():
    chat = ComputerUseHarness("gpt-5.4", dialect="openai-responses").conversation()
    chat.request(Observation(step=0, screenshot_png=PNG))
    batch = [
        {
            "type": "drag",
            "keys": ["Control"],
            "path": [{"x": 0, "y": 0}, {"x": 720, "y": 450}, {"x": 144, "y": 90}],
        },
        {
            "type": "scroll",
            "x": 720,
            "y": 450,
            "scroll_x": -200,
            "scroll_y": 300,
            "keys": ["Shift"],
        },
        *[{"type": "click", "x": 72, "y": 45, "button": b} for b in ("wheel", "back", "forward")],
    ]
    decision = chat.parse({"output": [{"type": "computer_call", "call_id": "c", "actions": batch}]})
    drag, x, y, *clicks = decision.actions
    assert drag.via == ((500, 500),) and drag.keys == ("ctrl",)
    assert drag.coordinate == (0, 0) and drag.to == (100, 100)
    assert (x.direction, x.amount, y.direction, y.amount) == ("left", 2, "down", 3)
    assert x.keys == y.keys == ("Shift",)
    assert [a.button for a in clicks] == ["middle", "back", "forward"]
    assert decision.calls[0].arguments["actions"] == batch


@pytest.mark.parametrize(
    "name",
    [
        "left_click",
        "right_click",
        "middle_click",
        "triple_click",
        "double_click",
        "left_click_drag",
        "scroll",
    ],
)
def test_claude_scopes_modifiers_to_the_mouse_gesture(name):
    args = {"coordinate": [14, 28], "text": "ctrl+shift"}
    if name == "scroll":
        args.update(scroll_direction="down", scroll_amount=2)
    if name == "left_click_drag":
        args["start_coordinate"] = [1, 2]
    assert toolset_decision([member(name, **args)])[0].keys == ("ctrl", "shift")


@pytest.mark.parametrize(
    ("text", "keys"),
    [("1", ("1",)), ("-", ("-",)), ("ctrl+-", ("ctrl", "-")), ("ctrl++", ("ctrl", "+"))],
)
def test_claude_preserves_literal_keys(text, keys):
    assert toolset_decision([member("key", text=text)])[0].keys == keys


def test_general_termination_reports_status_without_dispatch_or_verifier_override():
    chat = chat_policy().conversation()
    end = function("terminate", "last", status="failure")
    decision = chat.parse(completion(end))
    assert not decision.actions and decision.calls[0].terminal == "failure"
    with pytest.raises(AgentError, match="only call"):
        chat.parse(completion(function("click", "a", x=1, y=2), end))
    with pytest.raises(AgentError, match="termination status"):
        chat.function("terminate", "bad", {"status": "unknown"})


@pytest.mark.parametrize("dialect", ["openai-responses", "gemini"])
async def test_native_actions_keep_signatures_and_do_not_invent_provider_ids(tmp_path, dialect):
    from orbit.core.trajectory import ORBIT, TrajectoryBuilder, agent_metadata
    from orbit.run.envs import SandboxEnv
    from orbit.run.exporters import computer_use_samples
    from orbit.run.recording import BlobStore

    class Sandbox:
        async def screenshot(self):
            return PNG

        async def inject_input(self, actions):
            return len(actions)

    gemini = dialect == "gemini"
    model = "gemini-3.5-flash" if gemini else "gpt-5.4"
    harness = ComputerUseHarness(model, dialect=dialect, settings={"extra_tools": ["read_file"]})
    chat = harness.conversation()
    builder = TrajectoryBuilder(
        agent=agent_metadata(name=harness.name, version=harness.version()), trajectory_id="root"
    )
    builder.add(source="user", content="goal")
    env = SandboxEnv(Sandbox(), instruction="goal", trajectory=builder, blobs=BlobStore(tmp_path))
    request = chat.request(await env.reset(screenshot=True))
    env.record_prompt(chat.prompt, chat.definitions(request["tools"]))
    native, extra = builder.agent.tools
    assert extra.name == "read_file" and "path" in extra.input_schema["properties"]
    if gemini:
        assert native.name == "computerUse"
        assert native.extensions[ORBIT]["environment"] == "ENVIRONMENT_DESKTOP"
        decision = chat.parse(
            {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {
                                    "thoughtSignature": "signed",
                                    "functionCall": {
                                        "name": "type",
                                        "args": {"text": "abc", "press_enter": True},
                                    },
                                },
                                {"text": "sent"},
                            ],
                        }
                    }
                ]
            }
        )
    else:
        assert native.name == "computer" and extra.extensions[ORBIT]["strict"]
        decision = chat.parse(
            {
                "output": [
                    {"type": "reasoning", "encrypted_content": "signed"},
                    {
                        "type": "computer_call",
                        "call_id": "a",
                        "actions": [
                            {"type": "type", "text": "abc"},
                            {"type": "keypress", "keys": ["Return"]},
                        ],
                    },
                    {"type": "message", "content": [{"type": "output_text", "text": "sent"}]},
                ]
            }
        )
    result = await env.step(
        decision.actions, calls=decision.calls, message=decision.content, screenshot=True
    )
    request = chat.request(result.observation)
    if gemini:
        assert "id" not in request["contents"][-1]["parts"][0]["functionResponse"]
    await env.step([], message="done")
    (tmp_path / "trajectory.jsonl").write_bytes(builder.build().to_jsonl())
    first, final = computer_use_samples(tmp_path)
    prior = final.context[-1]
    thought, marker, text = prior.content
    assert thought.reasoning.signature == "signed" and text.text == "sent"
    assert first.target.content == prior.content
    (action,) = prior.actions
    assert marker.action_id == action.action_id
    assert [a.extension.data["type"] for a in action.canonical.multi.actions] == ["type", "key"]
    assert [p.type for p in action.output] == (["text", "image"] if gemini else ["image"])
    assert not first.target.actions[0].output
