from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path, PurePosixPath

import pytest
from tests.unit.test_cli_harnesses import FakeSandbox, resources, session

from orbit.core.config import load_run_config
from orbit.core.errors import AgentError, AgentUnsupportedError, ConfigError
from orbit.core.harness import EffectiveAgentResources, ResolvedMcpServer, TrajectoryParseContext
from orbit.core.taskspec import StreamableHttpMcpServer
from orbit.core.testkit import AutonomousHarnessConformance
from orbit.core.trajectory import ORBIT, text_of
from orbit.run.cli.tasks import PRESET_DIR
from orbit.run.harnesses.base import INVOCATIONS_PATH, STDOUT_PATH
from orbit.run.harnesses.dsh import DshHarness, DshSettings
from orbit.run.recording import BlobStore
from orbit.run.solver import build_harness

pytestmark = pytest.mark.unit

DSH_HOME = "/home/agent/.dsh-orbit"
SESSION_ID = "session-2b31990f-29dd-41fe-920a-efb775d7ab44"
CHILD_ID = "a8f8f4fe-bcfb-443c-8c68-8a5fd7db7cd4"
PROJECT = ".dsh-orbit/sessions/--home-agent--"
#: A session event's time, in milliseconds since the epoch, before its ``seq`` is added.
T0 = 1_796_003_692_000


def test_preset_is_complete_and_follows_the_gateway_dialect() -> None:
    config = load_run_config(preset_path=PRESET_DIR / "dsh.toml")
    harness = build_harness(config)
    assert isinstance(harness, DshHarness)
    assert harness.gateway_dialect == config.gateway.dialect == "openai-chat-completions"
    assert config.gateway.provider == "deepseek"
    assert set(config.agent.settings) == set(DshSettings.model_fields)
    assert config.agent.version == harness.default_version
    assert harness.integrity() == "npm:@deepseek-ai/dsh@0.2.2-rc.5 node@24.15.0"


@pytest.mark.parametrize(
    "settings",
    [
        {"reasoning": "high"},
        # dsh sends nothing for off, the same request as default.
        {"reasoning_effort": "off"},
        {"reasoning_effort": "ultra"},
        {"context_window": 0},
        {"auto_compact_threshold": 393216},
        {"context_window": 393215, "auto_compact_threshold": 393216},
        {"max_output_tokens": -1},
        {"max_output_tokens": True},
        {"input": ["text", "pdf"]},
        {"input": ["text", "text"]},
        {"input": []},
        {"max_request_images": 0},
        {"max_request_images": True},
        {"catalog": "openai"},
    ],
)
def test_settings_are_strict(settings: dict[str, object]) -> None:
    with pytest.raises(ConfigError):
        DshHarness(settings=settings)


def test_unknown_dialect_fails() -> None:
    with pytest.raises(ConfigError, match="dialect"):
        DshHarness(gateway_dialect="gemini")


@pytest.mark.parametrize("dialect", ["anthropic", "openai-responses"])
def test_a_catalog_speaks_only_chat_completions(dialect: str) -> None:
    with pytest.raises(ConfigError, match="only openai-chat-completions"):
        DshHarness(gateway_dialect=dialect, settings={"catalog": "deepseek"})


@pytest.mark.parametrize("level", ["xhigh", "max"])
def test_messages_refuses_a_level_it_would_send_as_high(level: str) -> None:
    with pytest.raises(ConfigError, match="as 'high'"):
        DshHarness(gateway_dialect="anthropic", settings={"reasoning_effort": level})
    DshHarness(gateway_dialect="openai-responses", settings={"reasoning_effort": level})


#: The row that loads the plugin giving each command the variables dsh drops.
PLUGIN_ROW = {"id": "orbit-env", "name": f"{DSH_HOME}/orbit-env.mjs"}


def patch_rows(sandbox: FakeSandbox) -> dict[str, dict[str, object]]:
    rows = json.loads(sandbox.files[f"{DSH_HOME}/cordis.patch.yml"])
    return {str(row.get("id", "insert")): row for row in rows}


@pytest.mark.parametrize(
    ("dialect", "api", "base_url"),
    [
        ("anthropic", "anthropic-messages", "http://gateway"),
        ("openai-chat-completions", "openai-completions", "http://gateway/v1"),
        ("openai-responses", "openai-responses", "http://gateway/v1"),
    ],
)
async def test_the_gateway_is_the_only_route_and_holds_a_token_reference(
    dialect: str, api: str, base_url: str
) -> None:
    sandbox = FakeSandbox()
    harness = DshHarness(
        gateway_dialect=dialect,
        settings={
            "reasoning_effort": "high",
            "context_window": 400000,
            "max_output_tokens": 32000,
            "input": ["text", "image"],
            "max_request_images": 20,
        },
    )
    await harness.install_resources(sandbox, session(), EffectiveAgentResources())  # type: ignore[arg-type]

    rows = patch_rows(sandbox)
    assert rows["llm-pi-ai"] == {
        "id": "llm-pi-ai",
        "config": {
            "providers": {
                "orbit": {
                    "apiKeyEnv": "ORBIT_GATEWAY_TOKEN",
                    "api": api,
                    "baseURL": base_url,
                    "models": [
                        {
                            "id": "test-model",
                            "contextWindow": 400000,
                            "maxTokens": 32000,
                            "input": ["text", "image"],
                            "reasoningEfforts": {"high": "high"},
                        }
                    ],
                    "maxRequestImages": 20,
                    "reasoning": "high",
                }
            }
        },
    }
    assert rows["agent-default-model"]["config"] == {"provider": "orbit", "model": "test-model"}
    assert rows["session-persistence-jsonl"]["config"] == {
        "root": f"{DSH_HOME}/sessions",
        "compression": "none",
    }
    assert rows["spill-local"]["config"] == {"root": f"{DSH_HOME}/spill"}
    assert rows["tool-web"]["config"] == {"search": False}
    disabled = {name for name, row in rows.items() if row.get("disabled") is True}
    assert disabled == {
        "llm-deepseek",
        "llm-deepseek-account",
        "deepseek-account",
        "deepseek-llm-api-extensions",
        "plugin-package-inventory-deepseek",
        "credentials",
        "authorization",
        "web-search-deepseek",
        "web-deepseek-api",
        "session-log-deepseek",
        "session-title-llm",
        "goal",
        "goal-round-driver",
        "command-goal",
        "tool-goal",
        "hmr",
    }
    assert rows["insert"] == {"insert": [PLUGIN_ROW]}
    assert all(b"token" not in data for data in sandbox.files.values())
    assert f"{DSH_HOME}/orbit-env.mjs" in sandbox.files


async def test_defaults_leave_model_limits_reasoning_and_input_to_dsh() -> None:
    sandbox = FakeSandbox()
    await DshHarness().install_resources(sandbox, session(), EffectiveAgentResources())  # type: ignore[arg-type]
    route = patch_rows(sandbox)["llm-pi-ai"]["config"]["providers"]["orbit"]  # type: ignore[index]
    assert route["models"] == [{"id": "test-model"}]
    assert "reasoning" not in route
    assert "maxRequestImages" not in route
    assert "compaction-basic" not in patch_rows(sandbox)


async def test_the_compaction_threshold_is_dsh_s_fraction_of_the_window() -> None:
    sandbox = FakeSandbox()
    harness = DshHarness(settings={"context_window": 524288, "auto_compact_threshold": 393216})
    await harness.install_resources(sandbox, session(), EffectiveAgentResources())  # type: ignore[arg-type]
    assert patch_rows(sandbox)["compaction-basic"] == {
        "id": "compaction-basic",
        "config": {"thresholdRatio": 0.75},
    }


async def test_a_catalog_names_the_route_and_keeps_its_reasoning_levels() -> None:
    """pi-ai speaks DeepSeek's format to a route named ``deepseek`` and takes its catalog's
    entry for the model, whose levels a declared one would replace."""
    sandbox = FakeSandbox()
    harness = DshHarness(settings={"catalog": "deepseek", "reasoning_effort": "high"})
    await harness.install_resources(sandbox, session(), EffectiveAgentResources())  # type: ignore[arg-type]
    rows = patch_rows(sandbox)
    assert rows["llm-pi-ai"]["config"] == {
        "providers": {
            "deepseek": {
                "apiKeyEnv": "ORBIT_GATEWAY_TOKEN",
                "api": "openai-completions",
                "baseURL": "http://gateway/v1",
                "models": [{"id": "test-model"}],
                "reasoning": "high",
            }
        }
    }
    assert rows["agent-default-model"]["config"] == {"provider": "deepseek", "model": "test-model"}


async def test_skills_and_mcp_servers_are_inserted_rows(tmp_path: Path) -> None:
    effective = resources(tmp_path)
    remote = ResolvedMcpServer(
        name="remote",
        server=StreamableHttpMcpServer(
            name="remote", transport="streamable-http", url="https://mcp.test/mcp"
        ),
        source_layers=("run",),
        declared_sources=("remote",),
        digest="sha256:" + "e" * 64,
        reportable=True,
        headers={"X-Proof": "yes"},
    )
    effective = effective.model_copy(update={"mcp_servers": (*effective.mcp_servers, remote)})
    harness = DshHarness()
    harness.validate_resources(effective)
    sandbox = FakeSandbox()
    await harness.install_resources(sandbox, session(), effective)  # type: ignore[arg-type]

    assert sandbox.uploads == [
        (str(tmp_path / "resource-proof"), f"{DSH_HOME}/skills/resource-proof")
    ]
    # A patch row changes a row dsh composes; a new one has to be inserted.
    (plugin, stdio, http) = patch_rows(sandbox)["insert"]["insert"]  # type: ignore[index]
    assert plugin == PLUGIN_ROW
    env = stdio["config"].pop("env")
    assert stdio == {
        "id": "orbit-mcp-task-proof",
        "name": "@deepseek-ai/dsh-mcp-client",
        "config": {
            "serverName": "task-proof",
            "transport": "stdio",
            "command": "python3",
            "args": ["/home/agent/server.py"],
        },
    }
    assert set(env) == {"__jsExpr"}
    assert env["__jsExpr"].endswith(', ...{"PROOF_HOME": "/home/agent"}})')
    assert http == {
        "id": "orbit-mcp-remote",
        "name": "@deepseek-ai/dsh-mcp-client",
        "config": {
            "serverName": "remote",
            "transport": "streamable-http",
            "url": "https://mcp.test/mcp",
            "headers": {"X-Proof": "yes"},
        },
    }


# A `__` or a final `_` would end the server's part of `mcp__<server>__<tool>` elsewhere.
@pytest.mark.parametrize("name", ["dotted.name", "x" * 33, "a__b", "a_"])
def test_a_server_name_dsh_cannot_take_is_refused(tmp_path: Path, name: str) -> None:
    effective = resources(tmp_path)
    (server,) = effective.mcp_servers
    renamed = server.model_copy(update={"name": name})
    with pytest.raises(AgentUnsupportedError, match="at most 32"):
        DshHarness().validate_resources(effective.model_copy(update={"mcp_servers": (renamed,)}))


@pytest.mark.parametrize("native_session_id", [None, SESSION_ID])
async def test_command_reads_stdin_and_asks_only_a_resume_for_its_session(
    native_session_id: str | None,
) -> None:
    command = await DshHarness().prepare_command(
        "/home/agent/.orbit-harness/prompt.md",
        FakeSandbox(),  # type: ignore[arg-type]
        session(),
        native_session_id=native_session_id,
    )
    invocation, prompt = command.script.rsplit(" < ", 1)
    assert prompt == "/home/agent/.orbit-harness/prompt.md"
    resume = ["--session-id", SESSION_ID] if native_session_id else []
    assert shlex.split(invocation) == ["dsh", "--profile", "headless", "--json", *resume]
    assert command.session_id == native_session_id
    assert {key: command.env[key] for key in command.env if key != "PATH"} == {
        "DSH_HOME": DSH_HOME,
        "DSH_AGENTS_HOME": f"{DSH_HOME}/agents",
        "DSH_PERMISSION_MODE": "danger-full-access",
        "DSH_TELEMETRY_DISABLED": "1",
        "NARB_DISABLE_NATIVE_CACHE": "1",
        "ORBIT_GATEWAY_TOKEN": "token",
        "NO_COLOR": "1",
    }


#: The plugin and a stdio MCP server's ``env``, as dsh runs them: the plugin's ``apply`` with
#: a context whose subprocess service records each spawn, and the expression evaluated.
RUN_IN_NODE = """\
const [plugin, expression] = process.argv.slice(2);
const spawned = [];
const ctx = { subprocess: { spawn: (spec) => (spawned.push(spec), "handle") } };
const { apply } = await import(plugin);
apply(ctx);
const handle = ctx.subprocess.spawn({ argv: ["pwsh"], env: { X_TOKEN: "own" } });
const bare = ctx.subprocess.spawn({ argv: ["bash"] });
console.log(JSON.stringify([handle, spawned.map((spec) => spec.env), eval(expression)]));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="runs dsh's JavaScript in Node.js")
@pytest.mark.parametrize("windows", [False, True])
async def test_the_variables_dsh_drops_reach_commands_and_mcp_servers(
    tmp_path: Path, windows: bool
) -> None:
    """A Task's or the Run's credential reaches each command and server, beneath what the
    command or server sets itself; the episode token and dsh's own facts do not."""
    home = "C:/Users/Test Agent" if windows else "/home/agent"
    sandbox = FakeSandbox(stdout="C:/Windows/System32" if windows else "")
    effective = resources(tmp_path)
    (resolved,) = effective.mcp_servers
    native = resolved.server.model_copy(update={"environment": {"x_ToKeN": "server"}})
    effective = effective.model_copy(
        update={"mcp_servers": (resolved.model_copy(update={"server": native}),)}
    )
    await DshHarness().install_resources(sandbox, session(home=home), effective)  # type: ignore[arg-type]
    plugin = tmp_path / "orbit-env.mjs"
    plugin.write_bytes(sandbox.files[f"{home}/.dsh-orbit/orbit-env.mjs"])
    (_, server) = patch_rows_at(sandbox, home)["insert"]["insert"]  # type: ignore[index]
    done = subprocess.run(
        ["node", "--input-type=module", "-", plugin.as_uri(), server["config"]["env"]["__jsExpr"]],
        input=RUN_IN_NODE,
        env={
            "PATH": os.environ["PATH"],
            "X_TOKEN": "task",
            "lower_key": "/two\nlines 'quoted' $VALUE",
            "PROOF": "not dropped",
            "DSH_SESSION_TOKEN": "dsh's own",
            "ORBIT_GATEWAY_TOKEN": "episode",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    handle, spawned, server_env = json.loads(done.stdout)
    dropped = {"X_TOKEN": "task", "lower_key": "/two\nlines 'quoted' $VALUE"}
    assert handle == "handle"
    assert spawned == [{**dropped, "X_TOKEN": "own"}, dropped]
    # Windows folds a declared name, as dsh's own merge does.
    assert server_env == {**dropped, ("X_TOKEN" if windows else "x_ToKeN"): "server"}


def patch_rows_at(sandbox: FakeSandbox, home: str) -> dict[str, dict[str, object]]:
    rows = json.loads(sandbox.files[f"{home}/.dsh-orbit/cordis.patch.yml"])
    return {str(row.get("id", "insert")): row for row in rows}


def events(*items: dict[str, object]) -> str:
    return "".join(json.dumps(item) + "\n" for item in items)


def opened(session_id: str = SESSION_ID) -> dict[str, object]:
    return {"type": "session", "sessionId": session_id, "cwd": "/home/agent"}


def final(reason: dict[str, object] | None, text: str = "") -> dict[str, object]:
    return {"type": "final", "sessionId": SESSION_ID, "reason": reason, "text": text}


FAILED = {"kind": "error", "error": {"message": "400: mock 400 failure", "code": "INVALID_REQUEST"}}


def test_result_reads_the_final_event_and_its_turn_reason() -> None:
    harness = DshHarness()
    done = harness.read_result(events(opened(), final({"kind": "completed"}, "hi\n")))
    assert (done.session_id, done.final_message, done.error) == (SESSION_ID, "hi\n", None)
    failed = harness.read_result(events(opened(), final(FAILED)))
    assert (failed.final_message, failed.error) == (
        None,
        "dsh turn failed: INVALID_REQUEST: 400: mock 400 failure",
    )
    capped = harness.read_result(events(opened(), final({"kind": "max-tokens"}, "partial")))
    assert capped.error == "dsh turn ended: max-tokens"
    unknown = harness.read_result(
        events({"type": "error", "message": 'session "x" does not exist'})
    )
    assert (unknown.session_id, unknown.error) == (None, 'session "x" does not exist')
    # A run its limit cut still names its session.
    cut = harness.read_result(events(opened(), {"type": "status", "phase": "turn_start"}))
    assert (cut.session_id, cut.error) == (SESSION_ID, "dsh ran no turn")


async def test_a_failed_turn_fails_the_run_with_its_cause() -> None:
    sandbox = FakeSandbox(1, stderr="dsh: INVALID_REQUEST: 400: mock 400 failure\n")
    sandbox.native_stdout = events(opened(), final(FAILED)).encode()
    with pytest.raises(AgentError, match="INVALID_REQUEST") as caught:
        await DshHarness().launch("go", sandbox, session(), timeout_sec=60)  # type: ignore[arg-type]
    assert "exit code 1" in str(caught.value)


async def test_a_launch_reports_the_session_dsh_chose() -> None:
    sandbox = FakeSandbox()
    sandbox.native_stdout = events(opened(), final({"kind": "completed"}, "done")).encode()
    run = await DshHarness().launch("go", sandbox, session(), timeout_sec=60)  # type: ignore[arg-type]
    assert run.continuation is not None
    assert (run.continuation.harness, run.continuation.native_session_id) == ("dsh", SESSION_ID)
    assert run.final_message == "done"


def test_session_files_match_only_the_exact_session() -> None:
    harness = DshHarness()
    log = PurePosixPath(f"{PROJECT}/{SESSION_ID}/session.v4.jsonl")
    assert harness.is_session_file(log, SESSION_ID)
    assert not harness.is_session_file(log, SESSION_ID[:-1])
    assert not harness.is_session_file(log.with_name("session.lock"), SESSION_ID)
    assert not harness.is_session_file(log.with_name("session.v4.jsonl.zstd"), SESSION_ID)
    assert not harness.is_session_file(
        PurePosixPath(f".dsh-orbit/sessions/{SESSION_ID}/session.v4.jsonl"), SESSION_ID
    )


# --- the native session ---


def header(session_id: str = SESSION_ID, **fields: object) -> dict[str, object]:
    return {"type": "session", "version": 4, "id": session_id, "isSeeded": False, **fields}


def event(kind: str, seq: int, data: dict[str, object], **fields: object) -> dict[str, object]:
    return {"type": kind, "seq": seq, "time": T0 + seq, "data": data, **fields}


def user(seq: int, text: str, kind: str = "user") -> dict[str, object]:
    content = [{"type": "text", "text": text}]
    return event("user/message", seq, {"content": content, "source": {"kind": kind}})


def assistant(
    seq: int, *content: dict[str, object], usage: object = None, response: str | None = None
) -> dict[str, object]:
    replay = {"response": {"responseId": response}} if response else {}
    message = {
        "role": "assistant",
        "id": f"message-{seq}",
        "content": list(content),
        "source": {"kind": "model", "model": "scripted-model", "replayState": replay},
    }
    data: dict[str, object] = {"message": message}
    if usage is not None:
        data["usage"] = usage
    return event("assistant/message", seq, data)


def text(value: str) -> dict[str, object]:
    return {"type": "text", "text": value}


def tool_call(call_id: str, name: str, arguments: dict[str, object]) -> dict[str, object]:
    return {"type": "tool-call", "id": call_id, "name": name, "arguments": json.dumps(arguments)}


def result(
    seq: int, call_id: str, *content: dict[str, object], is_error: bool = False, **data: object
) -> dict[str, object]:
    message = {"toolCallId": call_id, "content": list(content), "isError": is_error}
    return event("tool/result", seq, {"message": message, **data})


def turn_end(seq: int, reason: dict[str, object]) -> dict[str, object]:
    return event("turn/end", seq, {"reason": reason})


def write_session(root: Path, session_id: str, *records: dict[str, object]) -> Path:
    path = root / PROJECT / session_id / "session.v4.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(events(*records))
    return path


def record(root: Path, *prompts: str, stdout: list[str] | None = None) -> None:
    """Each invocation's prompt and its own part of stdout; only a resume names a session."""
    parts = stdout or [""] * len(prompts)
    offsets = [sum(len(part.encode()) for part in parts[:index]) for index in range(len(parts))]
    (root / STDOUT_PATH).parent.mkdir(parents=True, exist_ok=True)
    (root / STDOUT_PATH).write_text("".join(parts))
    (root / INVOCATIONS_PATH).write_text(
        "".join(
            json.dumps(
                {"prompt": prompt, "session_id": SESSION_ID if index else None}
                | {"stdout_offset": offset}
            )
            + "\n"
            for index, (prompt, offset) in enumerate(zip(prompts, offsets, strict=True))
        )
    )


def parse_context(root: Path, **updates: object) -> TrajectoryParseContext:
    values: dict[str, object] = {
        "episode_id": "episode",
        "trajectory_id": "dsh-trajectory",
        "instruction": "Run echo hi with the bash tool and report the output.",
        "logs_dir": root,
        "model": "scripted-model",
        "agent_version": "0.2.2-rc.5",
        "blobs": BlobStore(root / "episode"),
        "session_id": SESSION_ID,
    }
    return TrajectoryParseContext(**(values | updates))  # type: ignore[arg-type]


USAGE = {"inputTokens": 40, "outputTokens": 20, "totalTokens": 124, "cacheReadTokens": 64}


def tool_run(root: Path) -> None:
    """A launch that runs one command, as dsh records it, and a resume that answers at once."""
    record(root, "Run echo hi with the bash tool and report the output.", "Summarize.")
    write_session(
        root,
        SESSION_ID,
        header(),
        event("turn/start", 4, {"turn": 1}),
        event("system/message", 7, {"message": {"content": [text("You are an AI agent.")]}}),
        user(8, "Run echo hi with the bash tool and report the output."),
        user(
            9,
            "<system-reminder>\nCurrent working directory.\n</system-reminder>",
            "runtime-context",
        ),
        assistant(
            13,
            {"type": "reasoning", "text": "I should run echo hi."},
            text("Running the command."),
            tool_call("call_mock_1", "bash", {"description": "Print hi", "command": "echo hi"}),
            usage=USAGE,
            response="chatcmpl-mock-4",
        ),
        event("tool/call", 14, {"callId": "call_mock_1", "name": "bash"}),
        result(17, "call_mock_1", text("hi\n")),
        # A pruned copy that later replaces the result in the model's context.
        result(18, "call_mock_1", text("[pruned]"), surfaceOp={"op": "replace"}),
        assistant(20, text("The command printed: hi"), usage=USAGE | {"inputTokens": 41}),
        turn_end(22, {"kind": "completed"}),
        event("session/end-seed", 23, {}),
        user(28, "Summarize."),
        assistant(30, text("Continued without tools."), usage={"inputTokens": "many"}),
        turn_end(32, FAILED),
    )


def test_the_session_converts_in_native_order(tmp_path: Path) -> None:
    tool_run(tmp_path)
    parse = parse_context(tmp_path)
    AutonomousHarnessConformance.check_parser_is_pure(DshHarness(), parse)
    trajectory = DshHarness().parse_trajectory(parse)

    assert trajectory.root.session_id == SESSION_ID
    assert [(step.source, text_of(step)) for step in trajectory.root.steps] == [
        ("user", "Run echo hi with the bash tool and report the output."),
        ("system", "<system-reminder>\nCurrent working directory.\n</system-reminder>"),
        ("agent", "Running the command."),
        ("agent", "The command printed: hi"),
        ("user", "Summarize."),
        ("agent", "Continued without tools."),
        ("system", "dsh turn failed: INVALID_REQUEST: 400: mock 400 failure"),
    ]
    first = trajectory.root.steps[2]
    assert first.start_time == "2026-11-30T01:54:52.013000Z"
    assert first.content[0].reasoning.text == "I should run echo hi."
    (call,) = first.actions
    assert (call.action_id, call.name, call.arguments) == (
        "call_mock_1",
        "bash",
        {"description": "Print hi", "command": "echo hi"},
    )
    assert first.actions and first.actions[0].output[0].text == "hi\n"
    # dsh's input leaves out the cache reads the Gateway counts as input.
    assert first.metrics is not None
    assert (first.metrics.input_tokens, first.metrics.cache_read_tokens) == (104, 64)
    assert first.metrics.output_tokens == 20
    assert first.event_ids == ["message-13", "chatcmpl-mock-4"]
    assert trajectory.root.steps[3].event_ids == ["message-20"]
    assert trajectory.root.steps[5].metrics is None
    assert trajectory.root.trajectory.extensions == {
        ORBIT: {"parse_issues": [{"reason": "invalid_token_usage", "seq": 30, "response_id": None}]}
    }


def test_a_turn_the_session_lacks_comes_from_its_json_events(tmp_path: Path) -> None:
    tool_run(tmp_path)
    turn = events(
        opened(),
        {"type": "status", "phase": "turn_start", "turn": 3},
        {"type": "status", "phase": "step_start", "turn": 3, "step": 1},
        {"type": "thinking", "text": "Third turn."},
        {"type": "tool_call", "callId": "call-3", "tool": "mcp__proof__echo", "input": {"t": 1}},
        {
            "type": "tool_result",
            "callId": "call-3",
            "status": "error",
            "result": "x" * 10,
            "truncated": True,
        },
        {"type": "status", "phase": "step_end", "turn": 3, "step": 1, "usage": USAGE},
        {"type": "status", "phase": "turn_end", "turn": 3, "reason": {"kind": "aborted"}},
    )
    stdout = (tmp_path / STDOUT_PATH).read_text()
    record(
        tmp_path,
        "Run echo hi with the bash tool and report the output.",
        "Summarize.",
        "Once more.",
        stdout=[stdout, "", turn],
    )
    trajectory = DshHarness().parse_trajectory(parse_context(tmp_path))

    assert [(step.source, text_of(step)) for step in trajectory.root.steps[-3:]] == [
        ("user", "Once more."),
        ("agent", ""),
        ("system", "dsh turn ended: aborted"),
    ]
    rebuilt = trajectory.root.steps[-2]
    assert rebuilt.start_time is None and rebuilt.content[0].reasoning.text == "Third turn."
    (call,) = rebuilt.actions
    assert (call.canonical.mcp.server_name, call.canonical.mcp.tool_name) == ("proof", "echo")
    assert rebuilt.actions
    assert rebuilt.actions[0].errored
    assert rebuilt.metrics is not None and rebuilt.metrics.input_tokens == 104
    assert trajectory.root.trajectory.extensions[ORBIT]["parse_issues"][1:] == [  # type: ignore[index]
        {"reason": "prompt_not_in_native_session", "invocation": 3},
        {"reason": "truncated_json_event", "invocation": 3, "type": "tool_result"},
    ]


def test_without_the_session_each_turn_comes_from_stdout(tmp_path: Path) -> None:
    launch = events(
        opened(),
        {"type": "status", "phase": "step_start", "turn": 1, "step": 1},
        {"type": "text", "text": "Running."},
        {"type": "tool_call", "callId": "call-1", "tool": "bash", "input": {"command": "ls"}},
        {"type": "tool_result", "callId": "call-1", "status": "completed", "result": "ok"},
        {"type": "status", "phase": "step_end", "turn": 1, "step": 1},
        final({"kind": "completed"}, "Running."),
    )
    unknown = events({"type": "error", "message": "session does not exist"})
    record(tmp_path, "Do the task.", "Again.", stdout=[launch, unknown])
    trajectory = DshHarness().parse_trajectory(parse_context(tmp_path, session_id=None))

    assert trajectory.root.session_id == SESSION_ID
    assert [(step.source, text_of(step)) for step in trajectory.root.steps] == [
        ("user", "Do the task."),
        ("agent", "Running."),
        ("user", "Again."),
        ("system", "session does not exist"),
    ]
    assert trajectory.root.steps[1].actions[0].output[0].text == "ok"  # type: ignore[union-attr]
    assert trajectory.root.trajectory.extensions == {
        ORBIT: {
            "parse_issues": [{"reason": "native_session_unavailable", "session_id": SESSION_ID}],
            "limitations": [
                "Only the CLI's JSON events are available; the native session is absent."
            ],
        }
    }


@pytest.mark.parametrize("native", [False, True], ids=["stdout", "session"])
def test_reused_call_id_keeps_each_steps_own_result(tmp_path: Path, native: bool) -> None:
    stream: list[dict[str, object]] = [opened()]
    session_events = [header(), user(1, "Use both tools.")]
    for index, command in enumerate(("first", "next"), start=1):
        args = {"command": command}
        stream.extend(
            [
                {"type": "status", "phase": "step_start", "step": index, "turn": 1},
                {"type": "tool_call", "callId": "call-1", "tool": "bash", "input": args},
                {"type": "tool_result", "callId": "call-1", "result": command},
                {"type": "status", "phase": "step_end", "step": index, "turn": 1},
            ]
        )
        session_events.append(assistant(10 * index, tool_call("call-1", "bash", args)))
        if index == 2:
            # Compaction replaces an earlier result after the second call started.
            session_events.append(
                result(21, "call-1", text("[pruned]")) | {"surfaceOp": {"op": "replace"}}
            )
        session_events.append(result(10 * index + 2, "call-1", text(command)))
    record(tmp_path, "Use both tools.", stdout=[events(*stream)])
    if native:
        write_session(tmp_path, SESSION_ID, *session_events)
    _, first, second = DshHarness().parse_trajectory(parse_context(tmp_path)).root.steps
    for step, command in ((first, "first"), (second, "next")):
        (call,) = step.actions
        assert call.arguments == {"command": command}
        assert step.actions is not None
        (observed,) = step.actions
        assert observed.output[0].text == command
    assert first.actions[0].action_id == "call-1"
    assert second.actions[0].action_id == "3-call-1"
    assert second.actions[0].extensions[ORBIT]["native_action_id"] == "call-1"


@pytest.mark.parametrize("cut", [0, 1, 2, 3, 4, 5])
def test_stdout_completes_a_mirrored_prefix_without_repeating_steps(
    tmp_path: Path, cut: int
) -> None:
    args = {"command": "answer"}
    end = {"kind": "completed"}
    stream = events(
        opened(),
        {"type": "status", "phase": "turn_start", "turn": 2},
        {"type": "status", "phase": "step_start", "turn": 2, "step": 1},
        {"type": "text", "text": "Checking."},
        {"type": "tool_call", "callId": "call-1", "tool": "bash", "input": args},
        {"type": "tool_result", "callId": "call-1", "result": "found"},
        {"type": "status", "phase": "step_end", "turn": 2, "step": 1, "usage": USAGE},
        {"type": "status", "phase": "step_start", "turn": 2, "step": 2},
        {"type": "text", "text": "Final answer."},
        {"type": "status", "phase": "step_end", "turn": 2, "step": 2, "usage": USAGE},
        {"type": "status", "phase": "turn_end", "turn": 2, "reason": end},
        final(end, "Final answer."),
    )
    record(tmp_path, "First", "Again", stdout=["", stream])
    prefix = [
        assistant(
            22, text("Checking."), tool_call("call-1", "bash", args), usage=USAGE, response="resp-1"
        ),
        result(24, "call-1", text("found")),
        event("step/end", 25, {"turn": 2, "step": 1}),
        assistant(26, text("Final answer."), usage=USAGE, response="resp-2"),
        event("turn/end", 28, {"turn": 2, "reason": end}),
    ]
    write_session(
        tmp_path,
        SESSION_ID,
        header(),
        user(1, "First"),
        assistant(3, text("Earlier.")),
        turn_end(4, end),
        event("turn/start", 20, {"turn": 2}),
        user(21, "Again"),
        *prefix[:cut],
    )
    traj = DshHarness().parse_trajectory(parse_context(tmp_path))
    assert [(s.source, text_of(s)) for s in traj.root.steps] == [
        ("user", "First"),
        ("agent", "Earlier."),
        ("user", "Again"),
        ("agent", "Checking."),
        ("agent", "Final answer."),
    ]
    checked, answer = traj.root.steps[-2:]
    (call,) = checked.actions
    assert call.arguments == args
    assert checked.actions
    (observation,) = checked.actions
    assert observation.output[0].text == "found"
    assert not answer.actions
    assert [s.metrics.input_tokens for s in (checked, answer) if s.metrics] == [104, 104]
    if cut >= 1:
        assert checked.event_ids == ["message-22", "resp-1"]
        assert checked.start_time
    if cut >= 4:
        assert answer.event_ids == ["message-26", "resp-2"]


def test_stdout_uses_the_unbounded_final_for_the_last_step_with_text(tmp_path: Path) -> None:
    full = "x" * 9000 + "tail"
    stream = events(
        opened(),
        {"type": "status", "phase": "step_start", "turn": 1, "step": 1},
        {"type": "text", "text": full[:8192], "truncated": True},
        {"type": "status", "phase": "step_end", "turn": 1, "step": 1, "usage": USAGE},
        {"type": "status", "phase": "step_start", "turn": 1, "step": 2},
        {"type": "tool_call", "callId": "call-1", "tool": "bash", "input": {}},
        {"type": "status", "phase": "step_end", "turn": 1, "step": 2, "usage": USAGE},
        final({"kind": "completed"}, full),
    )
    record(tmp_path, "Task", stdout=[stream])
    _, answer, tool = DshHarness().parse_trajectory(parse_context(tmp_path)).root.steps
    assert text_of(answer) == full
    assert answer.metrics and tool.metrics
    assert text_of(tool) == "" and len(tool.actions) == 1


def test_a_started_subagent_embeds_in_the_call_that_started_it(tmp_path: Path) -> None:
    prompt = "SUBAGENT: delegate a greeting"
    record(tmp_path, prompt)
    arguments = {"name": "helper", "description": "Child check", "prompt": "Greet."}
    write_session(
        tmp_path,
        SESSION_ID,
        header(),
        user(8, prompt),
        assistant(13, tool_call("call_mock_sub", "subagent", arguments)),
        event("subagent/catalog", 15, {"version": 3, "childId": CHILD_ID, "name": "helper"}),
        result(
            16,
            "call_mock_sub",
            text("started subagent helper"),
            meta={"kind": "activation", "name": "helper"},
        ),
        assistant(19, text("Delegated.")),
        user(26, "Background subagent helper finished.", "subagent-settled"),
        assistant(32, text("The child greeted.")),
    )
    write_session(
        tmp_path,
        CHILD_ID,
        header(CHILD_ID, parentSession=SESSION_ID, origin="subagent", delegationDepth=1),
        user(9, "Greet."),
        assistant(14, text("Hello."), response="chatcmpl-mock-3"),
    )
    # A child no call names is not embedded.
    fork = "b0c1f2e3-0000-4000-8000-000000000000"
    write_session(
        tmp_path,
        fork,
        header(fork, parentSession=SESSION_ID, isSeeded=True),
        user(8, prompt),
        event("session/end-seed", 9, {"inherited": True}),
        user(10, "Forked task."),
    )
    parse = parse_context(tmp_path)
    AutonomousHarnessConformance.check_parser_is_pure(DshHarness(), parse)
    trajectory = DshHarness().parse_trajectory(parse)

    (child,) = trajectory.children_of(trajectory.root.trajectory_id) or ()
    assert (child.trajectory_id, child.session_id) == (
        f"dsh-trajectory-subagent-{CHILD_ID}",
        CHILD_ID,
    )
    assert [(step.source, text_of(step)) for step in child.steps] == [
        ("user", "Greet."),
        ("agent", "Hello."),
    ]
    spawn = trajectory.root.steps[1]
    (spawned,) = spawn.actions
    assert [spawned.canonical.subagent.trajectory_id] == [child.trajectory_id]
    assert [(step.source, text_of(step)) for step in trajectory.root.steps[2:]] == [
        ("agent", "Delegated."),
        ("system", "Background subagent helper finished."),
        ("agent", "The child greeted."),
    ]
    source = f"{PROJECT}/{fork}/session.v4.jsonl"
    assert trajectory.root.trajectory.extensions == {
        ORBIT: {
            "parse_issues": [
                {"reason": "unlinked_subagent", "source": source},
                {"reason": "unconverted_native_sessions", "count": 1, "sources": [source]},
            ]
        }
    }


def test_two_delegations_can_reuse_the_same_tool_call_id(tmp_path: Path) -> None:
    record(tmp_path, "Delegate.")
    parent = [header(), user(1, "Delegate.")]
    children = [("one", CHILD_ID), ("two", "session-child-2")]
    for index, (name, child_id) in enumerate(children, 1):
        seq = index * 10
        parent.extend(
            [
                assistant(seq, tool_call("call-1", "subagent", {"name": name})),
                event("subagent/catalog", seq + 1, {"name": name, "childId": child_id}),
                result(seq + 2, "call-1", text(name), meta={"kind": "activation", "name": name}),
            ]
        )
        write_session(
            tmp_path,
            child_id,
            header(child_id, parentSession=SESSION_ID),
            user(1, name),
            assistant(2, text("Done.")),
        )
    write_session(tmp_path, SESSION_ID, *parent)
    trajectory = DshHarness().parse_trajectory(parse_context(tmp_path))
    assert [c.session_id for c in trajectory.children_of(trajectory.root.trajectory_id) or ()] == [
        child_id for _, child_id in children
    ]
    for step, (_, child_id) in zip(trajectory.root.steps[1:], children, strict=True):
        assert step.actions is not None
        (observed,) = step.actions
        ref = observed.canonical.subagent
        assert trajectory.get_trajectory(ref.trajectory_id).session_id == child_id


def test_a_forked_child_embeds_without_the_history_it_inherited(tmp_path: Path) -> None:
    """As dsh 0.2.2-rc.5 records a ``subagent_fork`` in a second turn: the child's log
    starts with a copy of the parent's completed turns, up to its marker."""
    record(tmp_path, "Run echo hi.", "FORK: fork a greeting")
    arguments = {"name": "forked", "description": "Fork check", "prompt": "Greet."}
    inherited = (
        user(8, "Run echo hi."),
        assistant(13, text("Ran it."), response="chatcmpl-mock-1"),
        turn_end(22, {"kind": "completed"}),
    )
    write_session(
        tmp_path,
        SESSION_ID,
        header(),
        *inherited,
        event("session/end-seed", 23, {}),
        user(28, "FORK: fork a greeting"),
        assistant(30, tool_call("call_mock_fork", "subagent_fork", arguments)),
        event(
            "subagent/catalog",
            32,
            {"version": 3, "childId": CHILD_ID, "mode": "continuable", "name": "forked"},
        ),
        result(
            33,
            "call_mock_fork",
            text("started subagent forked"),
            meta={"kind": "activation", "name": "forked"},
        ),
        assistant(36, text("Forked.")),
    )
    write_session(
        tmp_path,
        CHILD_ID,
        header(
            CHILD_ID,
            parentSession=SESSION_ID,
            isSeeded=True,
            origin="subagent",
            delegationDepth=1,
        ),
        *inherited,
        event("session/end-seed", 23, {"inherited": True}),
        event("subagent/descriptor", 24, {"version": 3, "provider": "fork"}),
        user(32, "Greet."),
        assistant(35, text("Hello."), response="chatcmpl-mock-5"),
        turn_end(37, {"kind": "completed"}),
    )
    trajectory = DshHarness().parse_trajectory(parse_context(tmp_path))

    (child,) = trajectory.children_of(trajectory.root.trajectory_id) or ()
    assert [(step.source, text_of(step)) for step in child.steps] == [
        ("user", "Greet."),
        ("agent", "Hello."),
    ]
    assert child.steps[1].event_ids == ["message-35", "chatcmpl-mock-5"]
    spawn = trajectory.root.steps[-2]
    (spawned,) = spawn.actions
    assert [spawned.canonical.subagent.trajectory_id] == [child.trajectory_id]
    assert "parse_issues" not in (trajectory.root.trajectory.extensions or {}).get(ORBIT, {})


def test_mcp_calls_name_their_server_and_tool_unless_dsh_hashed_the_name(
    tmp_path: Path,
) -> None:
    record(tmp_path, "Use the tools.")
    names = (
        "mcp__proof__echo",
        "mcp__files__read_text_a7e1edac6ae9",
        "mcp__files__a_very_long_tool_name_that_goes_beyond__5b2da14ebb8b",
        "mcp__proof__",
        "bash",
    )
    write_session(
        tmp_path,
        SESSION_ID,
        header(),
        user(8, "Use the tools."),
        assistant(13, *(tool_call(f"call-{index}", name, {}) for index, name in enumerate(names))),
    )
    trajectory = DshHarness().parse_trajectory(parse_context(tmp_path))

    calls = trajectory.root.steps[1].actions
    assert [
        (call.canonical.mcp.server_name, call.canonical.mcp.tool_name)
        if call.canonical and call.canonical.mcp
        else None
        for call in calls
    ] == [
        ("proof", "echo"),
        None,
        None,
        None,
        None,
    ]


def test_an_attachment_id_names_no_file_outside_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside-secret.bin"
    outside.write_bytes(b"not the agent's")
    logs = tmp_path / "logs"
    (logs / ".dsh-orbit/attachments/v1/objects").mkdir(parents=True)
    record(logs, "Look.")
    # Its first two characters climb out of the objects directory, the rest to tmp_path,
    # padded with slashes to 64 characters.
    digest = "../" * 4 + "/" * 34 + "outside-secret.bin"
    assert len(digest) == 64
    identifier = f"sha256:{digest}"
    long = "sha256:" + "f" * 300
    write_session(
        logs,
        SESSION_ID,
        header(),
        user(8, "Look."),
        assistant(13, tool_call("img-1", "read_image", {}), tool_call("img-2", "read_image", {})),
        result(15, "img-1", {"type": "image", "attachment": {"attachmentId": identifier}}),
        result(16, "img-2", {"type": "image", "attachment": {"attachmentId": long}}),
    )
    read: list[Path] = []
    original = Path.read_bytes

    def spy(path: Path) -> bytes:
        read.append(path)
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", spy)
    trajectory = DshHarness().parse_trajectory(parse_context(logs))

    assert not [path for path in read if path.resolve() == outside or "attachments" in str(path)]
    assert trajectory.root.trajectory.extensions == {
        ORBIT: {
            "parse_issues": [
                {"reason": "attachment_unavailable", "attachment": identifier},
                {"reason": "attachment_unavailable", "attachment": long[:200]},
            ]
        }
    }


def test_a_tool_image_comes_from_the_attachment_store(tmp_path: Path) -> None:
    image = b"\x89PNG\r\n\x1a\nimage bytes"
    digest = hashlib.sha256(image).hexdigest()
    stored = tmp_path / ".dsh-orbit/attachments/v1/objects" / digest[:2] / digest
    stored.parent.mkdir(parents=True)
    stored.write_bytes(image)
    record(tmp_path, "Look.")

    def attached(identifier: str) -> dict[str, object]:
        reference = {"attachmentId": f"sha256:{identifier}", "mediaType": "image/png"}
        return {"type": "image", "attachment": reference | {"name": "shot.png"}}

    write_session(
        tmp_path,
        SESSION_ID,
        header(),
        user(8, "Look."),
        assistant(
            13,
            tool_call("img-1", "read_image", {"file_path": "shot.png"}),
            tool_call("img-2", "read_image", {"file_path": "gone.png"}),
        ),
        result(15, "img-1", text("image/png image"), attached(digest)),
        result(16, "img-2", attached("0" * 64), is_error=True),
    )
    trajectory = DshHarness().parse_trajectory(parse_context(tmp_path))

    found, missing = trajectory.root.steps[1].actions
    assert isinstance(found.output, list)
    assert [part.type for part in found.output] == ["text", "image"]
    assert found.output[1].source is not None
    assert (tmp_path / "episode" / found.output[1].source.uri).read_bytes() == image
    assert missing.output[0].text == "[image unavailable: shot.png]"
    assert missing.errored
    assert trajectory.root.trajectory.extensions == {
        ORBIT: {
            "parse_issues": [
                {"reason": "attachment_unavailable", "attachment": "sha256:" + "0" * 64}
            ]
        }
    }
