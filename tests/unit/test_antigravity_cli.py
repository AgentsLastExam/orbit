from __future__ import annotations

import json
import os
import shlex
import shutil
import sqlite3
import struct
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
from atif.v2 import StepMetrics
from tests.unit.test_cli_harnesses import FakeSandbox, resources, session

from orbit.core.config import load_run_config
from orbit.core.errors import AgentError, ConfigError
from orbit.core.harness import EffectiveAgentResources, ResolvedMcpServer, TrajectoryParseContext
from orbit.core.lock import AuthenticationProvenance
from orbit.core.taskspec import OperatingSystem, StreamableHttpMcpServer
from orbit.core.testkit import AutonomousHarnessConformance
from orbit.core.trajectory import (
    ORBIT,
    text_of,
)
from orbit.run import guestd
from orbit.run.cli.tasks import PRESET_DIR
from orbit.run.framework import MACOS_PYTHON
from orbit.run.harnesses._install import release_identity
from orbit.run.harnesses.antigravity_cli import AntigravityCliHarness, _acp_client
from orbit.run.harnesses.antigravity_cli import adapter as agy
from orbit.run.provenance import agent_provenance
from orbit.run.recording import BlobStore
from orbit.run.solver import build_harness

pytestmark = pytest.mark.unit

SETTINGS = "/home/agent/.gemini/antigravity-cli/settings.json"
MCP_CONFIG = "/home/agent/.gemini/config/mcp_config.json"
ROOT, CHILD = "root", "child"
BRAIN = ".gemini/antigravity-cli/brain"
MODEL = "gemini-3.8-flash"


def test_preset_is_complete_and_selects_the_gemini_provider() -> None:
    config = load_run_config(preset_path=PRESET_DIR / "antigravity-cli.toml")
    harness = build_harness(config)

    assert isinstance(harness, AntigravityCliHarness)
    assert (config.gateway.provider, config.gateway.dialect) == ("gemini", "gemini")
    assert (config.gateway.base_url, config.gateway.api_key_env) == ("", "")
    assert config.agent.version == harness.default_version
    assert set(config.agent.settings) == set(harness.settings_type.model_fields)
    assert config.agent.model in agy.CATALOG


@pytest.mark.parametrize(
    "settings",
    [
        {"efort": "high"},
        {"effort": 1},
        {"model": "x"},
        {"context_window": 100000},
        {"auto_compact_threshold": "80%"},
        {"max_output_tokens": 0},
    ],
)
def test_settings_are_strict(settings: dict[str, object]) -> None:
    with pytest.raises(ConfigError):
        AntigravityCliHarness(settings=settings)


def test_only_the_pinned_build_is_accepted() -> None:
    assert AntigravityCliHarness(cli_version="1.5.22").version() == "1.5.22"
    with pytest.raises(ConfigError, match=r"1\.5\.22 only"):
        AntigravityCliHarness(cli_version="1.4.7")


def test_release_table_pins_every_official_build() -> None:
    harness = AntigravityCliHarness()

    assert harness.release_assets is agy.RELEASE_ASSETS
    assert harness.integrity() == release_identity(agy.RELEASE_ASSETS)
    assert set(agy.RELEASE_ASSETS) == {
        (system, architecture)
        for system in (OperatingSystem.LINUX, OperatingSystem.WINDOWS)
        for architecture in ("x86_64", "aarch64")
    } | {(OperatingSystem.MACOS, "aarch64")}
    for (system, _), asset in agy.RELEASE_ASSETS.items():
        assert asset.url.startswith(agy._RELEASE)
        # Linux and macOS ship a tar.gz holding the executable; Windows ships the .exe itself.
        assert asset.member == (None if system is OperatingSystem.WINDOWS else "antigravity")


async def test_configuration_is_episode_local_and_selects_api_key_mode(tmp_path: Path) -> None:
    sandbox = FakeSandbox()
    harness = AntigravityCliHarness()
    effective = resources(tmp_path)

    harness.validate_resources(effective)
    await harness.install_resources(sandbox, session(model=MODEL), effective)  # type: ignore[arg-type]

    # Created as the agent: agy adds its own state to both directories.
    assert sandbox.commands[0] == [
        "mkdir",
        "-p",
        "/home/agent/.gemini/antigravity-cli/skills",
        "/home/agent/.gemini/config",
    ]
    assert json.loads(sandbox.files[SETTINGS]) == {"modelProvider": "gemini"}
    assert json.loads(sandbox.files[MCP_CONFIG]) == {
        "mcpServers": {
            "task-proof": {
                "command": "python3",
                "args": ["/home/agent/server.py"],
                "env": {"PROOF_HOME": "/home/agent"},
            }
        }
    }
    assert sandbox.uploads == [
        (
            str(effective.skills[0].path),
            "/home/agent/.gemini/antigravity-cli/skills/resource-proof",
        )
    ]
    assert all(b"token" not in data for data in sandbox.files.values())


@pytest.mark.parametrize(
    ("system", "home", "python"),
    [
        (OperatingSystem.LINUX, "/home/agent", guestd.PYTHON["linux"]),
        (OperatingSystem.WINDOWS, "C:/Users/Agent User", guestd.AGENT_PYTHON["windows"]),
        (OperatingSystem.MACOS, "/Users/admin", MACOS_PYTHON),
    ],
)
async def test_a_hook_denies_search_web_unless_the_task_network_is_open(
    tmp_path: Path, system: OperatingSystem, home: str, python: str
) -> None:
    """search_web runs Google Search on Google's side, and no agy setting removes it."""
    effective = resources(tmp_path)
    sandbox = FakeSandbox()
    await AntigravityCliHarness().install_resources(
        sandbox,  # type: ignore[arg-type]
        session(model=MODEL, home=home, os=system),
        effective,
    )
    config = home + "/.gemini/config"
    assert json.loads(sandbox.files[config + "/hooks.json"]) == {
        "orbit-provider-web-tools": {
            "PreToolUse": [
                {
                    "matcher": "search_web",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f'{python} -I "{config}/deny-search-web.py"',
                            "timeout": 10,
                        }
                    ],
                }
            ]
        }
    }
    script = tmp_path / "deny-search-web.py"
    script.write_bytes(sandbox.files[config + "/deny-search-web.py"])
    printed = subprocess.run(
        [sys.executable, "-I", str(script)], capture_output=True, text=True, check=True
    ).stdout
    assert json.loads(printed)["decision"] == "deny"

    opened = FakeSandbox()
    await AntigravityCliHarness().install_resources(
        opened,  # type: ignore[arg-type]
        session(model=MODEL, home=home, os=system, provider_web_tools=True),
        effective,
    )
    assert config + "/hooks.json" not in opened.files


async def test_subscription_resources_leave_native_consumer_mode_enabled() -> None:
    sandbox = FakeSandbox()
    harness = AntigravityCliHarness()
    await harness.install_resources(
        sandbox,  # type: ignore[arg-type]
        session(model="gemini-4-neon", authentication="subscription"),
        EffectiveAgentResources(),
    )
    assert json.loads(sandbox.files[SETTINGS]) == {}
    assert not any("oauth-token" in path for path in sandbox.files)
    assert harness.credentials == (".gemini/antigravity-cli/antigravity-oauth-token",)


@pytest.mark.parametrize("native_session_id", [None, ROOT])
async def test_subscription_command_uses_native_acp_in_the_sandbox(
    native_session_id: str | None,
) -> None:
    sandbox = FakeSandbox()
    command = await AntigravityCliHarness().prepare_command(
        "/home/agent/.orbit-harness/prompt.md",
        sandbox,  # type: ignore[arg-type]
        session(model="gemini-4-neon", authentication="subscription"),
        native_session_id=native_session_id,
    )
    argv = shlex.split(command.script.split("; exec ", 1)[1])
    assert argv[1] == "-I"
    assert argv[2] == "/home/agent/.orbit-harness/agy-acp-client.py"
    assert argv[3:] == [
        "/home/agent/.local/bin/agy",
        "/home/agent/.orbit-harness/prompt.md",
        "http://gateway",
        "gemini-4-neon-high",
        native_session_id or "",
    ]
    assert command.env["ORBIT_GATEWAY_TOKEN"] == "token"
    assert "GEMINI_API_KEY" not in command.env
    assert "GOOGLE_GEMINI_BASE_URL" not in command.env
    assert b"cloud_code_endpoint" in sandbox.files[argv[2]]
    assert command.session_id == native_session_id


async def test_subscription_refuses_unsupported_output_ceiling() -> None:
    with pytest.raises(ConfigError, match=r"catalog.*output ceiling"):
        await AntigravityCliHarness(settings={"max_output_tokens": 100}).prepare_command(
            "/home/agent/.orbit-harness/prompt.md",
            FakeSandbox(),  # type: ignore[arg-type]
            session(model="gemini-4-neon", authentication="subscription"),
            native_session_id=None,
        )


# A protocol peer, not an agent fixture: it checks the exact requests and leaves
# effects only in the Sandbox. The adapter's real-binary acceptance covers agy's own loop.
_ACP_PEER = """
import json
import os
from pathlib import Path
import sys

assert sys.argv[1:5] == ["acp", "--cloud_code_endpoint", "http://gateway", "--stdio"]
assert "--dangerously-skip-permissions" in sys.argv
assert "ORBIT_GATEWAY_TOKEN" not in os.environ
home = Path(os.environ["HOME"])
profile_path = home / ".gemini/antigravity-cli/antigravity-oauth-token"
profile = json.loads(profile_path.read_text())
assert profile["token"]["access_token"] == "episode-only"
assert profile_path.stat().st_mode & 0o777 == 0o600
scenario = os.environ["ACP_SCENARIO"]
session = "requested" if scenario in ("resume", "wrong_resume") else "created"

def send(value):
    print(json.dumps({"jsonrpc": "2.0", **value}), flush=True)

for line in sys.stdin:
    request = json.loads(line)
    method, params = request["method"], request["params"]
    result = {}
    if method == "initialize":
        assert params["clientCapabilities"]["terminal"] is False
        assert params["clientCapabilities"]["fs"]["readTextFile"] is False
        result = {"agentCapabilities": {"loadSession": True}}
    elif method in ("session/new", "session/load"):
        assert params["cwd"] == str(Path.cwd())
        if scenario in ("resume", "wrong_resume"):
            assert method == "session/load" and params["sessionId"] == "requested"
        else:
            assert method == "session/new"
        result = {
            "sessionId": "wrong" if scenario == "wrong_resume" else session,
            "models": {"availableModels": [{"modelId": "gemini-4-neon-high"}]},
        }
        if scenario == "missing_model":
            result["models"]["availableModels"] = [{"modelId": "gemini-4-neon-low"}]
    elif method == "session/set_model":
        assert params == {"sessionId": session, "modelId": "gemini-4-neon-high"}
    elif method == "session/prompt":
        assert params["prompt"] == [{"type": "text", "text": "line one\\n$HOME `verbatim`\\n"}]
        assert params["sessionId"] == session
        if scenario == "closed":
            sys.exit(0)
        if scenario == "rpc_error":
            send({"id": request["id"], "error": {"code": -32603, "message": "failed upstream"}})
            continue
        if scenario == "permission":
            send({
                "id": "tool-permission", "method": "session/request_permission",
                "params": {
                    "sessionId": session,
                    "options": [
                        {"kind": "reject_once", "optionId": "reject"},
                        {"kind": "allow_once", "optionId": "allow"},
                    ],
                },
            })
            permission = json.loads(sys.stdin.readline())
            assert permission["result"] == {"outcome": {"outcome": "selected", "optionId": "allow"}}
            Path("tool-proof.txt").write_text("executed in the Sandbox")
        send({"method": "session/update", "params": {
            "sessionId": session,
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {
                    "type": "text",
                    "text": (
                        "\\n\\u26a0 FAILED_PRECONDITION (code 400): limit reached\\n"
                        if scenario == "failed_call"
                        else "OK"
                    ),
                },
            },
        }})
        result = {"stopReason": "max_tokens" if scenario == "incomplete" else "end_turn"}
    else:
        raise AssertionError(method)
    send({"id": request["id"], "result": result})
"""


@pytest.mark.parametrize("scenario", ["new", "resume", "permission"])
def test_subscription_acp_client_delivers_native_turns_in_the_sandbox(
    tmp_path: Path, scenario: str
) -> None:
    result = _run_acp_peer(tmp_path, scenario)
    assert result.returncode == 0, result.stderr
    native = AntigravityCliHarness().read_result(result.stdout)
    assert native.error is None
    assert native.session_id == ("requested" if scenario == "resume" else "created")
    assert native.final_message == "OK"
    assert "episode-only" not in result.stdout + result.stderr
    if scenario == "permission":
        assert (tmp_path / "tool-proof.txt").read_text() == "executed in the Sandbox"


@pytest.mark.parametrize(
    ("scenario", "error"),
    [
        ("missing_model", "offers no"),
        ("rpc_error", "failed upstream"),
        ("closed", "closed ACP stdout"),
        ("incomplete", "max_tokens"),
        ("wrong_resume", "loaded a different ACP session"),
        ("failed_call", "FAILED_PRECONDITION (code 400): limit reached"),
    ],
)
def test_subscription_acp_client_reports_failed_or_incomplete_turns(
    tmp_path: Path, scenario: str, error: str
) -> None:
    result = _run_acp_peer(tmp_path, scenario)
    assert result.returncode == 1
    native = AntigravityCliHarness().read_result(result.stdout)
    assert native.session_id == ("requested" if scenario == "wrong_resume" else "created")
    assert native.error is not None and error in native.error


def _run_acp_peer(tmp_path: Path, scenario: str) -> subprocess.CompletedProcess[str]:
    binary = tmp_path / "agy"
    binary.write_text(f"#!{sys.executable}\n{_ACP_PEER}")
    binary.chmod(0o700)
    prompt = tmp_path / "prompt.txt"
    prompt.write_bytes(b"line one\n$HOME `verbatim`\n")
    (tmp_path / ".orbit-harness").mkdir()
    return subprocess.run(
        [
            sys.executable,
            "-I",
            str(Path(_acp_client.__file__)),
            str(binary),
            str(prompt),
            "http://gateway",
            "gemini-4-neon-high",
            "requested" if scenario in ("resume", "wrong_resume") else "",
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "HOME": str(tmp_path),
            "ORBIT_GATEWAY_TOKEN": "episode-only",
            "ACP_SCENARIO": scenario,
        },
        text=True,
        capture_output=True,
        timeout=10,
    )


async def test_http_mcp_servers_use_the_native_url_form() -> None:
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
    await AntigravityCliHarness().install_resources(
        sandbox,  # type: ignore[arg-type]
        session(model=MODEL),
        EffectiveAgentResources(mcp_servers=(remote,)),
    )

    assert json.loads(sandbox.files[MCP_CONFIG]) == {
        "mcpServers": {"remote": {"serverUrl": "https://mcp.example/mcp"}}
    }


@pytest.mark.parametrize(
    ("model", "named"),
    [
        # The run's model's own catalog entry, under the name agy's catalog gives it.
        (MODEL, MODEL),
        ("gemini-3.1-pro-preview", "gemini-3.1-pro"),
        # Outside the catalog, agy's custom model of the run's model's name.
        ("gemini-5-pro", "gemini-api://gemini-5-pro"),
    ],
)
async def test_agy_is_told_a_name_it_runs_and_the_lock_records_it(model: str, named: str) -> None:
    harness = AntigravityCliHarness()
    command = await harness.prepare_command(
        "/home/agent/.orbit-harness/prompt.md",
        FakeSandbox(),  # type: ignore[arg-type]
        session(model=model),
        native_session_id=None,
    )

    argv = shlex.split(command.script.split(" && ")[1].split(" < ")[0])
    assert argv[argv.index("--model") + 1] == named
    agent = agent_provenance(harness, model)
    assert (agent.model, agent.native_model) == (model, None if named == model else named)
    assert ("native_model" in agent.model_dump()) is (named != model)


@pytest.mark.parametrize(("effort", "named"), [("high", "gemini-4-neon-high"), ("default", None)])
async def test_a_personal_login_names_the_catalog_entry_at_the_configured_effort(
    effort: str, named: str | None
) -> None:
    harness = AntigravityCliHarness(settings={"effort": effort})
    command = await harness.prepare_command(
        "/home/agent/.orbit-harness/prompt.md",
        FakeSandbox(),  # type: ignore[arg-type]
        session(model="gemini-4-neon", authentication="subscription"),
        native_session_id=None,
    )

    assert shlex.split(command.script.split("; exec ", 1)[1])[6] == (named or "gemini-4-neon")
    agent = agent_provenance(
        harness,
        "gemini-4-neon",
        authentication=AuthenticationProvenance(requested="subscription", effective="subscription"),
    )
    assert agent.native_model == named


@pytest.mark.parametrize("effort", ["low", "xhigh", "max", "unknown"])
async def test_any_model_and_effort_reach_agy_unchecked(effort: str) -> None:
    """agy refuses an effort the model's entry lacks, and the API a model it does not serve;
    Orbit refuses neither."""
    harness = AntigravityCliHarness(settings={"effort": effort})
    await harness.install_resources(
        FakeSandbox(),  # type: ignore[arg-type]
        session(model="test-model"),
        EffectiveAgentResources(),
    )
    command = await harness.prepare_command(
        "/home/agent/.orbit-harness/prompt.md",
        FakeSandbox(),  # type: ignore[arg-type]
        session(model="test-model"),
        native_session_id=None,
    )
    assert f"--model gemini-api://test-model --effort {effort}" in command.script


@pytest.mark.parametrize("native_session_id", [None, ROOT])
async def test_command_feeds_the_prompt_file_on_stdin_and_points_at_the_gateway(
    native_session_id: str | None,
) -> None:
    prompt = "/home/agent/.orbit-harness/prompt.md"
    command = await AntigravityCliHarness().prepare_command(
        prompt,
        FakeSandbox(),  # type: ignore[arg-type]
        session(model="gemini-3.1-pro-preview"),
        native_session_id=native_session_id,
    )

    wrapper, launch = command.script.split(" && ")
    assert wrapper.startswith("unset GOOGLE_API_KEY AGY_ADC_AUTH ")
    assert wrapper.endswith(f"{prompt} /home/agent/.orbit-harness/request.jsonl")
    assert launch.endswith("< /home/agent/.orbit-harness/request.jsonl")
    argv = launch.split(" < ")[0].split()
    assert argv[0] == "/home/agent/.local/bin/agy"
    assert argv[1:9] == [
        "--dangerously-skip-permissions",
        "--print-timeout=0s",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--model",
        "gemini-3.1-pro",
    ]
    assert argv[9:11] == ["--effort", "high"]
    assert argv[11:] == ([] if native_session_id is None else ["--conversation", ROOT])
    assert command.session_id == native_session_id
    assert command.env["GEMINI_API_KEY"] == "token"
    assert command.env["GOOGLE_GEMINI_BASE_URL"] == "http://gateway"
    assert command.env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
    assert command.env["HOME"] == "/home/agent"
    assert "--gemini_dir" not in command.script


async def test_default_effort_leaves_the_native_choice() -> None:
    command = await AntigravityCliHarness(settings={"effort": "default"}).prepare_command(
        "/home/agent/.orbit-harness/prompt.md",
        FakeSandbox(),  # type: ignore[arg-type]
        session(model=MODEL),
        native_session_id=None,
    )
    assert "--effort" not in command.script


async def test_compaction_threshold_and_output_ceiling_are_agy_s_variables() -> None:
    settings = {"auto_compact_threshold": 300000, "max_output_tokens": 32000}
    declared, unset = [
        await AntigravityCliHarness(settings=chosen).prepare_command(
            "/home/agent/.orbit-harness/prompt.md",
            FakeSandbox(),  # type: ignore[arg-type]
            session(model="gemini-3.5-flash"),
            native_session_id=None,
        )
        for chosen in (settings, {})
    ]
    assert declared.env["AGY_CLI_AUTO_COMPACT_OVERRIDE"] == "300000"
    assert declared.env["AGY_CLI_MODEL_MAX_OUTPUT_TOKENS"] == "32000"
    variables = {"AGY_CLI_AUTO_COMPACT_OVERRIDE", "AGY_CLI_MODEL_MAX_OUTPUT_TOKENS"}
    assert not variables & set(unset.env)


async def test_an_output_ceiling_is_refused_for_a_catalog_model_agy_ignores_it_for() -> None:
    harness = AntigravityCliHarness(settings={"max_output_tokens": 32000})
    with pytest.raises(ConfigError, match="outside its catalog"):
        await harness.prepare_command(
            "/home/agent/.orbit-harness/prompt.md",
            FakeSandbox(),  # type: ignore[arg-type]
            session(model=MODEL),
            native_session_id=None,
        )


async def test_windows_command_runs_the_exe_with_the_framework_python() -> None:
    sandbox = FakeSandbox(stdout=r"C:\Windows\System32")
    command = await AntigravityCliHarness().prepare_command(
        "C:/Users/agent/.orbit-harness/prompt.md",
        sandbox,  # type: ignore[arg-type]
        session(model=MODEL, home="C:/Users/agent", os=OperatingSystem.WINDOWS),
        native_session_id=None,
    )
    assert f"; {guestd.AGENT_PYTHON['windows']} -Ic " in command.script
    assert "C:/Users/agent/.local/bin/agy.exe --dangerously-skip-permissions" in command.script
    assert command.env["HOME"] == "C:/Users/agent"


async def test_macos_command_wraps_the_prompt_with_the_framework_python() -> None:
    command = await AntigravityCliHarness().prepare_command(
        "/Users/agent/.orbit-harness/prompt.md",
        FakeSandbox(),  # type: ignore[arg-type]
        session(model=MODEL, home="/Users/agent", os=OperatingSystem.MACOS),
        native_session_id=None,
    )
    assert f"; {MACOS_PYTHON} -Ic " in command.script


@pytest.mark.parametrize(
    "prompt", ["Use the probe MCP.\nThen report.\n\n", "'quoted' $HOME `cmd` 多行\r\nend"]
)
def test_request_wrapper_carries_the_prompt_file_exactly(tmp_path: Path, prompt: str) -> None:
    source, request = tmp_path / "prompt.md", tmp_path / "request.jsonl"
    source.write_bytes(prompt.encode())
    subprocess.run(
        [sys.executable, "-I", "-c", agy._REQUEST, str(source), str(request)], check=True
    )

    data = request.read_bytes()
    assert data.endswith(b"\n") and data.count(b"\n") == 1
    assert json.loads(data) == {"event": "user", "message": {"content": prompt}}


@pytest.mark.parametrize(
    ("stdout", "session_id", "final", "error"),
    [
        (
            '{"event":"init","conversation_id":"c1","init":{}}\n'
            '{"event":"result","result":{"conversation_id":"c1","status":"SUCCESS",'
            '"response":"PONG\\n"}}\n',
            "c1",
            "PONG",
            None,
        ),
        (
            '{"event":"result","result":{"conversation_id":"c1","status":"ERROR",'
            '"response":"","error":"Error 429, Status: RESOURCE_EXHAUSTED"}}\n',
            "c1",
            None,
            "Error 429, Status: RESOURCE_EXHAUSTED",
        ),
        ('{"event":"init","conversation_id":"c1","init":{}}\n', "c1", None, "without a result"),
    ],
)
def test_result_reports_the_conversation_and_its_terminal_status(
    stdout: str, session_id: str, final: str | None, error: str | None
) -> None:
    result = AntigravityCliHarness().read_result(stdout)
    assert (result.session_id, result.final_message) == (session_id, final)
    assert (result.error is None) if error is None else (error in str(result.error))


async def test_a_failed_turn_raises_with_the_native_reason() -> None:
    sandbox = FakeSandbox(exit_code=3, stderr='AGY_ERROR: {"status":"INVALID_ARGUMENT"}\n')
    sandbox.native_stdout = (
        b'{"event":"result","result":{"conversation_id":"c1","status":"ERROR",'
        b'"error":"Error 400, Message: bad request"}}\n'
    )
    with pytest.raises(AgentError, match="Error 400"):
        await AntigravityCliHarness().launch(
            "Do it.",
            sandbox,  # type: ignore[arg-type]
            session(model=MODEL),
            timeout_sec=60,
        )


def test_session_files_are_the_conversation_brain_and_database() -> None:
    harness = AntigravityCliHarness()
    brain = f"{BRAIN}/{ROOT}"
    assert harness.is_session_file(PurePosixPath(f"{brain}/.system_generated/x.jsonl"), ROOT)
    assert harness.is_session_file(
        PurePosixPath(f".gemini/antigravity-cli/conversations/{ROOT}.db"), ROOT
    )
    assert not harness.is_session_file(PurePosixPath(brain), ROOT)
    assert not harness.is_session_file(PurePosixPath(f"{brain}x/a.json"), ROOT)
    assert not harness.is_session_file(
        PurePosixPath(f".gemini/antigravity-cli/conversations/{ROOT}.db-wal"), ROOT
    )


def _logs(
    tmp_path: Path,
    turns: list[tuple[str, list[dict[str, Any]]]],
    conversations: dict[str, list[dict[str, Any]]] | None = None,
) -> TrajectoryParseContext:
    """Logs laid out as agy leaves them, written for one case.

    ``turns`` holds each invocation's prompt and the stream-json events it printed;
    ``conversations`` holds each conversation's step records for its full transcript.
    """
    logs = tmp_path / "logs"
    stdout, recorded = "", []
    for prompt, events in turns:
        recorded.append({"prompt": prompt, "stdout_offset": len(stdout.encode())})
        stdout += _jsonl(events)
    _write(logs / ".orbit-harness/invocations.jsonl", _jsonl(recorded))
    _write(logs / ".orbit-harness/stdout.log", stdout)
    for conversation, records in (conversations or {}).items():
        _write(_generated(logs, conversation) / "logs/transcript_full.jsonl", _jsonl(records))
    return TrajectoryParseContext(
        episode_id="episode",
        trajectory_id="trajectory",
        instruction="unused: the invocation record names the prompt",
        logs_dir=logs,
        model=MODEL,
        agent_version="1.5.22",
        blobs=BlobStore(tmp_path / "blobs"),
    )


def _generated(logs: Path, conversation: str) -> Path:
    return logs / BRAIN / conversation / ".system_generated"


def _jsonl(items: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(item) + "\n" for item in items)


def _write(path: Path, data: str | bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_text(data)


def _turn(response: str, *events: dict[str, Any], **result: Any) -> list[dict[str, Any]]:
    """One invocation's stdout: agy names the conversation first and reports its end last."""
    end = {"conversation_id": ROOT, "status": "SUCCESS", "response": response, **result}
    return [{"event": "init", "conversation_id": ROOT}, *events, {"event": "result", "result": end}]


def _tool_event(step: int, name: str) -> dict[str, Any]:
    update = {"step_index": step, "step_type": "tool", "tool_name": name}
    return {"event": "step_update", "step_update": update}


def _user(step: int, text: str) -> dict[str, Any]:
    content = f"<USER_REQUEST>\n{text}\n</USER_REQUEST>"
    return {"step_index": step, "type": "USER_INPUT", "content": content}


def _planner(
    step: int, text: str, *calls: tuple[str, dict[str, Any]], **fields: Any
) -> dict[str, Any]:
    tool_calls = [{"name": name, "args": args} for name, args in calls]
    return {
        "step_index": step,
        "type": "PLANNER_RESPONSE",
        "content": text,
        "tool_calls": tool_calls,
        **fields,
    }


def _result(step: int, content: str, **fields: Any) -> dict[str, Any]:
    return {"step_index": step, "type": "GENERIC", "content": content, **fields}


def _messages(step: int, *sent: tuple[str, str]) -> dict[str, Any]:
    """A SYSTEM_MESSAGE record delivering each (sender, content) message."""
    lines = "".join(
        f"[Message] timestamp=t sender={sender} priority=p content={content}\n"
        for sender, content in sent
    )
    return {
        "step_index": step,
        "type": "SYSTEM_MESSAGE",
        "content": f"<SYSTEM_MESSAGE>\n{lines}</SYSTEM_MESSAGE>",
    }


PNG = b"\x89PNG\r\n\x1a\n"


def test_parser_follows_the_native_session_through_tools_mcp_images_and_resume(
    tmp_path: Path,
) -> None:
    image = f"file:///home/agent/{BRAIN}/{ROOT}/.system_generated/logs/media/step_6_media_0.png"
    snap = {"ServerName": "probe", "ToolName": "snap", "Arguments": {}}
    context = _logs(
        tmp_path,
        [
            (
                "Probe.\n",
                _turn(
                    "Done.",
                    _tool_event(2, "run_command"),
                    _tool_event(3, "read_file"),
                    _tool_event(5, "call_mcp_tool"),
                    _tool_event(6, "call_mcp_tool"),
                ),
            ),
            ("Continue.", _turn("Again.")),
        ],
        {
            ROOT: [
                _user(0, "Probe."),
                _planner(
                    1,
                    "Running.",
                    ("run_command", {"CommandLine": "ls x"}),
                    ("read_file", {"Path": "x"}),
                    thinking="Look first.",
                    input_tokens=6,
                    cache_read_tokens=4,
                    output_tokens=1,
                ),
                _result(2, "Exit code 2."),
                _result(3, "failed", status="ERROR", error="no such file"),
                _planner(
                    4,
                    "",
                    (
                        "call_mcp_tool",
                        {"ServerName": "probe", "ToolName": "echo", "Arguments": {"text": "hi"}},
                    ),
                    ("call_mcp_tool", snap),
                ),
                _result(5, "echo:hi"),
                _result(6, "a screenshot", media=[{"mime_type": "image/png", "uri": image}]),
                _planner(7, "Done."),
                _user(8, "Continue."),
                _messages(9, ("system", "Notice.")),
                _planner(10, "Again."),
            ]
        },
    )
    generated = _generated(context.logs_dir, ROOT)
    _write(generated / "logs/media/step_6_media_0.png", PNG)
    # agy writes the offloaded image twice; the second copy holds the same bytes.
    _write(generated / "steps/6/media_0.png", PNG)
    harness = AntigravityCliHarness()
    AutonomousHarnessConformance.check_parser_is_pure(harness, context)
    trajectory = harness.parse_trajectory(context)
    steps = trajectory.root.steps

    assert trajectory.root.session_id == ROOT
    assert [step.source for step in steps] == [
        "user",
        "agent",
        "agent",
        "agent",
        "user",
        "system",
        "agent",
    ]
    # The prompt is the one sent, not the record's wrapped copy of it.
    assert (text_of(steps[0]), text_of(steps[4])) == ("Probe.\n", "Continue.")
    assert "Notice." in str(text_of(steps[5]))

    tools = steps[1]
    assert (text_of(tools), tools.content[0].reasoning.text) == ("Running.", "Look first.")
    assert [call.name for call in tools.actions] == ["run_command", "read_file"]
    assert tools.actions[0].arguments == {"CommandLine": "ls x"}  # type: ignore[index]
    assert tools.metrics is not None
    assert (tools.metrics.input_tokens, tools.metrics.cache_read_tokens) == (10, 4)
    shell, missing = tools.actions
    assert (shell.output[0].text, shell.extensions) == ("Exit code 2.", None)
    assert missing.errored and missing.error.message == "no such file"

    echo, screenshot = steps[2].actions
    assert (echo.name, echo.arguments) == ("mcp__probe__echo", {"text": "hi"})
    assert (echo.canonical.mcp.server_name, echo.canonical.mcp.tool_name) == ("probe", "echo")
    assert echo.extensions == {ORBIT: {"native_tool": "call_mcp_tool"}}
    results = {result.action_id: result for result in steps[2].actions}  # type: ignore[union-attr]
    assert results[echo.action_id].output[0].text == "echo:hi"
    text, picture = results[screenshot.action_id].output  # type: ignore[misc]
    assert (text.text, picture.source.media_type) == ("a screenshot", "image/png")  # type: ignore[union-attr]

    assert (text_of(steps[3]), text_of(steps[6])) == ("Done.", "Again.")
    assert trajectory.root.trajectory.extensions is None


SPAWN_RECORD = f"{BRAIN}/{ROOT}/.system_generated/subagents/{CHILD}.json"
CHILD_TRANSCRIPT = f"{BRAIN}/{CHILD}/.system_generated/logs/transcript_full.jsonl"


def _spawning(tmp_path: Path) -> TrajectoryParseContext:
    """The root's invoke_subagent result at step 2 spawned CHILD, which its record names."""
    context = _logs(
        tmp_path,
        [("Delegate.", _turn("Done."))],
        {
            ROOT: [
                _user(0, "Delegate."),
                _planner(1, "", ("invoke_subagent", {"Prompt": "Say hi."})),
                _result(2, "Started child."),
                _planner(3, "Done."),
            ],
            CHILD: [
                _messages(0, (ROOT, "Say hi.")),
                _planner(1, "hi"),
                _messages(2, ("task-1", "Timer fired.")),
                _messages(3, (ROOT, "Again.")),
                _planner(4, "hi again"),
            ],
        },
    )
    _write(
        context.logs_dir / SPAWN_RECORD,
        json.dumps({"conversationId": CHILD, "spawnStepIndex": 2}),
    )
    return context


def test_an_image_agy_saved_instead_of_inlining_is_the_results_image(tmp_path: Path) -> None:
    saved = f"file:///home/agent/{BRAIN}/{ROOT}/.system_generated/steps/2/media_0.png"
    snap = {"ServerName": "desk", "ToolName": "screenshot", "Arguments": {}}
    context = _logs(
        tmp_path,
        [("Look.", _turn("Done.", _tool_event(2, "call_mcp_tool")))],
        {
            ROOT: [
                _user(0, "Look."),
                _planner(1, "", ("call_mcp_tool", snap)),
                _result(2, f"Screenshot captured\n[Resource offloaded to {saved}]"),
                _planner(3, "Done."),
            ]
        },
    )
    _write(_generated(context.logs_dir, ROOT) / "steps/2/media_0.png", PNG)
    trajectory = AntigravityCliHarness().parse_trajectory(context)

    (result,) = trajectory.root.steps[1].actions
    text, image = result.output  # type: ignore[misc]
    assert text.text.startswith("Screenshot captured")
    assert (tmp_path / "blobs" / image.source.uri).read_bytes() == PNG  # type: ignore[union-attr]
    assert trajectory.root.trajectory.extensions is None


def test_parser_embeds_a_subagent_where_it_was_spawned(tmp_path: Path) -> None:
    trajectory = AntigravityCliHarness().parse_trajectory(_spawning(tmp_path))

    spawn = trajectory.root.steps[1]
    (result,) = spawn.actions
    ref = result.canonical.subagent
    (child,) = trajectory.children_of(trajectory.root.trajectory_id) or ()
    assert (child.session_id, ref.trajectory_id) == (CHILD, child.trajectory_id)
    assert child.trajectory_id == f"trajectory-subagent-{CHILD}"
    # What the parent sent is the subagent's user turns; other senders' messages are not.
    assert [(step.source, text_of(step)) for step in child.steps if step.source != "system"] == [
        ("user", "Say hi."),
        ("agent", "hi"),
        ("user", "Again."),
        ("agent", "hi again"),
    ]
    (notice,) = [step for step in child.steps if step.source == "system"]
    assert "Timer fired." in str(text_of(notice))
    assert trajectory.root.session_id == ROOT
    assert trajectory.root.trajectory.extensions is None


def _subagent_issues(context: TrajectoryParseContext) -> tuple[list[str], list[dict]]:
    trajectory = AntigravityCliHarness().parse_trajectory(context)
    issues = trajectory.root.trajectory.extensions[ORBIT]["parse_issues"]  # type: ignore[index]
    assert trajectory.children_of(trajectory.root.trajectory_id) == []
    assert not any(
        result.canonical and result.canonical.subagent and result.canonical.subagent.trajectory_id
        for step in trajectory.root.steps
        for result in step.actions
    )
    unlinked = [issue["source"] for issue in issues if issue["reason"] == "unlinked_subagent"]
    return unlinked, issues


def test_a_conversation_no_spawn_record_links_is_unlinked(tmp_path: Path) -> None:
    context = _spawning(tmp_path)
    (context.logs_dir / SPAWN_RECORD).unlink()

    unlinked, _ = _subagent_issues(context)
    assert unlinked == [CHILD_TRANSCRIPT]


def test_without_the_root_transcript_every_conversation_is_unconverted(tmp_path: Path) -> None:
    context = _spawning(tmp_path)
    (_generated(context.logs_dir, ROOT) / "logs/transcript_full.jsonl").unlink()

    issues = (
        AntigravityCliHarness()
        .parse_trajectory(context)
        .root.trajectory.extensions[ORBIT]["parse_issues"]
    )  # type: ignore[index]
    (unconverted,) = [issue for issue in issues if issue["reason"] == "unconverted_native_sessions"]
    assert unconverted["sources"] == [CHILD_TRANSCRIPT]


def test_a_spawn_record_whose_step_has_no_result_links_nothing(tmp_path: Path) -> None:
    context = _spawning(tmp_path)
    _write(
        context.logs_dir / SPAWN_RECORD,
        json.dumps({"conversationId": CHILD, "spawnStepIndex": 99}),
    )

    unlinked, _ = _subagent_issues(context)
    assert unlinked == [CHILD_TRANSCRIPT]


def test_a_spawned_conversation_without_records_is_unlinked(tmp_path: Path) -> None:
    context = _spawning(tmp_path)
    (context.logs_dir / CHILD_TRANSCRIPT).write_text("")

    unlinked, _ = _subagent_issues(context)
    assert unlinked == [CHILD_TRANSCRIPT]


def test_a_spawn_record_naming_a_missing_conversation_is_unlinked(tmp_path: Path) -> None:
    context = _spawning(tmp_path)
    shutil.rmtree(context.logs_dir / BRAIN / CHILD)

    unlinked, _ = _subagent_issues(context)
    assert unlinked == [SPAWN_RECORD]


DEFINITION = {"Name": "tester", "Description": "Tests.", "SystemPrompt": "Test things."}
RECORDS = [
    _user(0, "Run it."),
    _planner(1, "", ("schedule", {"DurationSeconds": 300}), ("define_subagent", DEFINITION)),
    _result(2, "Timer running in the background."),
    _result(3, "Defined tester."),
    _messages(4, ("system", "Notice.")),
    _planner(5, "Done."),
]


def _session(tmp_path: Path, *events: dict[str, Any]) -> TrajectoryParseContext:
    """One turn: a timer in the background, a subagent definition and a notice."""
    return _logs(tmp_path, [("Run it.", _turn("Done.", *events))], {ROOT: RECORDS})


def test_a_step_output_its_record_lacks_is_kept_on_the_result(tmp_path: Path) -> None:
    context = _session(tmp_path)
    # The timer was cancelled after the model received its running notice.
    _write(_generated(context.logs_dir, ROOT) / "steps/2/output.txt", "Wait cancelled.\n")
    trajectory = AntigravityCliHarness().parse_trajectory(context)

    timer = trajectory.root.steps[1].actions[0]
    assert timer.output[0].text == "Timer running in the background."
    assert timer.extensions == {ORBIT: {"final_output": "Wait cancelled.\n"}}
    assert trajectory.root.trajectory.extensions is None


def test_files_beside_a_converted_conversation_are_not_named(tmp_path: Path) -> None:
    """agy's copies and task logs are not sessions, whatever they hold."""
    context = _session(tmp_path)
    generated = _generated(context.logs_dir, ROOT)
    _write(generated / "logs/transcript.jsonl", _jsonl([{**RECORDS[5], "content": "Not this."}]))
    _write(generated / "tasks/task-1.log", "Timer fired.")

    assert AntigravityCliHarness().parse_trajectory(context).root.trajectory.extensions is None


def _proto(*fields: tuple[int, int | float | bytes]) -> bytes:
    """A protobuf message: an int field as a varint, a float as 32 bits, bytes as such."""

    def varint(value: int) -> bytes:
        out = b""
        while value >= 0x80:
            out += bytes([value & 0x7F | 0x80])
            value >>= 7
        return out + bytes([value])

    data = b""
    for number, value in fields:
        if isinstance(value, bytes):
            data += varint(number << 3 | 2) + varint(len(value)) + value
        elif isinstance(value, float):
            data += varint(number << 3 | 5) + struct.pack("<f", value)
        else:
            data += varint(number << 3) + varint(value)
    return data


def _stored(nanos: int, response_id: str | None = None) -> bytes:
    """A step's ``CortexStepMetadata`` as agy stores it, created at 2026-11-27T21:15:18 plus
    ``nanos``, with the model call's response ID. Its source and cost, which the parser
    skips, stand for the fields of other wire types around those it reads."""
    created = _proto((1, 1_795_814_118), (2, nanos))
    usage = _proto((7, response_id.encode())) if response_id else None
    return _proto((1, created), (3, 2), (10, 0.5), *([(9, usage)] if usage else []))


def _database(logs: Path, conversation: str, steps: dict[int, bytes | None]) -> None:
    path = logs / f".gemini/antigravity-cli/conversations/{conversation}.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute("create table steps (idx integer primary key, metadata blob)")
        connection.executemany("insert into steps values (?, ?)", steps.items())
    connection.close()


def test_steps_take_their_database_times_and_each_call_its_usage_and_response(
    tmp_path: Path,
) -> None:
    second = "2026-11-27T21:15:18Z"
    context = _logs(
        tmp_path,
        [("Go.", _turn("Again."))],
        {
            ROOT: [
                {**_user(0, "Go."), "created_at": second},
                _planner(
                    1,
                    "Running.",
                    ("run_command", {"CommandLine": "ls"}),
                    created_at=second,
                    input_tokens=6,
                    cache_read_tokens=4,
                    output_tokens=3,
                ),
                _result(2, "task.json"),
                # A null cache count: none.
                _planner(
                    3,
                    "Done.",
                    created_at=second,
                    input_tokens=2,
                    cache_read_tokens=None,
                    output_tokens=1,
                ),
                # Beyond the database, with a count that cannot be read or is missing.
                _planner(4, "Again.", created_at=second, input_tokens=2, output_tokens="many"),
                _planner(5, "Once more.", created_at=second, input_tokens=2),
                # Usage that reports no tokens: none.
                _planner(6, "Idle.", created_at=second, input_tokens=0, output_tokens=0),
            ]
        },
    )
    _database(
        context.logs_dir,
        ROOT,
        {
            0: _stored(100_000_000),
            # Nanoseconds below a microsecond are dropped.
            1: _stored(200_000_999, "resp-1"),
            2: None,
            # Its call recorded no response ID.
            3: _stored(300_000_000),
        },
    )
    trajectory = AntigravityCliHarness().parse_trajectory(context)

    assert [(step.source, step.start_time) for step in trajectory.root.steps] == [
        ("user", "2026-11-27T21:15:18.100000Z"),
        ("agent", "2026-11-27T21:15:18.200000Z"),
        ("agent", "2026-11-27T21:15:18.300000Z"),
        *[("agent", second)] * 3,
    ]
    assert [step.metrics for step in trajectory.root.steps] == [
        None,
        StepMetrics(input_tokens=10, output_tokens=3, cache_read_tokens=4),
        StepMetrics(input_tokens=2, output_tokens=1, cache_read_tokens=0),
        *[None] * 3,
    ]
    assert [step.event_ids or None for step in trajectory.root.steps] == [
        None,
        ["resp-1"],
        *[None] * 4,
    ]
    transcript = f"{BRAIN}/{ROOT}/.system_generated/logs/transcript_full.jsonl"
    assert trajectory.root.trajectory.extensions == {
        ORBIT: {
            "parse_issues": [
                {"source": transcript, "reason": "invalid_token_usage", "step_index": index}
                for index in (4, 5)
            ]
        }
    }


def test_an_unreadable_database_or_step_metadata_is_reported(tmp_path: Path) -> None:
    context = _spawning(tmp_path)
    database = ".gemini/antigravity-cli/conversations"
    _write(context.logs_dir / f"{database}/{ROOT}.db", "not a database")
    # A length that runs past the end of the data.
    _database(context.logs_dir, CHILD, {1: b"\x0a\x05\x08"})

    trajectory = AntigravityCliHarness().parse_trajectory(context)

    assert all(
        step.start_time is None and step.extensions is None for step in trajectory.root.steps
    )
    issues = trajectory.root.trajectory.extensions[ORBIT]["parse_issues"]  # type: ignore[index]
    assert [(issue["source"], issue["reason"]) for issue in issues] == [
        (f"{database}/{ROOT}.db", "native_store_unreadable"),
        (f"{database}/{CHILD}.db", "invalid_step_metadata"),
    ]
    assert issues[1]["step_index"] == 1


def test_a_subagent_s_steps_take_its_own_database_times_and_responses(tmp_path: Path) -> None:
    context = _spawning(tmp_path)
    _database(context.logs_dir, CHILD, {1: _stored(5_000, "resp-child")})

    (child,) = AntigravityCliHarness().parse_trajectory(context).trajectories[1:] or ()

    (hi,) = [step for step in child.steps if text_of(step) == "hi"]
    assert hi.start_time == "2026-11-27T21:15:18.000005Z"
    assert hi.event_ids == ["resp-child"]


def test_parser_keeps_retries_and_the_stdout_failure(tmp_path: Path) -> None:
    failure = "agent executor error: Error 429"
    context = _logs(
        tmp_path,
        [("Go.", _turn("", status="ERROR", error=failure))],
        {
            ROOT: [
                _user(0, "Go."),
                {"step_index": 1, "type": "ERROR_MESSAGE", "error": "API error (attempt 1)"},
                {"step_index": 2, "type": "ERROR_MESSAGE", "error": "API error (attempt 2)"},
            ]
        },
    )
    steps = AntigravityCliHarness().parse_trajectory(context).root.steps

    assert [(step.source, text_of(step)) for step in steps] == [
        ("user", "Go."),
        ("system", "API error (attempt 1)"),
        ("system", "API error (attempt 2)"),
        ("system", failure),
    ]


def test_without_the_native_session_each_turn_comes_from_stdout(tmp_path: Path) -> None:
    context = _logs(tmp_path, [("First.", _turn("One.\n")), ("Second.", _turn("Two."))])
    trajectory = AntigravityCliHarness().parse_trajectory(context)

    assert [(step.source, text_of(step)) for step in trajectory.root.steps] == [
        ("user", "First."),
        ("agent", "One."),
        ("user", "Second."),
        ("agent", "Two."),
    ]
    assert (
        trajectory.root.trajectory.extensions[ORBIT]["parse_issues"][0]["reason"]
        == "native_session_unavailable"
    )  # type: ignore[index]


def test_a_result_the_stdout_attributes_to_another_tool_is_an_issue(tmp_path: Path) -> None:
    context = _session(tmp_path, _tool_event(2, "x"), _tool_event(3, "define_subagent"))
    issues = (
        AntigravityCliHarness()
        .parse_trajectory(context)
        .root.trajectory.extensions[ORBIT]["parse_issues"]
    )  # type: ignore[index]

    assert issues == [
        {"reason": "tool_result_mismatch", "step_index": 2, "expected": "schedule", "observed": "x"}
    ]
