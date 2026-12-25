from __future__ import annotations

import base64
import json
from pathlib import Path, PurePosixPath

import pytest
from tests.unit.test_cli_harnesses import FakeSandbox, resources, session

from orbit.core.config import load_run_config
from orbit.core.errors import AgentError, ConfigError, HarnessLimitError
from orbit.core.harness import EffectiveAgentResources, ResolvedMcpServer, TrajectoryParseContext
from orbit.core.taskspec import StreamableHttpMcpServer
from orbit.core.testkit import AutonomousHarnessConformance
from orbit.core.trajectory import ORBIT, text_of
from orbit.run.cli.tasks import PRESET_DIR
from orbit.run.harnesses.qwen_code import QwenCodeHarness
from orbit.run.recording import BlobStore
from orbit.run.solver import build_harness

pytestmark = pytest.mark.unit

SESSION_ID = "session-1"
PROJECT = ".qwen-orbit/projects/project-1"
CHAT = f"{PROJECT}/chats/{SESSION_ID}.jsonl"
CHILD = f"{PROJECT}/subagents/{SESSION_ID}/agent-child-1"
SETTINGS = "/home/agent/.qwen-orbit/system-settings.json"
PROMPTS = ("delegate", "second")


def test_preset_is_complete_and_uses_chat_completions() -> None:
    config = load_run_config(preset_path=PRESET_DIR / "qwen-code.toml")
    harness = build_harness(config)

    assert isinstance(harness, QwenCodeHarness)
    assert harness.gateway_dialect == "openai-chat-completions"
    assert config.agent.version == harness.default_version
    assert set(config.agent.settings) == set(harness.settings_type.model_fields)


@pytest.mark.parametrize(
    "settings",
    [
        {"max_turns": 3},
        {"max_session_turns": 0},
        {"max_session_turns": -1},
        {"max_session_turns": False},
        {"reasoning_effort": "ultra"},
        {"context_window": 0},
        {"max_output_tokens": 0},
        {"auto_compact_threshold": 150000},
        {"context_window": 100000, "auto_compact_threshold": 150000},
        {"modalities": ["vision"]},
        {"modalities": ["image", "image"]},
    ],
)
def test_settings_are_strict(settings: dict[str, object]) -> None:
    with pytest.raises(ConfigError):
        QwenCodeHarness(settings=settings)


def test_unknown_gateway_dialect_fails() -> None:
    with pytest.raises(ConfigError, match="gateway dialect"):
        QwenCodeHarness(gateway_dialect="gemini")


@pytest.mark.parametrize(
    ("dialect", "protocol", "provider", "base_url", "wire_api"),
    [
        ("openai-chat-completions", "openai", "openai", "http://gateway/v1", None),
        ("openai-responses", "openai-responses", "openai", "http://gateway/v1", "responses"),
        ("anthropic", "anthropic", "anthropic", "http://gateway", None),
    ],
)
async def test_system_settings_route_the_model_through_the_gateway(
    tmp_path: Path,
    dialect: str,
    protocol: str,
    provider: str,
    base_url: str,
    wire_api: str | None,
) -> None:
    sandbox = FakeSandbox()
    harness = QwenCodeHarness(gateway_dialect=dialect)
    effective = resources(tmp_path)

    harness.validate_resources(effective)
    await harness.install_resources(sandbox, session(), effective)  # type: ignore[arg-type]

    rendered = sandbox.files[SETTINGS].decode()
    settings = json.loads(rendered)
    assert settings["security"]["auth"] == {"selectedType": protocol, "enforcedType": protocol}
    route = {"id": "test-model", "envKey": "ORBIT_GATEWAY_TOKEN", "baseUrl": base_url}
    if wire_api:
        route["wireApi"] = wire_api
    assert settings["modelProviders"] == {provider: [route]}
    assert settings["model"] == {"name": "test-model", "maxSessionTurns": -1}
    assert settings["mcpServers"] == {
        "task-proof": {
            "command": "python3",
            "args": ["/home/agent/server.py"],
            "env": {"PROOF_HOME": "/home/agent"},
        }
    }
    assert settings["privacy"] == {"usageStatisticsEnabled": False}
    assert settings["telemetry"] == {"enabled": False}
    assert "token" not in rendered.replace("TOKEN", "")
    assert sandbox.files["/home/agent/.qwen-orbit/system-defaults.json"] == b"{}\n"
    assert sandbox.uploads == [
        (str(effective.skills[0].path), "/home/agent/.qwen-orbit/skills/resource-proof")
    ]


async def test_native_controls_translate_totally() -> None:
    sandbox = FakeSandbox()
    harness = QwenCodeHarness(
        settings={
            "max_session_turns": 30,
            "reasoning_effort": "high",
            "context_window": 200000,
            "auto_compact_threshold": 150000,
            "max_output_tokens": 64000,
            "modalities": ["image", "pdf"],
        }
    )
    await harness.install_resources(sandbox, session(), EffectiveAgentResources())  # type: ignore[arg-type]
    settings = json.loads(sandbox.files[SETTINGS])
    assert settings["model"] == {
        "name": "test-model",
        "maxSessionTurns": 30,
        "reasoningEffort": "high",
    }
    assert settings["modelProviders"]["openai"][0]["generationConfig"] == {
        "contextWindowSize": 200000,
        "samplingParams": {"max_tokens": 64000},
        "modalities": {"image": True, "pdf": True},
    }
    assert settings["context"] == {"autoCompactThreshold": 0.75}

    sandbox = FakeSandbox()
    await QwenCodeHarness(settings={"max_session_turns": "default"}).install_resources(
        sandbox,  # type: ignore[arg-type]
        session(),
        EffectiveAgentResources(),
    )
    settings = json.loads(sandbox.files[SETTINGS])
    assert settings["model"] == {"name": "test-model"}
    assert "generationConfig" not in settings["modelProviders"]["openai"][0]
    assert "context" not in settings


async def test_http_mcp_servers_use_the_streamable_http_field() -> None:
    sandbox = FakeSandbox()
    remote = ResolvedMcpServer(
        name="remote",
        server=StreamableHttpMcpServer(
            name="remote", transport="streamable-http", url="https://mcp.example/mcp"
        ),
        source_layers=("run",),
        declared_sources=("remote",),
        digest="sha256:" + "e" * 64,
        reportable=True,
    )
    await QwenCodeHarness().install_resources(
        sandbox,  # type: ignore[arg-type]
        session(),
        EffectiveAgentResources(mcp_servers=(remote,), digest="sha256:" + "f" * 64),
    )
    settings = json.loads(sandbox.files[SETTINGS])
    assert settings["mcpServers"] == {"remote": {"httpUrl": "https://mcp.example/mcp"}}


async def test_command_reads_the_prompt_from_stdin_and_names_its_session() -> None:
    harness = QwenCodeHarness()
    launch = await harness.prepare_command(
        "/home/agent/.orbit-harness/prompt.md",
        FakeSandbox(),  # type: ignore[arg-type]
        session(),
        native_session_id=None,
    )
    assert launch.session_id is not None
    assert f"--session-id {launch.session_id}" in launch.script
    assert launch.script.endswith(" < /home/agent/.orbit-harness/prompt.md")
    assert launch.script.startswith("unset OPENAI_API_KEY OPENAI_BASE_URL ")
    assert "--approval-mode yolo" in launch.script
    assert launch.env["QWEN_HOME"] == "/home/agent/.qwen-orbit"
    assert launch.env["QWEN_RUNTIME_DIR"] == "/home/agent/.qwen-orbit"
    assert launch.env["QWEN_CODE_SYSTEM_SETTINGS_PATH"] == SETTINGS
    assert launch.env["QWEN_CODE_MODELS_DEV_REFRESH"] == "off"
    assert launch.env["QWEN_CODE_NO_RELAUNCH"] == "1"
    assert launch.env["ORBIT_GATEWAY_TOKEN"] == "token"

    resume = await harness.prepare_command(
        "/home/agent/.orbit-harness/prompt.md",
        FakeSandbox(),  # type: ignore[arg-type]
        session(),
        native_session_id=SESSION_ID,
    )
    assert resume.session_id == SESSION_ID
    assert f"--resume={SESSION_ID}" in resume.script
    assert "--session-id" not in resume.script


async def test_windows_command_uses_native_paths() -> None:
    command = await QwenCodeHarness().prepare_command(
        "C:/Users/Agent/.orbit-harness/prompt.md",
        FakeSandbox(stdout=r"C:\Windows\System32"),  # type: ignore[arg-type]
        session(home=r"C:\Users\Agent"),
        native_session_id=None,
    )
    assert command.env["QWEN_HOME"] == "C:/Users/Agent/.qwen-orbit"
    assert command.env["HOME"] == "C:/Users/Agent"
    assert command.script.endswith(" < C:/Users/Agent/.orbit-harness/prompt.md")


def stdout(reply: str) -> str:
    """One invocation's stdout, which ends in its result."""
    return json.dumps({"type": "result", "session_id": SESSION_ID, "result": reply}) + "\n"


def test_result_reading_uses_the_terminal_result() -> None:
    result = QwenCodeHarness().read_result(stdout("PARENT-DONE") + stdout("SECOND-DONE"))
    assert result.session_id == SESSION_ID
    assert result.final_message == "SECOND-DONE"
    assert result.error is None
    failed = QwenCodeHarness().read_result(
        json.dumps(
            {
                "type": "result",
                "subtype": "error_during_execution",
                "session_id": SESSION_ID,
                "is_error": True,
                "error": {"message": "[API Error: 400 refused]"},
            }
        )
        + "\n"
    )
    assert failed.error == "[API Error: 400 refused]"
    assert failed.final_message is None


@pytest.mark.parametrize(
    ("settings", "error"),
    [({}, AgentError), ({"max_session_turns": 2}, HarnessLimitError)],
)
async def test_native_failures_keep_the_cause(settings: dict[str, object], error: type) -> None:
    sandbox = FakeSandbox(53)
    sandbox.native_stderr = (
        b"Reached max session turns for this session. Increase the number of turns token\n"
    )
    with pytest.raises(error) as caught:
        await QwenCodeHarness(settings=settings).launch(
            "work",
            sandbox,  # type: ignore[arg-type]
            session(),
            timeout_sec=60,
        )
    if error is AgentError:
        assert "exit code 53" in str(caught.value)
        assert "token" not in str(caught.value)
    else:
        assert caught.value.limit == "max_session_turns"


def test_session_files_match_only_the_exact_session() -> None:
    harness = QwenCodeHarness()
    assert harness.is_session_file(PurePosixPath(CHAT), SESSION_ID)
    assert harness.is_session_file(PurePosixPath(f"{CHILD}.jsonl"), SESSION_ID)
    assert not harness.is_session_file(PurePosixPath(CHAT), SESSION_ID[:-1])
    assert not harness.is_session_file(PurePosixPath(f"{PROJECT}/meta.json"), SESSION_ID)
    assert not harness.is_session_file(
        PurePosixPath(f"{PROJECT}/chats/x/{SESSION_ID}.jsonl"), SESSION_ID
    )


def context(logs: Path, tmp_path: Path, **updates: object) -> TrajectoryParseContext:
    values: dict[str, object] = {
        "episode_id": "episode",
        "trajectory_id": "trajectory",
        "instruction": PROMPTS[0],
        "logs_dir": logs,
        "model": "scripted-model",
        "agent_version": "0.26.1",
        "blobs": BlobStore(tmp_path / "episode"),
        "session_id": SESSION_ID,
    }
    return TrajectoryParseContext(**(values | updates))  # type: ignore[arg-type]


def write_jsonl(path: Path, records: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records))


def write_run(logs: Path, *outputs: str) -> None:
    """One recorded invocation per prompt, each with its own part of stdout."""
    records: list[dict[str, object]] = []
    offset = 0
    for prompt, output in zip(PROMPTS, outputs, strict=True):
        records.append({"prompt": prompt, "stdout_offset": offset})
        offset += len(output.encode())
    write_jsonl(logs / ".orbit-harness/invocations.jsonl", records)
    (logs / ".orbit-harness/stdout.log").write_text("".join(outputs))


def prompt(text: str) -> dict[str, object]:
    """A prompt Orbit sent, with the blank line Qwen appends to one read from stdin."""
    return {
        "type": "user",
        "provenance": "real_user",
        "message": {"parts": [{"text": text + "\n\n"}]},
    }


def function_call(
    call_id: str, name: str, args: dict[str, object], **fields: object
) -> dict[str, object]:
    part = {"functionCall": {"id": call_id, "name": name, "args": args}}
    return {"type": "assistant", "message": {"parts": [part]}, **fields}


def function_response(call_id: str, output: str, **fields: object) -> dict[str, object]:
    part = {"functionResponse": {"id": call_id, "response": {"output": output}, **fields}}
    return {"type": "tool_result", "message": {"parts": [part]}}


def assistant_text(text: str, **fields: object) -> dict[str, object]:
    return {"type": "assistant", "message": {"parts": [{"text": text}]}, **fields}


def spawning(call_id: str) -> list[dict[str, object]]:
    """An agent call through the deferred-tool wrapper, and its result."""
    args = {"name": "agent", "arguments": {"prompt": "run child"}}
    return [function_call(call_id, "tool_call", args), function_response(call_id, "CHILD-DONE")]


def child_transcript(agent: str) -> list[dict[str, object]]:
    """A subagent's conversation: the delegated task, then one command."""
    return [
        {"type": "user", "agentId": agent, "message": {"parts": [{"text": "run child"}]}},
        function_call(
            "call-3",
            "run_shell_command",
            {"command": "echo hi"},
            usageMetadata={"promptTokenCount": 7, "candidatesTokenCount": 1},
        ),
        function_response("call-3", "hi"),
    ]


def child_meta(agent: str, call_id: str, parent: str | None = None) -> str:
    """A subagent's metadata: its session, the agent that spawned it and the spawning call."""
    return json.dumps(
        {
            "agentId": agent,
            "parentSessionId": SESSION_ID,
            "parentAgentId": parent,
            "toolUseId": call_id,
        }
    )


def qwen_logs(tmp_path: Path) -> Path:
    """Two turns; the first spawns ``child-1`` and then reads an image."""
    logs = tmp_path / "logs"
    write_run(logs, stdout("PARENT-DONE"), stdout("SECOND-DONE"))
    image = {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(b"png").decode()}}
    write_jsonl(
        logs / CHAT,
        [
            prompt(PROMPTS[0]),
            *spawning("call-1"),
            function_call("call-2", "read_file", {"file_path": "a.png"}),
            function_response("call-2", "1x1 pixels", parts=[image]),
            assistant_text(
                "PARENT-DONE", usageMetadata={"promptTokenCount": 5, "candidatesTokenCount": 1}
            ),
            prompt(PROMPTS[1]),
            assistant_text("SECOND-DONE"),
        ],
    )
    write_jsonl(logs / f"{CHILD}.jsonl", child_transcript("child-1"))
    (logs / f"{CHILD}.meta.json").write_text(child_meta("child-1", "call-1"))
    return logs


def test_parser_follows_the_session_and_embeds_its_subagent(tmp_path: Path) -> None:
    parse = context(qwen_logs(tmp_path), tmp_path)
    AutonomousHarnessConformance.check_parser_is_pure(QwenCodeHarness(), parse)
    trajectory = QwenCodeHarness().parse_trajectory(parse)

    assert trajectory.root.session_id == SESSION_ID
    assert trajectory.root.trajectory.extensions is None
    # Qwen appends a blank line to a prompt read from stdin; the turn is the prompt sent.
    assert [(step.source, text_of(step)) for step in trajectory.root.steps if not step.actions] == [
        ("user", "delegate"),
        ("agent", "PARENT-DONE"),
        ("user", "second"),
        ("agent", "SECOND-DONE"),
    ]
    spawn = trajectory.root.steps[1]
    (call,) = spawn.actions
    assert call.name == "agent"
    assert call.extensions == {ORBIT: {"native_tool": "tool_call"}}
    assert call.arguments == {"prompt": "run child"}
    (result,) = spawn.actions
    assert result.output[0].text == "CHILD-DONE"
    assert result.canonical.subagent is not None
    (child,) = trajectory.children_of(trajectory.root.trajectory_id) or ()
    assert result.canonical.subagent.trajectory_id == child.trajectory_id
    assert child.trajectory_id == "trajectory-subagent-child-1"
    assert [step.source for step in child.steps] == ["user", "agent"]
    assert child.steps[1].actions[0].output[0].text == "hi"  # type: ignore[union-attr]

    (image_result,) = trajectory.root.steps[2].actions
    assert isinstance(image_result.output, list)
    image = image_result.output[1]
    assert image.type == "image" and image.source is not None
    assert (tmp_path / "episode" / image.source.uri).is_file()
    assert trajectory.root.trajectory.final_metrics is not None
    assert trajectory.root.trajectory.final_metrics.total_input_tokens == 5


def test_mcp_calls_through_the_deferred_tool_wrapper_keep_server_and_tool(
    tmp_path: Path,
) -> None:
    logs = tmp_path / "logs"
    chat = logs / CHAT
    chat.parent.mkdir(parents=True)
    records = [
        {"type": "user", "provenance": "real_user", "message": {"parts": [{"text": "go\n\n"}]}},
        {
            "type": "assistant",
            "message": {
                "parts": [
                    {
                        "functionCall": {
                            "id": "call_9",
                            "name": "tool_call",
                            "args": {"name": "mcp__proof__echo", "arguments": {"text": "hi"}},
                        }
                    }
                ]
            },
        },
        {
            "type": "tool_result",
            "toolCallResult": {"status": "error"},
            "message": {
                "parts": [
                    {
                        "functionResponse": {
                            "id": "call_9",
                            "name": "tool_call",
                            "response": {"output": "server unavailable"},
                        }
                    }
                ]
            },
        },
    ]
    chat.write_text("".join(json.dumps(record) + "\n" for record in records))

    trajectory = QwenCodeHarness().parse_trajectory(context(logs, tmp_path, instruction="go"))

    (call,) = trajectory.root.steps[1].actions
    assert call.name == "mcp__proof__echo"
    assert call.arguments == {"text": "hi"}
    assert (call.canonical.mcp.server_name, call.canonical.mcp.tool_name) == ("proof", "echo")
    assert call.extensions == {ORBIT: {"native_tool": "tool_call"}}
    (result,) = trajectory.root.steps[1].actions
    assert result.output[0].text == "server unavailable"
    assert result.errored


def test_a_subagent_spawned_by_a_subagent_is_embedded_in_it(tmp_path: Path) -> None:
    logs = qwen_logs(tmp_path)
    nested = f"{PROJECT}/subagents/{SESSION_ID}/agent-child-2"
    write_jsonl(logs / f"{CHILD}.jsonl", [*child_transcript("child-1"), *spawning("call-9")])
    write_jsonl(logs / f"{nested}.jsonl", child_transcript("child-2"))
    (logs / f"{nested}.meta.json").write_text(child_meta("child-2", "call-9", parent="child-1"))

    trajectory = QwenCodeHarness().parse_trajectory(context(logs, tmp_path, incomplete=True))

    assert "parse_issues" not in trajectory.root.trajectory.extensions[ORBIT]  # type: ignore[index]
    (helper,) = trajectory.children_of(trajectory.root.trajectory_id) or ()
    (inner,) = trajectory.children_of(helper.trajectory_id) or ()
    assert inner.trajectory_id == "trajectory-subagent-child-1-subagent-child-2"
    spawned = next(
        step for step in helper.steps if [call.action_id for call in step.actions] == ["call-9"]
    )
    (result,) = spawned.actions
    assert result.canonical.subagent is not None
    assert result.canonical.subagent.trajectory_id == inner.trajectory_id
    # An interrupted run leaves every agent in it incomplete.
    for subagent in (helper, inner):
        assert subagent.trajectory.extensions == {
            ORBIT: {"incomplete": True, "incomplete_reason": "interrupted"}
        }


def test_unlinked_subagents_are_reported(tmp_path: Path) -> None:
    logs = qwen_logs(tmp_path)
    (logs / f"{CHILD}.meta.json").write_text(child_meta("child-1", "call-missing"))

    trajectory = QwenCodeHarness().parse_trajectory(context(logs, tmp_path))

    assert trajectory.children_of(trajectory.root.trajectory_id) == []
    issues = trajectory.root.trajectory.extensions[ORBIT]["parse_issues"]  # type: ignore[index]
    assert {"reason": "unlinked_subagent", "source": f"{CHILD}.jsonl"} in issues
    assert any(
        issue["reason"] == "unconverted_native_sessions" and f"{CHILD}.jsonl" in issue["sources"]
        for issue in issues
    )


def test_a_failed_turn_is_recorded_at_its_end(tmp_path: Path) -> None:
    logs = qwen_logs(tmp_path)
    failed = {
        "type": "result",
        "session_id": SESSION_ID,
        "is_error": True,
        "error": {"message": "[API Error: 400 refused]"},
    }
    write_run(logs, stdout("PARENT-DONE"), json.dumps(failed) + "\n")

    trajectory = QwenCodeHarness().parse_trajectory(context(logs, tmp_path))

    assert (trajectory.root.steps[-1].source, text_of(trajectory.root.steps[-1])) == (
        "system",
        "[API Error: 400 refused]",
    )


def test_without_the_session_each_turn_comes_from_its_prompt_and_stdout(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    write_run(logs, stdout("PARENT-DONE"), stdout("SECOND-DONE"))

    trajectory = QwenCodeHarness().parse_trajectory(context(logs, tmp_path))

    assert [(step.source, text_of(step)) for step in trajectory.root.steps] == [
        ("user", "delegate"),
        ("agent", "PARENT-DONE"),
        ("user", "second"),
        ("agent", "SECOND-DONE"),
    ]
    orbit = trajectory.root.trajectory.extensions[ORBIT]  # type: ignore[index]
    assert {"reason": "native_session_unavailable", "session_id": SESSION_ID} in orbit[
        "parse_issues"
    ]


def api_response(response_id: str, **fields: object) -> dict[str, object]:
    event = {"event.name": "qwen-code.api_response", "response_id": response_id, **fields}
    return {"type": "system", "subtype": "ui_telemetry", "systemPayload": {"uiEvent": event}}


def test_each_model_call_carries_its_time_usage_and_response(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    write_run(logs, stdout("DONE"), stdout("AGAIN"))
    write_jsonl(
        logs / CHAT,
        [
            prompt(PROMPTS[0]) | {"timestamp": "2026-10-26T00:00:01.000Z"},
            api_response("resp-first"),
            # A subagent's call, such as Qwen's memory extraction, is no step of the session.
            api_response("resp-memory", subagent_id="managed-auto-memory-extractor-1"),
            function_call(
                "call-1",
                "read_file",
                {"file_path": "a.txt"},
                timestamp="2026-10-26T00:00:02.500Z",
                usageMetadata={
                    "promptTokenCount": 90,
                    "candidatesTokenCount": 7,
                    "cachedContentTokenCount": 40,
                },
            ),
            function_response("call-1", "text"),
            # The cache count is optional; a time that names no zone is ambiguous.
            function_call(
                "call-2",
                "read_file",
                {},
                timestamp="2026-10-26T00:00:03",
                usageMetadata={"promptTokenCount": 95, "candidatesTokenCount": 2},
            ),
            function_response("call-2", "text"),
            # Usage without an output count.
            assistant_text("DONE", usageMetadata={"promptTokenCount": 9}, uuid="record-3"),
            prompt(PROMPTS[1]),
            api_response("resp-second"),
            # Usage that reports no tokens is none, and no usage is no issue.
            function_call(
                "call-3",
                "read_file",
                {},
                usageMetadata={"promptTokenCount": 0, "candidatesTokenCount": 0},
            ),
            assistant_text("AGAIN", timestamp="2026-10-26T00:00:04Z"),
        ],
    )

    trajectory = QwenCodeHarness().parse_trajectory(context(logs, tmp_path))

    steps = trajectory.root.steps
    assert [step.start_time for step in steps] == [
        "2026-10-26T00:00:01.000Z",
        "2026-10-26T00:00:02.500Z",
        None,
        None,
        None,
        None,
        "2026-10-26T00:00:04Z",
    ]
    metrics = [
        (step.metrics.input_tokens, step.metrics.cache_read_tokens, step.metrics.output_tokens)
        if step.metrics
        else None
        for step in steps
    ]
    assert metrics == [None, (90, 40, 7), (95, 0, 2), None, None, None, None]
    assert [step.event_ids or None for step in steps] == [
        None,
        ["resp-first"],
        None,
        None,
        None,
        ["resp-second"],
        None,
    ]
    assert trajectory.root.trajectory.final_metrics is not None
    assert trajectory.root.trajectory.final_metrics.total_input_tokens == 185
    assert trajectory.root.trajectory.extensions[ORBIT]["parse_issues"] == [  # type: ignore[index]
        {"reason": "invalid_token_usage", "uuid": "record-3"}
    ]
