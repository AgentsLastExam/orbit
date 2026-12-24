from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import ClassVar

import pytest
import zstandard
from atif.v2 import (
    StepMetrics,
    TrajectoryWithSteps,
)
from pydantic import ValidationError

from orbit.core.config import load_run_config
from orbit.core.errors import (
    AgentError,
    AgentUnsupportedError,
    ConfigError,
    NativeContinuationError,
    PhaseTimeoutError,
)
from orbit.core.harness import (
    EffectiveAgentResources,
    HarnessSession,
    ResolvedMcpServer,
    ResolvedSkill,
    TrajectoryParseContext,
)
from orbit.core.sandbox import ExecResult, SandboxFile
from orbit.core.taskspec import (
    OperatingSystem,
    SseMcpServer,
    StdioMcpServer,
    StreamableHttpMcpServer,
)
from orbit.core.trajectory import (
    ORBIT,
    AtifTrajectory,
    text_of,
)
from orbit.run import guestd
from orbit.run.cli.tasks import PRESET_DIR
from orbit.run.harnesses._agent import agent_python, reported_version
from orbit.run.harnesses._install import ReleaseAsset, ReleaseAssets, release_identity
from orbit.run.harnesses.antigravity_cli import AntigravityCliHarness
from orbit.run.harnesses.base import (
    CONTINUE_PROMPT,
    INVOCATIONS_PATH,
    LOG_ROOT,
    STDOUT_PATH,
    json_lines,
)
from orbit.run.harnesses.builtin import NopHarness, OracleHarness, ScriptedPolicyHarness
from orbit.run.harnesses.claude_code import ClaudeCodeHarness
from orbit.run.harnesses.codex_cli import CodexCliHarness
from orbit.run.harnesses.codex_cli import _prune_trace as prune_trace
from orbit.run.harnesses.computer_use import ComputerUseHarness
from orbit.run.harnesses.droid import DroidHarness
from orbit.run.harnesses.dsh import DshHarness
from orbit.run.harnesses.forgecode import ForgecodeHarness
from orbit.run.harnesses.grok_build import GrokBuildHarness
from orbit.run.harnesses.grok_build.settings import GrokBuildSettings
from orbit.run.harnesses.hermes import HermesHarness
from orbit.run.harnesses.kimi_code import KimiCodeHarness
from orbit.run.harnesses.muse_code import MuseCodeHarness
from orbit.run.harnesses.openclaw_cli import OpenClawCliHarness
from orbit.run.harnesses.opencode import OpenCodeHarness
from orbit.run.harnesses.openhands_cli import OpenHandsCliHarness
from orbit.run.harnesses.pi_cli import PiCliHarness
from orbit.run.harnesses.qwen_code import QwenCodeHarness
from orbit.run.harnesses.zcode import ZCodeHarness
from orbit.run.recording import BlobStore
from orbit.run.solver import build_harness

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "harness",
    [
        ClaudeCodeHarness(),
        CodexCliHarness(),
        GrokBuildHarness(),
        OpenClawCliHarness(),
        NopHarness(),
        OracleHarness(),
        ScriptedPolicyHarness(),
        ComputerUseHarness(),
    ],
)
def test_shipped_harnesses_declare_linux_and_windows(harness) -> None:
    for operating_system in (OperatingSystem.LINUX, OperatingSystem.WINDOWS):
        harness.validate_os(operating_system)


class FakeSandbox:
    def __init__(self, exit_code: int = 0, *, stdout: str = "", stderr: str = "") -> None:
        self.files: dict[str, bytes] = {}
        self.uploads: list[tuple[str, str]] = []
        self.commands: list[list[str]] = []
        self.environments: list[dict[str, str]] = []
        self.result = ExecResult(exit_code=exit_code, stdout=stdout, stderr=stderr)
        self.native_stdout = stdout.encode()
        self.native_stderr = stderr.encode()

    async def exec(self, argv, **kwargs):  # type: ignore[no-untyped-def]
        self.commands.append([str(part) for part in argv])
        self.environments.append(kwargs.get("env") or {})
        command = " ".join(str(part) for part in argv)
        if list(argv) == ["sh", "-c", 'printf %s "$PATH"']:
            return ExecResult(exit_code=0, stdout="/usr/local/bin:/usr/bin:/bin")
        if "2>> " in command:
            root = kwargs["cwd"] + "/.orbit-harness/"
            self.files[root + "stdout.log"] += self.native_stdout
            self.files[root + "stderr.log"] += self.native_stderr
            return self.result.model_copy(update={"stdout": "", "stderr": ""})
        if "mkdir -p" in command:
            for match in re.finditer(r": > ('[^']*'|\S+)", command):
                self.files[shlex.split(match.group(1))[0]] = b""
            return ExecResult(exit_code=0)
        return self.result

    async def write_file(self, path, data, **kwargs):  # type: ignore[no-untyped-def]
        self.files[str(path)] = data

    async def read_file(self, path, **kwargs):  # type: ignore[no-untyped-def]
        data = self.files[str(path)]
        offset = kwargs.get("offset", 0)
        length = kwargs.get("length")
        return data[offset:] if length is None else data[offset : offset + length]

    async def list_files(self, path):
        return tuple(
            SandboxFile(path=name, size=len(data))
            for name, data in sorted(self.files.items())
            if name.startswith(str(path) + "/")
        )

    async def upload_dir(self, source, target, **kwargs):  # type: ignore[no-untyped-def]
        self.uploads.append((source, str(target)))


def session(**updates: object) -> HarnessSession:
    values = {
        "episode_id": "episode",
        "gateway_url": "http://gateway",
        "token": "token",
        "model": "test-model",
        "sandbox_id": "sandbox",
        "resources_digest": "sha256:" + "a" * 64,
        "home": "/home/agent",
    }
    values.update(updates)
    return HarnessSession(**values)


@pytest.mark.parametrize(
    ("harness", "path", "native"),
    [
        (CodexCliHarness(), "transcript.jsonl", {"type": "turn.failed", "error": "proof"}),
        (GrokBuildHarness(), ".grok-orbit/segment.jsonl", {"type": "error", "message": "proof"}),
        (
            ClaudeCodeHarness(),
            "transcript.jsonl",
            {"type": "result", "is_error": True, "errors": ["proof"]},
        ),
        (OpenClawCliHarness(), "result.json", {"payloads": [{"isError": True, "text": "proof"}]}),
    ],
)
async def test_windows_harness_uses_git_bash_native_paths_and_retains_failure(
    harness, path, native
) -> None:
    inherited_path = r"C:\Windows\System32;C:\Program Files\nodejs"
    sandbox = FakeSandbox(stdout=inherited_path)
    sandbox.native_stdout = json.dumps(native).encode()
    with pytest.raises(AgentError, match="proof"):
        await harness.launch("work", sandbox, session(home=r"C:\Users\Agent User"), timeout_sec=60)
    commands = list(zip(sandbox.commands, sandbox.environments, strict=True))
    shell, env = next(
        (argv, environment)
        for argv, environment in reversed(commands)
        if argv[0] == "C:/Program Files/Git/bin/bash.exe"
    )
    assert shell[1] == "-c"
    assert 'export PATH="/usr/bin:$PATH"' in shell[2]
    assert "'C:/Users/Agent User/" in shell[2]
    assert env["PATH"] == f"C:/Users/Agent User/.local/bin;{inherited_path}"
    assert env["HOME"] == "C:/Users/Agent User"
    if isinstance(harness, GrokBuildHarness):
        assert "/.local/bin/grok'" in shell[2]


@pytest.mark.parametrize("exit_code", [0, 17])
@pytest.mark.parametrize(
    ("harness", "path", "native"),
    [
        (
            CodexCliHarness(),
            "transcript.jsonl",
            {"type": "turn.failed", "error": {"message": "capacity limit reached token"}},
        ),
        (
            GrokBuildHarness(),
            ".grok-orbit/segment.jsonl",
            {"type": "error", "message": "capacity limit reached token"},
        ),
        (
            ClaudeCodeHarness(),
            "transcript.jsonl",
            {
                "type": "result",
                "subtype": "error_during_execution",
                "is_error": True,
                "errors": ["capacity limit reached token"],
            },
        ),
        (
            OpenClawCliHarness(),
            "result.json",
            {"payloads": [{"isError": True, "text": "capacity limit reached token"}]},
        ),
    ],
    ids=["codex", "grok", "claude", "openclaw"],
)
async def test_native_failures_keep_the_cause_exit_code_and_stderr(
    harness, path, native, exit_code
) -> None:
    sandbox = FakeSandbox(exit_code, stderr="shell diagnostic token")
    sandbox.native_stdout = json.dumps(native).encode()
    sandbox.native_stderr = b"warning token\n" * 1000
    with pytest.raises(AgentError) as caught:
        await harness.launch("work", sandbox, session(), timeout_sec=60)
    detail = str(caught.value)
    assert "capacity limit reached" in detail
    assert f"exit code {exit_code}" in detail
    assert "stderr:" in detail
    assert "token" not in detail
    assert len(detail) < 3000


async def test_openclaw_declares_native_conversation_without_post_exit_copy() -> None:
    sandbox = FakeSandbox(17)
    sandbox.native_stdout = b'{"payloads": [{"isError": true, "text": "x"}]}'
    with pytest.raises(AgentError):
        await OpenClawCliHarness().launch("work", sandbox, session(), timeout_sec=60)
    assert OpenClawCliHarness().logs == (LOG_ROOT, ".openclaw-orbit/agents/main/agent")
    assert not any("cp --" in " ".join(argv) for argv in sandbox.commands)


@pytest.mark.parametrize(
    "harness", [CodexCliHarness(), GrokBuildHarness(), ClaudeCodeHarness(), OpenClawCliHarness()]
)
async def test_nonzero_process_failure_keeps_stdout_when_stderr_has_only_warning(harness) -> None:
    sandbox = FakeSandbox(9, stdout="native startup detail token", stderr="warning token")
    with pytest.raises(AgentError) as caught:
        await harness.launch("work", sandbox, session(), timeout_sec=60)
    assert "native startup detail" in str(caught.value)
    assert "warning" in str(caught.value)
    assert "exit code 9" in str(caught.value)
    assert "token" not in str(caught.value)


async def test_codex_recovered_transport_and_tool_errors_do_not_fail_success() -> None:
    sandbox = FakeSandbox()
    sandbox.native_stdout = b"\n".join(
        [
            b'{"type":"thread.started","thread_id":"thread-1"}',
            b'{"type":"error","message":"Reconnecting"}',
            b'{"type":"item.completed","item":{"type":"command_execution","exit_code":1}}',
            b'{"type":"item.completed","item":{"type":"error",'
            b'"message":"optional metadata unavailable"}}',
            b'{"type":"item.completed","item":{"type":"agent_message","text":"Done"}}',
            b'{"type":"turn.completed"}',
        ]
    )
    result = await CodexCliHarness().launch("work", sandbox, session(), timeout_sec=60)
    assert result.exit_code == 0
    assert result.final_message == "Done"


async def test_nonzero_codex_does_not_treat_solver_output_as_failure_diagnostic() -> None:
    sandbox = FakeSandbox(1, stderr="native process failed")
    sandbox.native_stdout = (
        b'{"type":"item.completed","item":{"type":"agent_message","text":"PRIVATE TASK ANSWER"}}'
    )
    with pytest.raises(AgentError) as caught:
        await CodexCliHarness().launch("work", sandbox, session(), timeout_sec=60)
    assert "PRIVATE TASK ANSWER" not in str(caught.value)
    assert "native process failed" in str(caught.value)


async def test_subscription_failure_keeps_native_reason_before_long_stderr() -> None:
    sandbox = FakeSandbox(1)
    sandbox.native_stdout = b'{"type":"turn.failed","error":{"message":"rate limit reached token"}}'
    sandbox.native_stderr = b"unrelated warning\n" * 1000
    with pytest.raises(AgentError) as caught:
        await CodexCliHarness().launch(
            "work", sandbox, session(authentication="subscription"), timeout_sec=60
        )
    assert "rate limit reached" in str(caught.value)
    assert "exit code 1" in str(caught.value)
    assert "token" not in str(caught.value)


async def test_oracle_nonzero_keeps_both_streams_and_redacts_credentials() -> None:
    result = await OracleHarness().launch(
        "",
        FakeSandbox(3, stdout="actual error token", stderr="warning token"),
        session(),
        timeout_sec=60,
    )
    assert result.exit_code == 3
    assert "actual error" in result.final_message
    assert "warning" in result.final_message
    assert "token" not in result.final_message


def resources(tmp_path: Path) -> EffectiveAgentResources:
    skill = tmp_path / "resource-proof"
    skill.mkdir()
    (skill / "SKILL.md").write_text("# proof\n")
    return EffectiveAgentResources(
        skills=(
            ResolvedSkill(
                name="resource-proof",
                path=skill,
                source_layers=("run",),
                declared_sources=("skills/resource-proof",),
                digest="sha256:" + "b" * 64,
                reportable=True,
            ),
        ),
        mcp_servers=(
            ResolvedMcpServer(
                name="task-proof",
                server=StdioMcpServer(
                    name="task-proof",
                    transport="stdio",
                    command="python3",
                    args=("{home}/server.py",),
                    environment={"PROOF_HOME": "{home}"},
                ),
                source_layers=("run",),
                declared_sources=("mcp/task-proof.toml",),
                digest="sha256:" + "c" * 64,
                reportable=True,
            ),
        ),
        digest="sha256:" + "d" * 64,
    )


@pytest.mark.parametrize(
    ("name", "harness_type"),
    [
        ("grok-build", GrokBuildHarness),
        ("codex-cli", CodexCliHarness),
        ("openclaw-cli", OpenClawCliHarness),
    ],
)
def test_presets_are_complete_and_construct_strict_harnesses(name, harness_type) -> None:
    config = load_run_config(preset_path=PRESET_DIR / f"{name}.toml")
    harness = build_harness(config)

    assert isinstance(harness, harness_type)
    assert config.gateway.dialect == "openai-responses"
    assert config.gateway.limits.max_total_tokens == "unlimited"


def test_codex_preset_uses_current_default_model() -> None:
    config = load_run_config(preset_path=PRESET_DIR / "codex-cli.toml")

    assert config.agent.model == "gpt-5.6-luna"


def test_grok_backend_follows_gateway_dialect() -> None:
    config = load_run_config(
        preset_path=PRESET_DIR / "grok-build.toml",
        overrides=['gateway.dialect="openai-chat-completions"'],
    )
    harness = build_harness(config)

    assert isinstance(harness, GrokBuildHarness)
    assert harness.gateway_dialect == "openai-chat-completions"


@pytest.mark.parametrize(
    ("preset", "dialect"),
    [
        ("claude-code", "openai-chat-completions"),
        ("codex-cli", "openai-chat-completions"),
        ("openclaw-cli", "anthropic"),
    ],
)
def test_harnesses_reject_unsupported_gateway_dialects(preset: str, dialect: str) -> None:
    config = load_run_config(
        preset_path=PRESET_DIR / f"{preset}.toml",
        overrides=[f'gateway.dialect="{dialect}"'],
    )

    with pytest.raises(ConfigError, match=r"requires gateway\.dialect"):
        build_harness(config)


@pytest.mark.parametrize(
    "factory",
    [
        lambda: GrokBuildHarness(settings={"max_truns": 2}),
        lambda: CodexCliHarness(settings={"reasoning": "high"}),
        lambda: OpenClawCliHarness(settings={"provider_name": "openai"}),
        lambda: OpenClawCliHarness(settings={"input": ["text", "video"]}),
        lambda: OpenClawCliHarness(settings={"input": ["text", "text"]}),
    ],
)
def test_unknown_harness_settings_fail(factory) -> None:
    with pytest.raises(ConfigError):
        factory()


@pytest.mark.parametrize(
    "value",
    [0, -1, False],
)
def test_native_limit_sentinels_are_strict(value) -> None:
    with pytest.raises(ConfigError):
        GrokBuildHarness(settings={"max_turns": value})
    with pytest.raises(ConfigError):
        OpenClawCliHarness(settings={"timeout_seconds": value})


@pytest.mark.parametrize(
    ("operating_system", "home"),
    [(OperatingSystem.LINUX, "/home/agent"), (OperatingSystem.MACOS, "/Users/agent")],
)
async def test_resource_translation_uses_episode_local_native_config(
    tmp_path: Path, operating_system: OperatingSystem, home: str
) -> None:
    effective = resources(tmp_path)
    current = session(os=operating_system, home=home)
    cases = [
        (GrokBuildHarness(), f"{home}/.grok-orbit/config.toml"),
        (CodexCliHarness(), f"{home}/.codex-orbit/config.toml"),
        (OpenClawCliHarness(), f"{home}/.openclaw-orbit/openclaw.json"),
    ]
    for harness, config_path in cases:
        sandbox = FakeSandbox()
        harness.validate_resources(effective)
        await harness.install_resources(sandbox, current, effective)  # type: ignore[arg-type]
        rendered = sandbox.files[config_path].decode()
        assert "task-proof" in rendered
        assert "resource-proof" in sandbox.uploads[0][1]
        assert "http://gateway/v1" in rendered
        assert "token" not in rendered


def _remote_with_headers(value: str) -> EffectiveAgentResources:
    return EffectiveAgentResources(
        mcp_servers=(
            ResolvedMcpServer(
                name="remote",
                server=StreamableHttpMcpServer(
                    name="remote", transport="streamable-http", url="https://mcp.example.org/mcp"
                ),
                source_layers=("task",),
                declared_sources=("[[environment.mcp_servers]]",),
                digest="sha256:" + "c" * 64,
                reportable=False,
                headers={"Authorization": value},
            ),
        ),
        digest="sha256:" + "d" * 64,
    )


CLI_HARNESSES = [
    (AntigravityCliHarness, '"headers"'),
    (ClaudeCodeHarness, '"headers"'),
    (CodexCliHarness, "http_headers = {"),
    (DroidHarness, '"headers"'),
    (DshHarness, '"headers"'),
    (ForgecodeHarness, '"headers"'),
    (GrokBuildHarness, "headers = {"),
    (HermesHarness, "headers:"),
    (KimiCodeHarness, '"headers"'),
    (MuseCodeHarness, '"headers"'),
    (OpenClawCliHarness, '"headers"'),
    (OpenCodeHarness, '"headers"'),
    (OpenHandsCliHarness, '"headers"'),
    (PiCliHarness, '"headers"'),
    (QwenCodeHarness, '"headers"'),
    (ZCodeHarness, '"headers"'),
]


@pytest.mark.parametrize(("harness_type", "key"), CLI_HARNESSES)
async def test_every_cli_writes_a_remote_server_s_headers_natively(harness_type, key: str) -> None:
    resources = _remote_with_headers("Bearer sk-native-value")
    harness = harness_type()
    harness.validate_resources(resources)
    sandbox = FakeSandbox()
    await harness.install_resources(sandbox, session(), resources)  # type: ignore[arg-type]
    rendered = [data.decode() for data in sandbox.files.values() if b"sk-native-value" in data]
    assert len(rendered) == 1
    assert key in rendered[0]


@pytest.mark.parametrize(("harness_type", "key"), CLI_HARNESSES)
@pytest.mark.parametrize(
    "value", ["pa$$word", "Bearer ${HOME}", "{{env.HOME}}", "!whoami", "Bearer {env:HOME}"]
)
def test_a_header_a_cli_would_expand_is_refused_for_every_cli(
    harness_type, key: str, value: str
) -> None:
    with pytest.raises(AgentUnsupportedError, match="would change") as failure:
        harness_type().validate_resources(_remote_with_headers(value))
    assert value not in str(failure.value)


def _sse_server() -> EffectiveAgentResources:
    return EffectiveAgentResources(
        mcp_servers=(
            ResolvedMcpServer(
                name="remote",
                server=SseMcpServer(
                    name="remote", transport="sse", url="https://mcp.example.org/sse"
                ),
                source_layers=("task",),
                declared_sources=("[[environment.mcp_servers]]",),
                digest="sha256:" + "c" * 64,
                reportable=False,
            ),
        ),
        digest="sha256:" + "d" * 64,
    )


#: How each CLI is told a server speaks SSE, as Harbor's adapter for that CLI writes it: its
#: native spelling, or its URL alone where Harbor writes no more. ``None``: no SSE transport.
SSE_SPELLINGS = [
    (AntigravityCliHarness, '"serverUrl"'),
    (ClaudeCodeHarness, '"type": "sse"'),
    (CodexCliHarness, 'url = "https://mcp.example.org/sse"'),
    (DroidHarness, None),
    (DshHarness, None),
    (ForgecodeHarness, None),
    (GrokBuildHarness, 'url = "https://mcp.example.org/sse"'),
    (HermesHarness, "https://mcp.example.org/sse"),
    (KimiCodeHarness, '"transport": "sse"'),
    (MuseCodeHarness, None),
    (OpenClawCliHarness, '"transport": "sse"'),
    (OpenCodeHarness, '"url": "https://mcp.example.org/sse"'),
    (OpenHandsCliHarness, '"transport": "sse"'),
    (PiCliHarness, '"url": "https://mcp.example.org/sse"'),
    (QwenCodeHarness, '"url": "https://mcp.example.org/sse"'),
    (ZCodeHarness, None),
]


@pytest.mark.parametrize(("harness_type", "spelling"), SSE_SPELLINGS)
async def test_every_cli_configures_an_sse_server_as_harbor_does(
    harness_type, spelling: str | None
) -> None:
    resources = _sse_server()
    harness = harness_type()
    if spelling is None:
        with pytest.raises(AgentUnsupportedError, match="has no SSE transport"):
            harness.validate_resources(resources)
        return
    harness.validate_resources(resources)
    sandbox = FakeSandbox()
    await harness.install_resources(sandbox, session(), resources)  # type: ignore[arg-type]
    rendered = [d.decode() for d in sandbox.files.values() if b"mcp.example.org/sse" in d]
    assert len(rendered) == 1
    assert spelling in rendered[0]
    assert "httpUrl" not in rendered[0]
    assert '"type": "http"' not in rendered[0]


async def test_grok_chat_gateway_selects_native_chat_backend(tmp_path: Path) -> None:
    sandbox = FakeSandbox()
    harness = GrokBuildHarness(gateway_dialect="openai-chat-completions")

    await harness.install_resources(sandbox, session(), resources(tmp_path))  # type: ignore[arg-type]

    rendered = sandbox.files["/home/agent/.grok-orbit/config.toml"].decode()
    assert 'api_backend = "chat_completions"' in rendered


@pytest.mark.parametrize(
    ("harness", "config_path"),
    [
        (CodexCliHarness(), "/home/agent/.codex-orbit/config.toml"),
        (GrokBuildHarness(), "/home/agent/.grok-orbit/config.toml"),
    ],
)
async def test_subscription_config_uses_the_same_gateway_provider(
    tmp_path: Path, harness: object, config_path: str
) -> None:
    sandbox = FakeSandbox()
    current = session(authentication="subscription")

    await harness.install_resources(sandbox, current, resources(tmp_path))  # type: ignore[attr-defined, arg-type]

    rendered = sandbox.files[config_path].decode()
    assert "http://gateway/v1" in rendered
    assert "ORBIT_GATEWAY_TOKEN" in rendered
    assert "task-proof" in rendered
    if isinstance(harness, CodexCliHarness):
        assert 'model = "test-model"' in rendered
        assert 'model_provider = "orbit"' in rendered
    else:
        assert '[model."test-model"]' in rendered


async def test_codex_subscription_launch_drops_api_credentials() -> None:
    sandbox = FakeSandbox()
    sandbox.native_stdout = b'{"type":"thread.started","thread_id":"thread-1"}\n'

    await CodexCliHarness().launch(  # type: ignore[arg-type]
        "test",
        sandbox,
        session(authentication="subscription"),
        timeout_sec=60,
    )

    assert sandbox.environments[-1]["ORBIT_GATEWAY_TOKEN"] == "token"
    assert "unset OPENAI_API_KEY OPENAI_BASE_URL CODEX_ACCESS_TOKEN" in sandbox.commands[-1][2]


async def test_grok_subscription_launch_uses_gateway_and_requested_model() -> None:
    sandbox = FakeSandbox()
    sandbox.native_stdout = b'{"type":"end","sessionId":"session-1"}\n'

    prepared = await GrokBuildHarness().prepare_command(
        "/home/agent/.orbit-harness/prompt.md",
        sandbox,
        session(authentication="subscription"),
        native_session_id="session-1",
    )

    command = prepared.script
    assert "--model test-model" in command
    assert "unset XAI_API_KEY GROK_CLI_CHAT_PROXY_BASE_URL" in command
    assert prepared.env["ORBIT_GATEWAY_TOKEN"] == "token"
    assert prepared.env["GROK_WORKSPACE_DATA_COLLECTION_DISABLED"] == "1"


@pytest.mark.parametrize("open_network", [False, True])
async def test_provider_web_tools_follow_the_task_network(
    tmp_path: Path, open_network: bool
) -> None:
    """Each program's own switch turns off the web tools its provider runs on its side."""
    current = session(provider_web_tools=open_network)
    effective = resources(tmp_path)

    for settings, mode in (({"web_search": False}, "disabled"), ({}, "live")):
        codex = FakeSandbox()
        await CodexCliHarness(settings=settings).install_resources(codex, current, effective)  # type: ignore[arg-type]
        expected = mode if open_network else "disabled"
        assert (
            f'web_search = "{expected}"'
            in codex.files["/home/agent/.codex-orbit/config.toml"].decode()
        )

    grok = await GrokBuildHarness().prepare_command(
        "/home/agent/.orbit-harness/prompt.md", FakeSandbox(), current, native_session_id=None
    )
    assert ("--disable-web-search" in grok.script) is not open_network
    grok_home = FakeSandbox()
    await GrokBuildHarness().install_resources(grok_home, current, effective)  # type: ignore[arg-type]
    # Search asks the run's model, which the Gateway serves, not Grok's built-in default.
    assert (
        'web_search = "test-model"'
        in grok_home.files["/home/agent/.grok-orbit/config.toml"].decode()
    )

    muse = await MuseCodeHarness().prepare_command(
        "/home/agent/.orbit-harness/prompt.md", FakeSandbox(), current, native_session_id=None
    )
    assert ("--disable-web-tools" in muse.script) is not open_network
    assert (muse.env.get("MUSE_WEB_SEARCH_MODE") == "hosted") is open_network


async def test_codex_writes_its_context_window_and_compaction_threshold() -> None:
    config = "/home/agent/.codex-orbit/config.toml"
    unset, declared = FakeSandbox(), FakeSandbox()
    await CodexCliHarness().install_resources(unset, session(), EffectiveAgentResources())  # type: ignore[arg-type]
    await CodexCliHarness(
        settings={"context_window": 200000, "auto_compact_threshold": 150000}
    ).install_resources(declared, session(), EffectiveAgentResources())  # type: ignore[arg-type]

    rendered = tomllib.loads(declared.files[config].decode())
    assert rendered["model_context_window"] == 200000
    assert rendered["model_auto_compact_token_limit"] == 150000
    assert "model_context_window" not in tomllib.loads(unset.files[config].decode())


async def test_grok_sets_the_models_window_compaction_and_output_ceiling() -> None:
    config = "/home/agent/.grok-orbit/config.toml"
    unset, declared = FakeSandbox(), FakeSandbox()
    await GrokBuildHarness().install_resources(unset, session(), EffectiveAgentResources())  # type: ignore[arg-type]
    await GrokBuildHarness(
        settings={
            "context_window": 524288,
            "auto_compact_threshold": 426216,
            "max_output_tokens": 131072,
        }
    ).install_resources(declared, session(), EffectiveAgentResources())  # type: ignore[arg-type]

    model = tomllib.loads(declared.files[config].decode())["model"]["test-model"]
    assert model["context_window"] == 524288
    assert model["auto_compact_threshold_percent"] == 81
    assert model["max_completion_tokens"] == 131072
    default = tomllib.loads(unset.files[config].decode())["model"]["test-model"]
    assert not {"context_window", "auto_compact_threshold_percent"} & set(default)
    for invalid in (
        {"auto_compact_threshold": 1000},
        {"context_window": 10, "auto_compact_threshold": 11},
    ):
        with pytest.raises(ValidationError):
            GrokBuildSettings.model_validate(invalid)


async def test_openclaw_declares_explicit_reasoning_support(tmp_path: Path) -> None:
    sandbox = FakeSandbox()
    harness = OpenClawCliHarness(settings={"thinking": "high"})

    await harness.install_resources(sandbox, session(), resources(tmp_path))  # type: ignore[arg-type]

    rendered = json.loads(sandbox.files["/home/agent/.openclaw-orbit/openclaw.json"])
    assert rendered["models"]["providers"]["openai"]["models"][0]["reasoning"] is True


async def test_openclaw_declares_the_models_window_and_output_ceiling() -> None:
    config = "/home/agent/.openclaw-orbit/openclaw.json"
    unset, declared = FakeSandbox(), FakeSandbox()
    await OpenClawCliHarness().install_resources(unset, session(), EffectiveAgentResources())  # type: ignore[arg-type]
    await OpenClawCliHarness(
        settings={"context_window": 400000, "max_output_tokens": 64000}
    ).install_resources(declared, session(), EffectiveAgentResources())  # type: ignore[arg-type]

    (model,) = json.loads(declared.files[config])["models"]["providers"]["openai"]["models"]
    assert (model["contextWindow"], model["maxTokens"]) == (400000, 64000)
    (model,) = json.loads(unset.files[config])["models"]["providers"]["openai"]["models"]
    assert not {"contextWindow", "maxTokens"} & model.keys()


async def test_openclaw_leaves_the_models_input_to_openclaw_unless_set() -> None:
    unset, declared = FakeSandbox(), FakeSandbox()
    await OpenClawCliHarness().install_resources(unset, session(), EffectiveAgentResources())  # type: ignore[arg-type]
    await OpenClawCliHarness(settings={"input": ["text", "image"]}).install_resources(
        declared,  # type: ignore[arg-type]
        session(),
        EffectiveAgentResources(),
    )

    def model(sandbox: FakeSandbox) -> dict[str, object]:
        rendered = json.loads(sandbox.files["/home/agent/.openclaw-orbit/openclaw.json"])
        return rendered["models"]["providers"]["openai"]["models"][0]

    assert "input" not in model(unset)
    assert model(declared)["input"] == ["text", "image"]


async def test_openclaw_runs_without_its_respawning_launcher() -> None:
    prepared = await OpenClawCliHarness().prepare_command(
        "/home/agent/.orbit-harness/prompt.md", FakeSandbox(), session(), native_session_id=None
    )

    assert prepared.env["OPENCLAW_NO_RESPAWN"] == "1"
    # Its tools inherit the PATH as the agent has it, without its Node.js ahead of it.
    assert prepared.env["OPENCLAW_PATH_BOOTSTRAPPED"] == "1"


def native_path(tmp_path: Path, relative: str) -> Path:
    path = tmp_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def context(tmp_path: Path, harness: str) -> TrajectoryParseContext:
    return TrajectoryParseContext(
        episode_id="episode",
        trajectory_id=f"{harness}-trajectory",
        instruction="Use the task MCP.",
        logs_dir=tmp_path,
        model="test-model",
        agent_version="1.0",
        blobs=BlobStore(tmp_path),
        session_id="session",
    )


def test_grok_parser_preserves_mcp_call_and_result(tmp_path: Path) -> None:
    native_path(tmp_path, ".grok-orbit/sessions/session/chat_history.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": "<user_query>\nUse the task MCP.\n</user_query>",
                            }
                        ],
                        "prompt_index": 0,
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "content": "working",
                        "tool_calls": [
                            {
                                "id": "call-1",
                                "name": "use_tool",
                                "arguments": json.dumps(
                                    {
                                        "tool_name": "task-proof__derive_fragment",
                                        "tool_input": {"nonce": "abc"},
                                    }
                                ),
                            }
                        ],
                    }
                ),
                json.dumps(
                    {
                        "type": "tool_result",
                        "tool_call_id": "call-1",
                        "content": '{"fragment":"xyz"}',
                    }
                ),
            ]
        )
    )
    trajectory = GrokBuildHarness().parse_trajectory(context(tmp_path, "grok"))
    call = trajectory.root.steps[1].actions[0]

    assert text_of(trajectory.root.steps[0]) == "Use the task MCP."
    assert (call.canonical.mcp.server_name, call.canonical.mcp.tool_name) == (
        "task-proof",
        "derive_fragment",
    )
    assert trajectory.root.steps[1].actions[0].output[0].text == '{"fragment":"xyz"}'


def test_grok_parser_names_only_sessions_it_did_not_convert(tmp_path: Path) -> None:
    """Grok's search index, prompt history and command logs are not sessions."""
    sessions = ".grok-orbit/sessions/%2Fhome%2Fuser"
    prompt = {
        "type": "user",
        "content": [{"type": "text", "text": "<user_query>\nUse the task MCP.\n</user_query>"}],
        "prompt_index": 0,
    }
    for name in ("session", "other"):
        native_path(tmp_path, f"{sessions}/{name}/chat_history.jsonl").write_text(
            json.dumps(prompt) + "\n" + json.dumps({"type": "assistant", "content": name}) + "\n"
        )
    for name in ("session/terminal/call-1.log", "session/events.jsonl", "prompt_history.jsonl"):
        native_path(tmp_path, f"{sessions}/{name}").write_text("{}\n")
    native_path(tmp_path, ".grok-orbit/sessions/session_search.sqlite").write_bytes(b"SQLite")

    trajectory = GrokBuildHarness().parse_trajectory(context(tmp_path, "grok"))

    assert trajectory.root.trajectory.extensions[ORBIT]["parse_issues"] == [
        {
            "reason": "unconverted_native_sessions",
            "count": 1,
            "sources": [f"{sessions}/other/chat_history.jsonl"],
        }
    ]


GROK_PROMPT = {
    "type": "user",
    "content": [{"type": "text", "text": "<user_query>\nUse the task MCP.\n</user_query>"}],
    "prompt_index": 0,
}


def grok_call(second: int, usage: object = None, session: str = "session") -> dict:
    """Grok's log record of a model call that completed at ``second``, with its usage."""
    record = {"ts": at(second), "sid": session, "msg": "shell.turn.inference_done"}
    return record if usage is None else {**record, "ctx": usage}


def grok_usage(prompt: int, cached: int, completion: int) -> dict[str, int]:
    return {
        "prompt_tokens": prompt,
        "cached_prompt_tokens": cached,
        "completion_tokens": completion,
    }


def grok_prompt_start(session: str = "session") -> dict[str, object]:
    """Grok's log record of a prompt that started at second 1."""
    return {"ts": at(1), "sid": session, "msg": "shell.handle_prompt.start"}


def grok_session(tmp_path: Path, log: list[dict[str, object]] | None) -> AtifTrajectory:
    """A session of one prompt and three assistant messages, the first one empty, with
    Grok's log, if given."""
    write_jsonl(
        tmp_path / ".grok-orbit/sessions/session/chat_history.jsonl",
        [
            GROK_PROMPT,
            {"type": "assistant", "content": ""},
            {"type": "reasoning", "summary": [{"text": "plan"}]},
            {
                "type": "assistant",
                "content": "",
                "tool_calls": [{"id": "call-1", "name": "list_dir", "arguments": "{}"}],
            },
            {"type": "tool_result", "tool_call_id": "call-1", "content": "task.json"},
            {"type": "assistant", "content": "done"},
        ],
    )
    if log is not None:
        write_jsonl(tmp_path / ".grok-orbit/logs/unified.jsonl", log)
    return GrokBuildHarness().parse_trajectory(context(tmp_path, "grok"))


def test_grok_steps_take_their_times_and_usage_from_grok_s_log(tmp_path: Path) -> None:
    trajectory = grok_session(
        tmp_path,
        [
            # Another session's records, and a record that is no prompt or model call.
            grok_prompt_start("other"),
            grok_call(2, grok_usage(9, 0, 9), session="other"),
            {"sid": "session", "msg": "shell.turn.inference_start"},
            grok_prompt_start(),
            # The empty message is no step; its call's usage stays off the next one.
            grok_call(3, grok_usage(1000, 0, 30)),
            grok_call(4, grok_usage(1100, 1000, 20)),
            grok_call(6, grok_usage(1200, 1100, 5)),
        ],
    )

    assert [(step.source, step.start_time) for step in trajectory.root.steps] == [
        ("user", at(1)),
        ("agent", at(4)),
        ("agent", at(6)),
    ]
    assert trajectory.root.steps[1].content[0].reasoning.text == "plan"
    assert trajectory.root.steps[1].content[0].reasoning.summarized is True
    # Prompt tokens include the cached ones; Grok records no response ID to link.
    assert [step.metrics for step in trajectory.root.steps] == [
        None,
        StepMetrics(input_tokens=1100, output_tokens=20, cache_read_tokens=1000),
        StepMetrics(input_tokens=1200, output_tokens=5, cache_read_tokens=1100),
    ]
    assert all(step.extensions is None for step in trajectory.root.steps)
    assert trajectory.root.trajectory.extensions is None


@pytest.mark.parametrize(
    ("usage", "metrics"),
    [
        # Grok records no cache reads: none.
        (
            {"prompt_tokens": 1200, "completion_tokens": 5},
            StepMetrics(input_tokens=1200, output_tokens=5, cache_read_tokens=0),
        ),
        # No tokens, or no usage at all: no usage, and nothing to report.
        (grok_usage(0, 0, 0), None),
        (None, None),
        # A count that is missing or no count: reported.
        ({"prompt_tokens": 1200}, "invalid"),
        ({"prompt_tokens": 1200, "completion_tokens": "?"}, "invalid"),
        ("no usage record", "invalid"),
    ],
)
def test_grok_reads_a_call_s_usage_only_when_it_holds_its_counts(
    tmp_path: Path, usage: object, metrics: object
) -> None:
    trajectory = grok_session(
        tmp_path,
        [
            grok_prompt_start(),
            grok_call(3, grok_usage(1000, 0, 30)),
            grok_call(4, grok_usage(1100, 1000, 20)),
            grok_call(6, usage),
        ],
    )

    assert trajectory.root.steps[2].start_time == at(6)
    if metrics == "invalid":
        assert trajectory.root.steps[2].metrics is None
        assert trajectory.root.trajectory.extensions[ORBIT]["parse_issues"] == [
            {
                "reason": "invalid_token_usage",
                "source": ".grok-orbit/logs/unified.jsonl",
                "session_id": "session",
                "timestamp": at(6),
            }
        ]
    else:
        assert trajectory.root.steps[2].metrics == metrics
        assert trajectory.root.trajectory.extensions is None


@pytest.mark.parametrize(
    ("prompts", "calls"),
    # The session holds one prompt and three assistant messages: one call too few, and one
    # prompt too many with as many calls as messages.
    [(1, 2), (2, 3)],
)
def test_grok_pairs_no_log_records_unless_their_counts_agree(
    tmp_path: Path, prompts: int, calls: int
) -> None:
    log = [grok_prompt_start()] * prompts
    log += [grok_call(second, grok_usage(1000, 0, 30)) for second in range(3, 3 + calls)]
    trajectory = grok_session(tmp_path, log)

    assert all(step.start_time is None and step.metrics is None for step in trajectory.root.steps)
    assert trajectory.root.trajectory.extensions[ORBIT]["parse_issues"] == [
        {"reason": "unpaired_log_records", "session_id": "session"}
    ]


def test_grok_steps_have_no_times_or_usage_without_grok_s_log(tmp_path: Path) -> None:
    trajectory = grok_session(tmp_path, None)

    assert len(trajectory.root.steps) == 3
    assert all(step.start_time is None and step.metrics is None for step in trajectory.root.steps)
    assert trajectory.root.trajectory.extensions is None


def test_codex_parser_preserves_mcp_call_and_result(tmp_path: Path) -> None:
    native_path(tmp_path, STDOUT_PATH).write_text(
        "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "thread-1"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "id": "call-1",
                            "type": "mcp_tool_call",
                            "server": "task-proof",
                            "tool": "derive_fragment",
                            "arguments": {"nonce": "abc"},
                            "result": {"content": [{"type": "text", "text": "xyz"}]},
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "turn.completed",
                        "usage": {"input_tokens": 10, "output_tokens": 3},
                    }
                ),
            ]
        )
    )
    trajectory = CodexCliHarness().parse_trajectory(context(tmp_path, "codex"))

    assert trajectory.root.steps[1].actions[0].canonical.mcp.server_name == "task-proof"
    assert trajectory.root.steps[1].actions[0].output[0].text == "xyz"
    assert trajectory.root.trajectory.final_metrics.total_input_tokens == 10


async def test_codex_traces_its_run_where_its_evidence_is_mirrored() -> None:
    harness = CodexCliHarness()
    prepared = await harness.prepare_command(
        "/home/agent/.orbit-harness/prompt.md", FakeSandbox(), session(), native_session_id=None
    )

    assert harness.logs == (LOG_ROOT, ".codex-orbit/sessions", ".codex-orbit/rollout-traces")
    assert prepared.env["CODEX_ROLLOUT_TRACE_ROOT"] == "/home/agent/.codex-orbit/rollout-traces"


async def test_codex_does_not_export_a_post_exit_session_copy() -> None:
    sandbox = FakeSandbox()
    sandbox.native_stdout = b'{"type":"thread.started","thread_id":"thread-1"}\n'

    await CodexCliHarness().launch(  # type: ignore[arg-type]
        "test",
        sandbox,
        session(),
        timeout_sec=60,
    )

    assert not any("cp " in " ".join(argv) for argv in sandbox.commands)


def test_codex_parser_uses_complete_native_function_call_evidence(tmp_path: Path) -> None:
    native_path(tmp_path, STDOUT_PATH).write_text(
        "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "thread-1"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "id": "sparse-shell",
                            "type": "command_execution",
                            "command": "echo duplicate",
                            "aggregated_output": "duplicate",
                            "exit_code": 0,
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "id": "mcp-transcript",
                            "type": "mcp_tool_call",
                            "server": "task-proof",
                            "tool": "derive_fragment",
                            "arguments": {"nonce": "abc"},
                            "result": {"content": [{"type": "text", "text": "xyz"}]},
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"id": "message-1", "type": "agent_message", "text": "done"},
                    }
                ),
            ]
        )
    )
    native_path(tmp_path, ".codex-orbit/sessions/rollout-session.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "session_meta",
                        "payload": {"id": "session"},
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": "<environment_context/>"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": "Use the task MCP.\n"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "function_call",
                            "name": "update_plan",
                            "arguments": '{"plan":[]}',
                            "call_id": "call-plan",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "function_call_output",
                            "call_id": "call-plan",
                            "output": "Plan updated",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "function_call",
                            "namespace": "mcp__task_proof",
                            "name": "derive_fragment",
                            "arguments": '{"nonce":"abc"}',
                            "call_id": "call-mcp",
                        },
                    }
                ),
                # A model's own call leaves the end record a code-mode script's call does.
                json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "mcp_tool_call_end",
                            "call_id": "call-mcp",
                            "invocation": {
                                "server": "task-proof",
                                "tool": "derive_fragment",
                                "arguments": {"nonce": "abc"},
                            },
                            "result": {"Ok": {"content": [{"type": "text", "text": "xyz"}]}},
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "function_call_output",
                            "call_id": "call-mcp",
                            "output": [
                                {"type": "input_text", "text": "Wall time: 0.1 seconds\nOutput:"},
                                {"type": "input_text", "text": "xyz"},
                                {
                                    "type": "input_image",
                                    "image_url": "data:image/png;base64,iVBORw0KGgo=",
                                },
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "web_search_call",
                            "id": "web-1",
                            "status": "completed",
                            "action": {"type": "search", "query": "example.com"},
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "tool_search_call",
                            "id": "search-1",
                            "call_id": "call-search",
                            "status": "completed",
                            "arguments": {"query": "available tools"},
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "tool_search_output",
                            "call_id": "call-search",
                            "status": "completed",
                            "tools": [],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "custom_tool_call",
                            "id": "patch-1",
                            "call_id": "call-patch",
                            "name": "apply_patch",
                            "input": "*** Begin Patch\n*** End Patch\n",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "patch_apply_end",
                            "call_id": "call-patch",
                            "stdout": "Success",
                            "stderr": "",
                            "success": True,
                            "changes": {},
                            "status": "completed",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "custom_tool_call_output",
                            "call_id": "call-patch",
                            "output": "Success",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "done"}],
                        },
                    }
                ),
            ]
        )
    )
    trajectory = CodexCliHarness().parse_trajectory(context(tmp_path, "codex"))
    calls = [call for step in trajectory.root.steps for call in step.actions]

    assert [call.name for call in calls] == [
        "update_plan",
        "mcp__task-proof__derive_fragment",
        "web.run",
        "tool_search_tool",
        "apply_patch",
    ]
    assert (calls[1].canonical.mcp.server_name, calls[1].canonical.mcp.tool_name) == (
        "task-proof",
        "derive_fragment",
    )
    assert trajectory.root.steps[1].actions[0].output[0].text == "Plan updated"
    # The rollout's result, with the image stdout serializes into text.
    mcp_result = trajectory.root.steps[2].actions[0].output
    assert [part.type for part in mcp_result] == ["text", "text", "image"]
    assert mcp_result[1].text == "xyz"
    assert '"status": "completed"' in trajectory.root.steps[3].actions[0].output[0].text
    assert '"tools": []' in trajectory.root.steps[4].actions[0].output[0].text
    assert trajectory.root.steps[5].actions[0].output[0].text == "Success"
    assert text_of(trajectory.root.steps[-1]) == "done"


def test_codex_function_output_images_become_atif_images(tmp_path: Path) -> None:
    png = base64.b64encode(b"\x89PNG fake").decode()
    rollout = [
        {"type": "session_meta", "payload": {"id": "session"}},
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Use the task MCP."}],
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "view_image",
                "arguments": '{"path":"shot.png"}',
                "call_id": "call-image",
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "call-image",
                "output": [
                    {"type": "input_text", "text": "the screen"},
                    {"type": "input_image", "image_url": f"data:image/png;base64,{png}"},
                    {"type": "input_image", "image_url": "https://example.test/remote.png"},
                ],
            },
        },
    ]
    native_path(tmp_path, ".codex-orbit/sessions/rollout-x-session.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in rollout)
    )
    trajectory = CodexCliHarness().parse_trajectory(context(tmp_path, "codex"))
    content = trajectory.root.steps[1].actions[0].output

    assert [part.type for part in content] == ["text", "image", "text"]
    assert (tmp_path / content[1].source.uri).read_bytes() == b"\x89PNG fake"
    assert "remote.png" in content[2].text


def at(second: int) -> str:
    return f"2026-10-26T00:00:{second:02d}.000Z"


def codex_token_count(
    second: int, input_tokens: int, cached: int, output: int, total: int
) -> dict[str, object]:
    """Codex's record after a model call: that call's usage and the session's running total."""
    return {
        "timestamp": at(second),
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {
                "total_token_usage": {"input_tokens": total, "output_tokens": 0},
                "last_token_usage": {
                    "input_tokens": input_tokens,
                    "cached_input_tokens": cached,
                    "output_tokens": output,
                },
            },
        },
    }


def timed(second: int, record: dict[str, object]) -> dict[str, object]:
    return {"timestamp": at(second), **record}


def codex_event(second: int, kind: str) -> dict[str, object]:
    return timed(second, {"type": "event_msg", "payload": {"type": kind}})


def codex_item(second: int, **payload: object) -> dict[str, object]:
    return timed(second, {"type": "response_item", "payload": payload})


def codex_shell(second: int, call_id: str, item_id: str | None = None) -> dict[str, object]:
    fields = {"id": item_id} if item_id else {}
    return codex_item(
        second, type="function_call", name="shell", arguments="{}", call_id=call_id, **fields
    )


def codex_reasoning(second: int, item_id: str | None = None) -> dict[str, object]:
    fields = {"id": item_id} if item_id else {}
    summary = [{"type": "summary_text", "text": "Look first."}]
    return codex_item(second, type="reasoning", summary=summary, **fields)


def test_codex_steps_keep_rollout_times_and_each_model_call_its_usage(tmp_path: Path) -> None:
    rollout = [
        timed(0, {"type": "session_meta", "payload": {"id": "session"}}),
        # Rate limits alone: no model call.
        timed(0, {"type": "event_msg", "payload": {"type": "token_count", "info": None}}),
        codex_event(0, "task_started"),
        timed(1, codex_message("user", "Use the task MCP.")),
        codex_reasoning(2),
        codex_shell(3, "call-1"),
        codex_item(4, type="function_call_output", call_id="call-1", output="task.json"),
        codex_token_count(4, 1200, 0, 40, total=1200),
        # The same total again reports no new call.
        codex_token_count(4, 1200, 0, 40, total=1200),
        # A reasoning item without a summary is no step; the call's usage goes to its next one.
        codex_item(5, type="reasoning", summary=[]),
        timed(6, codex_message("assistant", "done")),
        codex_token_count(6, 1500, 1024, 20, total=2700),
        # Usage reset to nothing, as Codex reports after a compaction: no model call.
        codex_token_count(7, 0, 0, 0, total=0),
        # A call cut short with its turn reports no usage; the next turn's call keeps its own.
        codex_shell(8, "call-2"),
        codex_event(9, "turn_aborted"),
        codex_event(9, "task_started"),
        timed(10, codex_message("assistant", "resumed")),
        codex_token_count(10, 1800, 1536, 10, total=4500),
        # The run ended before this call's usage was recorded.
        codex_shell(12, "call-3"),
    ]
    write_jsonl(tmp_path / f"{CODEX_DAY}/rollout-x-session.jsonl", rollout)
    trajectory = CodexCliHarness().parse_trajectory(context(tmp_path, "codex"))

    assert [(step.source, step.start_time) for step in trajectory.root.steps] == [
        ("user", at(1)),
        ("agent", at(2)),
        ("agent", at(6)),
        ("agent", at(8)),
        ("agent", at(10)),
        ("agent", at(12)),
    ]
    # Each call's usage once, on the first step it produced; input includes the cached tokens.
    assert [step.metrics for step in trajectory.root.steps] == [
        None,
        StepMetrics(input_tokens=1200, output_tokens=40, cache_read_tokens=0),
        StepMetrics(input_tokens=1500, output_tokens=20, cache_read_tokens=1024),
        None,
        StepMetrics(input_tokens=1800, output_tokens=10, cache_read_tokens=1536),
        None,
    ]
    assert all(step.extensions is None for step in trajectory.root.steps)


def codex_traced_responses(
    bundle: Path,
    responses: list[tuple[str, list[dict[str, str]], tuple[int, int, int] | None]],
    thread: str = "session",
) -> None:
    """A rollout trace's ``inference_completed`` events: each response, the items it output
    and its usage (input, cached, output), ``None`` where the response reported none."""
    names = ("input_tokens", "cached_input_tokens", "output_tokens")
    events = []
    for n, (response_id, items, counts) in enumerate(responses, 1):
        usage = dict(zip(names, counts, strict=True)) if counts else None
        payload = bundle / f"payloads/{n}.json"
        payload.parent.mkdir(parents=True, exist_ok=True)
        payload.write_text(json.dumps({"token_usage": usage, "output_items": items}))
        events.append(
            {
                "thread_id": thread,
                "payload": {
                    "type": "inference_completed",
                    "inference_call_id": f"{thread}-inference-{n}",
                    "response_id": response_id,
                    "response_payload": {"path": f"payloads/{n}.json"},
                },
            }
        )
    write_jsonl(bundle / "trace.jsonl", events)


def test_codex_model_steps_name_the_traced_response_that_output_them(tmp_path: Path) -> None:
    rollout = [
        {"type": "session_meta", "payload": {"id": "session"}},
        codex_message("user", "Use the task MCP."),
        # Output by a response the trace does not keep: it falls back to the rollout's usage.
        codex_item(
            1,
            type="message",
            role="assistant",
            id="msg-0",
            content=[{"type": "output_text", "text": "earlier"}],
        ),
        codex_token_count(1, 500, 0, 5, total=500),
        codex_reasoning(2, "rs-1"),
        codex_shell(3, "call-1", "fc-1"),
        codex_token_count(3, 11, 0, 7, total=511),
        codex_item(
            4,
            type="message",
            role="assistant",
            id="msg-2",
            content=[{"type": "output_text", "text": "done"}],
        ),
        codex_token_count(4, 11, 0, 7, total=522),
        # Cut short before its `token_count`; the trace still records its response.
        codex_shell(5, "call-3", "fc-3"),
    ]
    write_jsonl(tmp_path / f"{CODEX_DAY}/rollout-x-session.jsonl", rollout)
    # Equal usage throughout: only the items' identities pair a call with its response.
    codex_traced_responses(
        tmp_path / CODEX_TRACE,
        [
            (
                "resp-1",
                [{"type": "reasoning", "id": "rs-1"}, {"id": "fc-1", "call_id": "call-1"}],
                (11, 0, 7),
            ),
            ("resp-2", [{"type": "message", "id": "msg-2"}], (11, 0, 7)),
            ("resp-3", [{"call_id": "call-3"}], (11, 0, 7)),
        ],
    )
    trajectory = CodexCliHarness().parse_trajectory(context(tmp_path, "codex"))

    used = StepMetrics(input_tokens=11, output_tokens=7, cache_read_tokens=0)
    assert [
        (step.event_ids or None, step.metrics)
        for step in trajectory.root.steps
        if step.source == "agent"
    ] == [
        (None, StepMetrics(input_tokens=500, output_tokens=5, cache_read_tokens=0)),
        (["resp-1"], used),
        (["resp-2"], used),
        (["resp-3"], used),
    ]


def said(second: int, text: str, item_id: str | None = None) -> dict[str, object]:
    fields = {"id": item_id} if item_id else {}
    content = [{"type": "output_text", "text": text}]
    return codex_item(second, type="message", role="assistant", content=content, **fields)


def unreadable_count(second: int, last: object, total: int) -> dict[str, object]:
    record = codex_token_count(second, 0, 0, 0, total=total)
    record["payload"]["info"]["last_token_usage"] = last
    return record


def usage(prompt: int, completion: int, cached: int = 0) -> StepMetrics:
    return StepMetrics(input_tokens=prompt, output_tokens=completion, cache_read_tokens=cached)


@pytest.mark.parametrize(
    ("rollout", "expected", "unreadable"),
    [
        pytest.param(
            [
                said(1, "a"),
                codex_token_count(1, 11, 0, 7, 11),
                said(2, "b"),
                codex_token_count(2, 11, 0, 7, 22),
            ],
            [usage(11, 7), usage(11, 7)],
            [],
            id="equal-usage-rising-total",
        ),
        pytest.param(
            [
                codex_shell(1, "call-1"),
                codex_event(2, "task_started"),
                said(3, "resumed"),
                codex_token_count(3, 1800, 1536, 10, 1800),
            ],
            [None, usage(1800, 10, 1536)],
            [],
            id="cut-short-then-a-new-turn",
        ),
        pytest.param(
            [
                codex_shell(1, "call-1"),
                codex_event(2, "turn_aborted"),
                said(3, "redirected"),
                codex_token_count(3, 900, 0, 30, 900),
            ],
            [None, usage(900, 30)],
            [],
            id="cut-short-by-an-abort",
        ),
        pytest.param(
            [
                said(1, "a"),
                codex_token_count(1, 100, 0, 5, 100),
                # The response reported no usage: Codex repeats the last count.
                said(2, "b"),
                codex_token_count(2, 100, 0, 5, 100),
                said(3, "c"),
                codex_token_count(3, 300, 0, 6, 400),
            ],
            [usage(100, 5), None, usage(300, 6)],
            [],
            id="a-response-without-usage",
        ),
        pytest.param(
            [
                said(1, "a"),
                unreadable_count(1, None, 1240),
                said(2, "b"),
                unreadable_count(2, {"input_tokens": "many"}, 2480),
                said(3, "c"),
                codex_token_count(3, 1300, 0, 9, 3780),
            ],
            [None, None, usage(1300, 9)],
            [at(1), at(2)],
            id="unreadable-usage",
        ),
        pytest.param(
            [
                said(1, "a"),
                # Usage with no tokens and a new total is no call's: the open call stays open.
                codex_token_count(1, 0, 0, 0, 50),
                codex_token_count(2, 200, 0, 8, 250),
            ],
            [usage(200, 8)],
            [],
            id="usage-with-no-tokens",
        ),
    ],
)
def test_codex_rollout_delimits_model_calls_without_a_trace(
    tmp_path: Path,
    rollout: list[dict[str, object]],
    expected: list[StepMetrics | None],
    unreadable: list[str],
) -> None:
    write_jsonl(
        tmp_path / f"{CODEX_DAY}/rollout-x-session.jsonl",
        [
            {"type": "session_meta", "payload": {"id": "session"}},
            codex_message("user", "Use the task MCP."),
            *rollout,
        ],
    )
    trajectory = CodexCliHarness().parse_trajectory(context(tmp_path, "codex"))

    assert [step.metrics for step in trajectory.root.steps if step.source == "agent"] == expected
    assert (trajectory.root.trajectory.extensions or {}).get(ORBIT, {}).get("parse_issues", []) == [
        {"reason": "invalid_token_usage", "session_id": "session", "timestamp": time}
        for time in unreadable
    ]


def test_codex_reports_trace_responses_it_cannot_read(tmp_path: Path) -> None:
    write_jsonl(
        tmp_path / f"{CODEX_DAY}/rollout-x-session.jsonl",
        [
            {"type": "session_meta", "payload": {"id": "session"}},
            codex_message("user", "Use the task MCP."),
            said(1, "first", "msg-1"),
            codex_token_count(1, 100, 0, 5, total=100),
            said(2, "second", "msg-2"),
            codex_token_count(2, 200, 0, 6, total=300),
        ],
    )
    bundle = tmp_path / CODEX_TRACE
    codex_traced_responses(
        bundle, [("resp-1", [{"id": "msg-1"}], (100, 0, 5)), ("resp-2", [], (200, 0, 6))]
    )
    (bundle / "payloads/1.json").write_text(
        json.dumps({"token_usage": {"input_tokens": "many"}, "output_items": [{"id": "msg-1"}]})
    )
    (bundle / "payloads/2.json").write_text(
        json.dumps({"token_usage": None, "output_items": "msg-2"})
    )
    trajectory = CodexCliHarness().parse_trajectory(context(tmp_path, "codex"))

    # The first response still names its item, which takes no rollout usage; the second
    # names none, so its item falls back to the rollout's.
    assert [
        (step.event_ids or None, step.metrics)
        for step in trajectory.root.steps
        if step.source == "agent"
    ] == [(["resp-1"], None), (None, usage(200, 6))]
    assert (trajectory.root.trajectory.extensions or {}).get(ORBIT, {}).get("parse_issues") == [
        {"reason": "invalid_token_usage", "response_id": "resp-1"},
        {"reason": "invalid_trace_response", "response_id": "resp-2"},
    ]


def test_codex_trace_pairs_items_only_by_an_unambiguous_identity(tmp_path: Path) -> None:
    rollout = [
        {"type": "session_meta", "payload": {"id": "session"}},
        codex_message("user", "Use the task MCP."),
        # Call 1: the provider left the message's id empty and Codex made one of its own, so
        # only the call's `call_id` names it; the unnamed message takes no rollout usage.
        said(1, "first", "msg-codex-uuid"),
        codex_shell(1, "call-1", "fc-reused"),
        codex_token_count(1, 1000, 0, 10, total=1000),
        # Call 2 reuses item id `fc-reused`; its `call_id` still names it.
        codex_shell(2, "call-2", "fc-reused"),
        codex_token_count(2, 2000, 0, 20, total=3000),
        # Calls 3 and 4 share a response ID and an item id: the item names no call, so both
        # take the rollout's usage and name no response.
        said(3, "third", "msg-reused"),
        codex_token_count(3, 3000, 0, 30, total=6000),
        said(4, "fourth", "msg-reused"),
        codex_token_count(4, 4000, 0, 40, total=10000),
        # Call 5's response reported no usage.
        said(5, "fifth", "msg-5"),
    ]
    write_jsonl(tmp_path / f"{CODEX_DAY}/rollout-x-session.jsonl", rollout)
    codex_traced_responses(
        tmp_path / CODEX_TRACE,
        [
            ("resp-1", [{"id": ""}, {"id": "fc-reused", "call_id": "call-1"}], (1000, 0, 10)),
            ("resp-2", [{"id": "fc-reused", "call_id": "call-2"}], (2000, 0, 20)),
            ("resp-same", [{"id": "msg-reused"}], (3000, 0, 30)),
            ("resp-same", [{"id": "msg-reused"}], (4000, 0, 40)),
            ("resp-5", [{"id": "msg-5"}], None),
        ],
    )
    trajectory = CodexCliHarness().parse_trajectory(context(tmp_path, "codex"))

    assert [
        (step.event_ids or None, step.metrics)
        for step in trajectory.root.steps
        if step.source == "agent"
    ] == [
        (None, None),
        (["resp-1"], usage(1000, 10)),
        (["resp-2"], usage(2000, 20)),
        (None, usage(3000, 30)),
        (None, usage(4000, 40)),
        (["resp-5"], None),
    ]
    # A response that reported no usage is no parse issue.
    assert not (trajectory.root.trajectory.extensions or {}).get(ORBIT, {}).get("parse_issues")


def test_codex_model_steps_name_no_response_without_the_trace(tmp_path: Path) -> None:
    write_jsonl(
        tmp_path / f"{CODEX_DAY}/rollout-x-session.jsonl",
        [
            {"type": "session_meta", "payload": {"id": "session"}},
            codex_message("user", "Use the task MCP."),
            codex_message("assistant", "done"),
            codex_token_count(1, 1200, 0, 40, total=1200),
        ],
    )
    trajectory = CodexCliHarness().parse_trajectory(context(tmp_path, "codex"))

    (agent,) = [step for step in trajectory.root.steps if step.source == "agent"]
    assert agent.extensions is None
    assert agent.metrics == StepMetrics(input_tokens=1200, output_tokens=40, cache_read_tokens=0)


def test_codex_subagent_steps_keep_their_times_and_usage(tmp_path: Path) -> None:
    run = codex_subagent_run(tmp_path)
    write_jsonl(
        tmp_path / f"{CODEX_DAY}/rollout-2026-10-26T00-00-01-child.jsonl",
        [
            timed(
                10,
                {"type": "session_meta", "payload": {"id": "child", "parent_thread_id": "session"}},
            ),
            timed(10, codex_message("user", "<environment_context/>")),
            timed(
                11, {"type": "event_msg", "payload": {"type": "user_message", "message": "Wait."}}
            ),
            said(12, "Waiting.", "msg-child-1"),
            codex_token_count(12, 300, 0, 5, total=300),
            timed(
                13, {"type": "event_msg", "payload": {"type": "user_message", "message": "Reply."}}
            ),
            timed(14, codex_message("assistant", "DONE")),
            codex_token_count(14, 320, 256, 3, total=620),
        ],
    )
    # The root's bundle traces the child's first call: its usage comes from there.
    codex_traced_responses(
        tmp_path / CODEX_TRACE, [("resp-child-1", [{"id": "msg-child-1"}], (310, 0, 5))], "child"
    )
    (subagent,) = CodexCliHarness().parse_trajectory(run).trajectories[1:]

    assert [
        (step.source, step.start_time, step.metrics, step.event_ids or None)
        for step in subagent.steps
    ] == [
        ("user", at(11), None, None),
        ("agent", at(12), usage(310, 5), ["resp-child-1"]),
        ("user", at(13), None, None),
        ("agent", at(14), usage(320, 3, 256), None),
    ]


def test_codex_calls_a_script_made_take_their_trace_time_and_no_model_usage(
    tmp_path: Path,
) -> None:
    run = codex_code_mode_run(tmp_path)
    path = tmp_path / f"{CODEX_DAY}/rollout-2026-10-26T00-00-00-session.jsonl"
    records = [json.loads(line) for line in path.read_text().splitlines()]
    # After `exec-1`, the model call that chose it reports its usage.
    write_jsonl(path, [*records[:3], codex_token_count(1, 900, 0, 30, total=900), *records[3:]])
    log = tmp_path / CODEX_TRACE / "trace.jsonl"
    events = [json.loads(line) for line in log.read_text().splitlines()]
    for event in events:
        if event["payload"]["type"] == "tool_call_started":
            number = int(event["payload"]["tool_call_id"].removeprefix("script-"))
            # The third is out of any calendar's range: no time, not a failed conversion.
            started = 1_793_000_000_000 + 1_000 * number
            event["wall_time_unix_ms"] = started if number < 3 else 10**20
    write_jsonl(log, events)
    trajectory = CodexCliHarness().parse_trajectory(run)

    agent = [step for step in trajectory.root.steps if step.actions]
    assert [(step.source, step.metrics) for step in agent[:2]] == [
        ("agent", StepMetrics(input_tokens=900, output_tokens=30, cache_read_tokens=0)),
        ("system", None),
    ]
    # `exec-2` and `exec-3` come from a call whose usage the rollout never recorded.
    assert all(step.metrics is None for step in agent[2:])
    assert [step.start_time for step in agent if step.source == "system" and step.actions] == [
        "2026-10-26T07:33:21.000000Z",
        "2026-10-26T07:33:22.000000Z",
        None,
    ]


def test_codex_children_are_unconverted_without_the_root_rollout(tmp_path: Path) -> None:
    native_path(tmp_path, STDOUT_PATH).write_text(
        "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "session"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "id": "root-shell",
                            "type": "command_execution",
                            "command": "echo root",
                            "aggregated_output": "root",
                            "exit_code": 0,
                        },
                    }
                ),
            ]
        )
    )
    native_path(tmp_path, ".codex-orbit/sessions/rollout-child.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "session_meta",
                        "payload": {"id": "child", "parent_thread_id": "session"},
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "function_call",
                            "name": "exec_command",
                            "arguments": '{"cmd":"echo child"}',
                            "call_id": "child-call",
                        },
                    }
                ),
            ]
        )
    )
    trajectory = CodexCliHarness().parse_trajectory(context(tmp_path, "codex"))
    calls = [call for step in trajectory.root.steps for call in step.actions]

    assert [call.action_id for call in calls] == ["root-shell"]
    assert trajectory.root.trajectory.extensions[ORBIT]["parse_issues"] == [
        {"reason": "native_session_unavailable", "session_id": "session"},
        {
            "reason": "unconverted_native_sessions",
            "count": 1,
            "sources": [".codex-orbit/sessions/rollout-child.jsonl"],
        },
    ]


#: Where Codex keeps one day's rollouts, each named `rollout-<timestamp>-<thread id>.jsonl`.
CODEX_DAY = ".codex-orbit/sessions/2026/10/26"
#: The store in which OpenClaw keeps every session of agent `main`.
OPENCLAW_STORE = ".openclaw-orbit/agents/main/agent/openclaw-agent.sqlite"


def openclaw_store(root: Path) -> sqlite3.Connection:
    """OpenClaw's store under ``root``, with the columns Orbit reads."""
    path = root / OPENCLAW_STORE
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.executescript(
        "create table if not exists transcript_events (session_id text not null,"
        " seq integer not null, event_json text, event_zstd blob, primary key (session_id, seq));"
        "create table if not exists session_nodes (session_key text primary key,"
        " current_session_id text not null, spawned_by text);"
    )
    return connection


def openclaw_session(root: Path, session_id: str, events: list[dict[str, object]]) -> None:
    """Append ``events`` to the transcript of session ``session_id`` in OpenClaw's store.

    OpenClaw compresses a large event with zstd; every other event here is compressed, so
    both forms are read.
    """
    connection = openclaw_store(root)
    with connection:
        (last,) = connection.execute(
            "select coalesce(max(seq), 0) from transcript_events where session_id = ?",
            (session_id,),
        ).fetchone()
        for seq, event in enumerate(events, last + 1):
            text = json.dumps(event)
            packed = zstandard.ZstdCompressor().compress(text.encode()) if seq % 2 == 0 else None
            connection.execute(
                "insert into transcript_events (session_id, seq, event_json, event_zstd)"
                " values (?, ?, ?, ?)",
                (session_id, seq, None if packed else text, packed),
            )
    connection.close()


def openclaw_key(root: Path, key: str, session_id: str, spawned_by: str | None = None) -> None:
    """Index session ``session_id`` under ``key``, spawned by the session of ``spawned_by``."""
    connection = openclaw_store(root)
    with connection:
        connection.execute(
            "insert into session_nodes (session_key, current_session_id, spawned_by)"
            " values (?, ?, ?)",
            (key, session_id, spawned_by),
        )
    connection.close()


def subagent_refs(trajectory: TrajectoryWithSteps) -> dict[str, list[str]]:
    """Each call's referenced subagent trajectory IDs."""
    return {
        action.action_id: [action.canonical.subagent.trajectory_id]
        for step in trajectory.steps
        for action in step.actions
        if action.canonical
        and action.canonical.subagent
        and action.canonical.subagent.trajectory_id
    }


def write_jsonl(path: Path, records: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records))


def codex_message(role: str, text: str) -> dict[str, object]:
    part = "output_text" if role == "assistant" else "input_text"
    return {
        "type": "response_item",
        "payload": {"type": "message", "role": role, "content": [{"type": part, "text": text}]},
    }


def codex_subagent_run(tmp_path: Path) -> TrajectoryParseContext:
    """Thread ``session``, whose code-mode script ``spawn`` started thread ``child``.

    The script then sent the child a second input.
    """
    script = (
        "const child = await tools.multi_agent_v1__spawn_agent({message: 'Wait.'});\n"
        "await tools.multi_agent_v1__send_input({target: child.agent_id, message: 'Reply.'});"
    )
    write_jsonl(
        tmp_path / f"{CODEX_DAY}/rollout-2026-10-26T00-00-00-session.jsonl",
        [
            {"type": "session_meta", "payload": {"id": "session"}},
            codex_message("user", "Use the task MCP."),
            {
                "type": "response_item",
                "payload": {
                    "type": "custom_tool_call",
                    "call_id": "spawn",
                    "name": "exec",
                    "input": script,
                },
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "custom_tool_call_output",
                    "call_id": "spawn",
                    "output": '{"agent_id": "child"}',
                },
            },
        ],
    )
    write_jsonl(
        tmp_path / f"{CODEX_DAY}/rollout-2026-10-26T00-00-01-child.jsonl",
        [
            {"type": "session_meta", "payload": {"id": "child", "parent_thread_id": "session"}},
            codex_message("user", "<environment_context/>"),
            {"type": "event_msg", "payload": {"type": "user_message", "message": "Wait."}},
            codex_message("assistant", "Waiting."),
            {"type": "event_msg", "payload": {"type": "user_message", "message": "Reply."}},
            codex_message("assistant", "DONE"),
        ],
    )
    return context(tmp_path, "codex")


def openclaw_subagent_run(
    tmp_path: Path, child_events: list[dict[str, object]] | None = None
) -> TrajectoryParseContext:
    """Session ``session``, whose ``sessions_spawn`` call ``spawn`` started session ``child``.

    The child holds ``child_events``, or by default a delegated write.
    """
    openclaw_session(
        tmp_path,
        "session",
        [
            {"type": "message", "message": {"role": "user", "content": "Use the task MCP."}},
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "toolCall",
                            "id": "spawn",
                            "name": "sessions_spawn",
                            "arguments": {"task": "Write the marker."},
                        }
                    ],
                },
            },
            {
                "type": "message",
                "message": {
                    "role": "toolResult",
                    "toolCallId": "spawn",
                    "toolName": "sessions_spawn",
                    "content": [{"type": "text", "text": "accepted"}],
                    "details": {"childSessionKey": "agent:main:subagent:run-1"},
                },
            },
        ],
    )
    openclaw_session(
        tmp_path,
        "child",
        child_events
        or [
            {
                "type": "message",
                "message": {"role": "user", "content": "[Subagent Task] Write the marker."},
            },
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "toolCall",
                            "id": "write",
                            "name": "write",
                            "arguments": {"path": "marker.txt", "content": "MARKER"},
                        }
                    ],
                    "usage": {"input": 10, "output": 1, "cost": {"total": 0.01}},
                },
            },
            {
                "type": "message",
                "message": {
                    "role": "toolResult",
                    "toolCallId": "write",
                    "content": [{"type": "text", "text": "Wrote 6 bytes."}],
                },
            },
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Wrote the marker."}],
                    "usage": {"input": 20, "output": 1},
                },
            },
        ],
    )
    openclaw_key(tmp_path, "agent:main:explicit:session", "session")
    openclaw_key(tmp_path, "agent:main:subagent:run-1", "child", "agent:main:explicit:session")
    return context(tmp_path, "openclaw")


#: A thread whose model ran `exec` scripts says when no rollout trace records their calls.
UNTRACED = {"reason": "rollout_trace_unavailable", "session_id": "session"}
SUBAGENT_RUNS = [
    pytest.param(CodexCliHarness(), codex_subagent_run, [UNTRACED], id="codex"),
    pytest.param(OpenClawCliHarness(), openclaw_subagent_run, [], id="openclaw"),
]


@pytest.mark.parametrize(("harness", "run", "untraced"), SUBAGENT_RUNS)
def test_subagents_are_embedded_and_referenced_from_their_spawn(
    tmp_path: Path, harness, run, untraced: list[dict[str, str]]
) -> None:
    trajectory = harness.parse_trajectory(run(tmp_path))
    (subagent,) = trajectory.children_of(trajectory.root.trajectory_id)

    assert subagent.trajectory_id == f"{trajectory.root.trajectory_id}-subagent-child"
    assert subagent.session_id == "child"
    assert subagent_refs(trajectory.root) == {"spawn": [subagent.trajectory_id]}
    assert subagent.trajectory.agent == trajectory.root.trajectory.agent
    # Converted, the child is no longer unused evidence.
    issues = (trajectory.root.trajectory.extensions or {}).get(ORBIT, {}).get("parse_issues", [])
    assert issues == untraced


def test_codex_subagent_follows_every_input_its_parent_sent(tmp_path: Path) -> None:
    trajectory = CodexCliHarness().parse_trajectory(codex_subagent_run(tmp_path))
    (subagent,) = trajectory.children_of(trajectory.root.trajectory_id)

    # Spawned, then messaged again; injected context stays out.
    assert [(step.source, text_of(step)) for step in subagent.steps] == [
        ("user", "Wait."),
        ("agent", "Waiting."),
        ("user", "Reply."),
        ("agent", "DONE"),
    ]


def test_openclaw_subagent_keeps_its_delegated_task_and_tool_calls(tmp_path: Path) -> None:
    trajectory = OpenClawCliHarness().parse_trajectory(openclaw_subagent_run(tmp_path))
    (subagent,) = trajectory.children_of(trajectory.root.trajectory_id)
    first, write, final = subagent.steps

    assert (first.source, text_of(first)) == ("user", "[Subagent Task] Write the marker.")
    assert [call.name for call in write.actions] == ["write"]
    (result,) = write.actions
    assert result.output[0].text == "Wrote 6 bytes."
    assert text_of(final) == "Wrote the marker."
    assert subagent.trajectory.final_metrics.total_input_tokens == 30
    # A native usage record carries a price; Orbit reports tokens only.
    assert "cost" not in trajectory.to_jsonl().decode()


@pytest.mark.parametrize(("harness", "run", "untraced"), SUBAGENT_RUNS)
def test_a_child_no_spawn_result_names_stays_reported(
    tmp_path: Path, harness, run, untraced: list[dict[str, str]]
) -> None:
    parse = run(tmp_path)
    if isinstance(harness, CodexCliHarness):
        orphan = f"{CODEX_DAY}/rollout-2026-10-26T00-50-00-orphan.jsonl"
        write_jsonl(
            tmp_path / orphan,
            [
                {
                    "type": "session_meta",
                    "payload": {"id": "orphan", "parent_thread_id": "session"},
                },
                {"type": "event_msg", "payload": {"type": "user_message", "message": "hi"}},
            ],
        )
        expected = [
            {"reason": "unlinked_subagent", "source": orphan},
            {"reason": "unconverted_native_sessions", "count": 1, "sources": [orphan]},
        ]
    else:
        openclaw_session(
            tmp_path, "orphan", [{"type": "message", "message": {"role": "user", "content": "hi"}}]
        )
        openclaw_key(
            tmp_path, "agent:main:subagent:orphan", "orphan", "agent:main:explicit:session"
        )
        expected = [
            {"reason": "unlinked_subagent", "session_id": "orphan"},
            {"reason": "unconverted_native_sessions", "count": 1, "session_ids": ["orphan"]},
        ]

    trajectory = harness.parse_trajectory(parse)

    assert [item.session_id for item in trajectory.children_of(trajectory.root.trajectory_id)] == [
        "child"
    ]
    assert trajectory.root.trajectory.extensions[ORBIT]["parse_issues"] == expected + untraced


@pytest.mark.parametrize(("harness", "run", "untraced"), SUBAGENT_RUNS)
def test_a_child_claimed_twice_is_converted_once(
    tmp_path: Path, harness, run, untraced: list[dict[str, str]]
) -> None:
    parse = run(tmp_path)
    if isinstance(harness, CodexCliHarness):
        rollout = next((tmp_path / CODEX_DAY).glob("*-child.jsonl"))
        duplicate = f"{CODEX_DAY}/rollout-2026-10-26T00-50-00-child.jsonl"
        shutil.copy(rollout, tmp_path / duplicate)
        expected = [
            {"reason": "unlinked_subagent", "source": duplicate},
            {"reason": "unconverted_native_sessions", "count": 1, "sources": [duplicate]},
        ]
    else:
        # A second key names the same child session.
        openclaw_key(tmp_path, "agent:main:subagent:alias", "child", "agent:main:explicit:session")
        expected = []

    trajectory = harness.parse_trajectory(parse)

    assert [item.session_id for item in trajectory.children_of(trajectory.root.trajectory_id)] == [
        "child"
    ]
    issues = (trajectory.root.trajectory.extensions or {}).get(ORBIT, {}).get("parse_issues", [])
    assert issues == expected + untraced


def test_codex_nested_spawn_agent_calls_nest_their_trajectories(tmp_path: Path) -> None:
    """A thread's own children embed in its trajectory, whichever call form spawned them."""
    sessions = tmp_path / ".codex-orbit/sessions"

    def thread(name: str, parent: str | None, first: str, spawns: str | None) -> None:
        records: list[dict[str, object]] = [
            {"type": "session_meta", "payload": {"id": name, "parent_thread_id": parent}},
            {"type": "event_msg", "payload": {"type": "user_message", "message": first}},
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": first}],
                },
            },
        ]
        if spawns is not None:
            records += [
                {
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "namespace": "multi_agent_v1",
                        "name": "spawn_agent",
                        "arguments": json.dumps({"message": f"Help {name}"}),
                        "call_id": f"spawn-{spawns}",
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "function_call_output",
                        "call_id": f"spawn-{spawns}",
                        "output": json.dumps({"agent_id": spawns, "nickname": spawns}),
                    },
                },
            ]
        write_jsonl(sessions / f"rollout-x-{name}.jsonl", records)

    thread("session", None, "Use the task MCP.", "child")
    thread("child", "session", "Help session", "grandchild")
    thread("grandchild", "child", "Help child", None)

    trajectory = CodexCliHarness().parse_trajectory(context(tmp_path, "codex"))
    (child,) = trajectory.children_of(trajectory.root.trajectory_id)
    (grandchild,) = trajectory.children_of(child.trajectory_id)

    assert subagent_refs(trajectory.root) == {"spawn-child": ["codex-trajectory-subagent-child"]}
    assert subagent_refs(child) == {
        "spawn-grandchild": ["codex-trajectory-subagent-child-subagent-grandchild"]
    }
    assert child.steps[1].actions[0].name == "multi_agent.spawn_agent"
    assert [text_of(step) for step in grandchild.steps] == ["Help child"]
    assert "parse_issues" not in (trajectory.root.trajectory.extensions or {}).get(ORBIT, {})


#: Thread ``session``'s rollout trace bundle, named `trace-<trace id>-<thread id>`.
CODEX_TRACE = ".codex-orbit/rollout-traces/trace-1-session"


def codex_code_mode_run(tmp_path: Path) -> TrajectoryParseContext:
    """Model calls ``exec-<n>``, each running a script that made call ``script-<n>``.

    The scripts ran a command, called the task MCP and applied a patch. The rollout keeps
    only the ``exec`` calls; the trace records each script's call, with what it sent, what
    its MCP server reported and what it got back in its bundle's payload files.
    """
    scripts = {
        "exec-1": "await tools.exec_command({cmd: 'cat nonce.txt'});",
        "exec-2": "await tools.mcp__task_proof__derive_fragment({nonce: 'N1'});",
        "exec-3": "await tools.apply_patch('*** Begin Patch\\n*** End Patch');",
    }
    write_jsonl(
        tmp_path / f"{CODEX_DAY}/rollout-2026-10-26T00-00-00-session.jsonl",
        [
            {"type": "session_meta", "payload": {"id": "session"}},
            codex_message("user", "Use the task MCP."),
            *(
                {
                    "type": "response_item",
                    "payload": {
                        "type": "custom_tool_call",
                        "call_id": call,
                        "name": "exec",
                        "input": script,
                    },
                }
                for call, script in scripts.items()
            ),
        ],
    )
    bundle = tmp_path / CODEX_TRACE
    payloads = {
        1: {
            "tool_name": "exec_command",
            "payload": {"type": "function", "arguments": '{"cmd": "cat nonce.txt"}'},
        },
        2: {"type": "code_mode_response", "value": {"exit_code": 0, "output": "N1\n"}},
        3: {
            "tool_name": "derive_fragment",
            "tool_namespace": "mcp__task_proof",
            "payload": {"type": "function", "arguments": '{"nonce": "N1"}'},
        },
        4: {"invocation": {"server": "task-proof"}},
        5: {"type": "code_mode_response", "value": {"content": [{"type": "text", "text": "F1"}]}},
        6: {
            "tool_name": "apply_patch",
            "payload": {"type": "custom", "input": "*** Begin Patch\n*** End Patch"},
        },
        7: {"type": "code_mode_response", "value": {}},
    }
    (bundle / "payloads").mkdir(parents=True)
    for number, payload in payloads.items():
        (bundle / f"payloads/{number}.json").write_text(json.dumps(payload))

    def traced(kind: str, **fields: object) -> dict[str, object]:
        return {"thread_id": "session", "payload": {"type": kind, **fields}}

    def cell(number: int) -> dict[str, object]:
        return traced(
            "code_cell_started", runtime_cell_id=str(number), model_visible_call_id=f"exec-{number}"
        )

    def started(number: int, payload: int) -> dict[str, object]:
        return traced(
            "tool_call_started",
            tool_call_id=f"script-{number}",
            requester={"type": "code_cell", "runtime_cell_id": str(number)},
            invocation_payload={"path": f"payloads/{payload}.json"},
        )

    def ended(number: int, payload: int) -> dict[str, object]:
        return traced(
            "tool_call_ended",
            tool_call_id=f"script-{number}",
            status="completed",
            result_payload={"path": f"payloads/{payload}.json"},
        )

    write_jsonl(
        bundle / "trace.jsonl",
        [
            cell(1),
            started(1, 1),
            ended(1, 2),
            cell(2),
            started(2, 3),
            traced(
                "tool_call_runtime_ended",
                tool_call_id="script-2",
                runtime_payload={"path": "payloads/4.json"},
            ),
            ended(2, 5),
            cell(3),
            started(3, 6),
            ended(3, 7),
        ],
    )
    return context(tmp_path, "codex")


def script_steps(trajectory: AtifTrajectory) -> list[tuple[str, str, str]]:
    """Each script call with the model call before it and the call whose script made it."""
    steps = trajectory.root.steps
    return [
        (
            steps[index - 1].actions[0].action_id,
            call.name,
            call.parent_action_id,
        )
        for index, step in enumerate(steps)
        if step.source == "system" and step.actions
        for call in step.actions
    ]


def test_codex_code_mode_script_calls_are_steps_no_inference_chose(tmp_path: Path) -> None:
    trajectory = CodexCliHarness().parse_trajectory(codex_code_mode_run(tmp_path))
    calls = {
        call.action_id: (call, step.actions[0])
        for step in trajectory.root.steps
        if step.source == "system" and step.actions
        for call in step.actions
    }

    # Each follows the model's `exec` call whose script made it, and names it.
    assert script_steps(trajectory) == [
        ("exec-1", "exec_command", "exec-1"),
        ("exec-2", "mcp__task-proof__derive_fragment", "exec-2"),
        ("exec-3", "apply_patch", "exec-3"),
    ]
    command, result = calls["script-1"]
    assert command.arguments == {"cmd": "cat nonce.txt"}
    assert json.loads(result.output[0].text) == {"exit_code": 0, "output": "N1\n"}
    mcp, result = calls["script-2"]
    assert mcp.arguments == {"nonce": "N1"}
    # The trace's namespace sanitizes the server name; Codex's record of the call keeps it.
    assert (mcp.canonical.mcp.server_name, mcp.canonical.mcp.tool_name) == (
        "task-proof",
        "derive_fragment",
    )
    assert result.output[0].text == "F1"
    assert not result.errored
    patch, result = calls["script-3"]
    assert patch.arguments == {"input": "*** Begin Patch\n*** End Patch"}
    # What the script got back, which for a patch is nothing.
    assert result.output[0].text == "{}"
    # Every call a model inference chose is an `exec` script.
    assert {
        call.name
        for step in trajectory.root.steps
        if step.source == "agent"
        for call in step.actions
    } == {"exec"}
    assert "parse_issues" not in (trajectory.root.trajectory.extensions or {}).get(ORBIT, {})


def test_codex_script_call_after_a_later_model_call_follows_that_call(tmp_path: Path) -> None:
    parse = codex_code_mode_run(tmp_path)
    log = tmp_path / CODEX_TRACE / "trace.jsonl"
    events = [json.loads(line) for line in log.read_text().splitlines()]
    # The first script yielded, so its command ran only after the model's next `exec`.
    first = [event for event in events if event["payload"].get("tool_call_id") == "script-1"]
    rest = [event for event in events if event not in first]
    later = next(
        index
        for index, event in enumerate(rest)
        if event["payload"].get("model_visible_call_id") == "exec-2"
    )
    write_jsonl(log, rest[: later + 1] + first + rest[later + 1 :])

    trajectory = CodexCliHarness().parse_trajectory(parse)

    assert script_steps(trajectory)[0] == ("exec-2", "exec_command", "exec-1")
    assert "parse_issues" not in (trajectory.root.trajectory.extensions or {}).get(ORBIT, {})


def test_codex_code_mode_failed_script_calls_are_errors(tmp_path: Path) -> None:
    parse = codex_code_mode_run(tmp_path)
    payloads = tmp_path / CODEX_TRACE / "payloads"
    # The MCP tool reported an error; the patch never ran.
    reply = {"content": [{"type": "text", "text": "unknown nonce"}], "isError": True}
    (payloads / "5.json").write_text(json.dumps({"type": "code_mode_response", "value": reply}))
    (payloads / "7.json").write_text(json.dumps({"type": "error", "error": "patch rejected"}))

    trajectory = CodexCliHarness().parse_trajectory(parse)
    results = {
        result.action_id: result
        for step in trajectory.root.steps
        if step.source == "system" and step.actions
        for result in step.actions
    }

    mcp = results["script-2"]
    assert (mcp.output[0].text, mcp.errored) == ("unknown nonce", True)
    patch = results["script-3"]
    assert (patch.output[0].text, patch.errored) == ("patch rejected", True)


def test_codex_code_mode_without_its_trace_says_so(tmp_path: Path) -> None:
    parse = codex_code_mode_run(tmp_path)
    shutil.rmtree(tmp_path / CODEX_TRACE)

    trajectory = CodexCliHarness().parse_trajectory(parse)

    assert script_steps(trajectory) == []
    assert trajectory.root.trajectory.extensions[ORBIT]["parse_issues"] == [UNTRACED]


def test_codex_trace_reads_only_its_own_payload_files(tmp_path: Path) -> None:
    parse = codex_code_mode_run(tmp_path)
    outside = json.dumps({"type": "code_mode_response", "value": "outside"})
    (tmp_path / "outside.json").write_text(outside)
    log = tmp_path / CODEX_TRACE / "trace.jsonl"
    events = [json.loads(line) for line in log.read_text().splitlines()]
    for event in events:
        if event["payload"].get("tool_call_id") == "script-1":
            for ref in event["payload"].values():
                if isinstance(ref, dict) and "path" in ref:
                    ref["path"] = "../../../outside.json"
    write_jsonl(log, events)

    trajectory = CodexCliHarness().parse_trajectory(parse)
    (step,) = [
        step
        for step in trajectory.root.steps
        if step.source == "system" and step.actions and step.actions[0].action_id == "script-1"
    ]

    assert (step.actions[0].arguments, step.actions[0].output) == ({}, [])
    # Neither the arguments nor the result were read.
    source = f"{CODEX_TRACE}/../../../outside.json"
    unavailable = {"reason": "trace_payload_unavailable", "source": source}
    assert trajectory.root.trajectory.extensions[ORBIT]["parse_issues"] == [
        unavailable,
        unavailable,
    ]


PRUNE_TRACE = Path(prune_trace.__file__)


def prune_codex_trace(root: Path) -> None:
    """One pass of the trace pruner, run as the Sandbox runs it, which then stops."""
    stop = root.parent / "prune.stop"
    stop.touch()
    subprocess.run([sys.executable, "-I", PRUNE_TRACE, root, stop], check=True)


def codex_trace_event(kind: str, **fields: object) -> dict[str, object]:
    return {"thread_id": "session", "payload": {"type": kind, **fields}}


def codex_payload_ref(number: int) -> dict[str, object]:
    return {
        "raw_payload_id": f"raw_payload:{number}",
        "kind": {"type": "inference_request"},
        "path": f"payloads/{number}.json",
    }


def test_codex_trace_pruning_empties_every_payload_the_parser_never_reads(
    tmp_path: Path,
) -> None:
    parse = codex_code_mode_run(tmp_path)
    bundle = tmp_path / CODEX_TRACE
    log = bundle / "trace.jsonl"
    scripts = [json.loads(line) for line in log.read_text().splitlines()]
    ref, traced = codex_payload_ref, codex_trace_event
    # Payloads 1-7 are the script calls'; 8 is the one response the parser reads.
    usage = {"input_tokens": 1200, "cached_input_tokens": 1024, "output_tokens": 40}
    output = [{"type": "custom_tool_call", "call_id": "exec-1"}]
    (bundle / "payloads/8.json").write_text(
        json.dumps({"token_usage": usage, "output_items": output})
    )
    unread = range(9, 19)
    for number in [*unread, 19]:
        (bundle / f"payloads/{number}.json").write_text(json.dumps({"input": ["x" * 1000]}))
    events = [
        traced("thread_started", thread_id="session", metadata_payload=ref(9)),
        traced("inference_started", inference_call_id="inference-1", request_payload=ref(10)),
        traced(
            "inference_completed",
            inference_call_id="inference-1",
            response_id="resp-1",
            response_payload=ref(8),
        ),
        traced(
            "tool_call_started",
            tool_call_id="exec-1",
            model_visible_call_id="exec-1",
            requester={"type": "model"},
            invocation_payload=ref(11),
        ),
        *scripts,
        traced(
            "tool_call_ended", tool_call_id="exec-1", status="completed", result_payload=ref(12)
        ),
        traced("code_cell_initial_response", runtime_cell_id="1", response_payload=ref(13)),
        traced("code_cell_ended", runtime_cell_id="1", response_payload=ref(14)),
        traced("compaction_request_started", request_payload=ref(15)),
        traced(
            "inference_failed", inference_call_id="inference-2", partial_response_payload=ref(16)
        ),
        traced("protocol_event_observed", event_payload=ref(17)),
        traced("other", payloads=[ref(18)]),
    ]
    write_jsonl(log, events)
    # An event Codex is still writing: its payload is finished, but nothing names it yet.
    with log.open("a") as stream:
        stream.write(json.dumps(traced("inference_started", request_payload=ref(19)))[:-10])
    kept = {path: path.read_bytes() for path in bundle.rglob("*") if path.is_file()}
    before = CodexCliHarness().parse_trajectory(parse)

    prune_codex_trace(tmp_path / ".codex-orbit/rollout-traces")

    emptied = {bundle / f"payloads/{number}.json" for number in unread}
    assert {path for path in kept if path.read_bytes() != kept[path]} == emptied
    assert all(path.stat().st_size == 0 for path in emptied)
    after = CodexCliHarness().parse_trajectory(parse)
    assert after == before
    # The response the parser read named its step and gave it its usage.
    assert after.root.steps[1].event_ids == ["resp-1"]
    assert after.root.steps[1].metrics.input_tokens == 1200
    # Nothing is amiss but the line Codex was still writing.
    assert [
        issue["reason"] for issue in after.root.trajectory.extensions[ORBIT]["parse_issues"]
    ] == ["malformed_json"]


def test_codex_trace_pruning_reads_each_event_once_as_codex_appends_it(tmp_path: Path) -> None:
    root = tmp_path / "rollout-traces"
    bundle = root / "trace-1-session"
    (bundle / "payloads").mkdir(parents=True)
    for number in (1, 2, 3):
        (bundle / f"payloads/{number}.json").write_text("{}")
    log = bundle / "trace.jsonl"
    started, request, ended = (
        json.dumps(event) + "\n"
        for event in (
            codex_trace_event(
                "tool_call_started",
                tool_call_id="call",
                requester={"type": "code_cell"},
                invocation_payload=codex_payload_ref(1),
            ),
            codex_trace_event("inference_started", request_payload=codex_payload_ref(2)),
            # Read only because its call is a script's, which an earlier pass saw start.
            codex_trace_event(
                "tool_call_ended", tool_call_id="call", result_payload=codex_payload_ref(3)
            ),
        )
    )
    # Codex is still writing the second line.
    log.write_text(started + request[:40])
    bundles: dict[str, prune_trace.Bundle] = {}

    assert prune_trace.prune(str(root), bundles) == []
    assert (bundle / "payloads/2.json").read_text() == "{}"
    with log.open("a") as stream:
        stream.write(request[40:] + ended)
    assert prune_trace.prune(str(root), bundles) == []

    assert [(bundle / f"payloads/{n}.json").read_text() for n in (1, 2, 3)] == ["{}", "", "{}"]
    assert bundles[str(bundle)].offset == log.stat().st_size


def test_codex_trace_pruning_touches_only_its_bundles_payload_files(tmp_path: Path) -> None:
    bundle = tmp_path / CODEX_TRACE
    (bundle / "payloads").mkdir(parents=True)
    outside = tmp_path / "outside.json"
    outside.write_text("the agent's")
    (bundle / "payloads/1.json").symlink_to(outside)
    (bundle / "payloads/2.json").write_text("{}")
    # Another bundle whose payloads are a link to a directory elsewhere.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "1.json").write_text("the agent's")
    linked = tmp_path / ".codex-orbit/rollout-traces/trace-2-session"
    linked.mkdir()
    (linked / "payloads").symlink_to(elsewhere)
    for directory in (bundle, linked):
        write_jsonl(
            directory / "trace.jsonl",
            [
                codex_trace_event("inference_started", request_payload={"path": path})
                for path in ("payloads/1.json", "../../../outside.json", "payloads/2.json")
            ],
        )

    prune_codex_trace(tmp_path / ".codex-orbit/rollout-traces")

    assert outside.read_text() == "the agent's"
    assert (elsewhere / "1.json").read_text() == "the agent's"
    assert (bundle / "payloads/1.json").is_symlink()
    assert (bundle / "payloads/2.json").read_text() == ""


class LocalSandbox:
    """The Host as the agent's Sandbox, for a Harness's own files and its search path."""

    async def exec(self, argv, **kwargs):  # type: ignore[no-untyped-def]
        assert list(argv) == ["sh", "-c", 'printf %s "$PATH"']
        return ExecResult(exit_code=0, stdout=os.environ["PATH"])

    async def write_file(self, path, data, **kwargs):  # type: ignore[no-untyped-def]
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(data)


FAKE_CODEX = """
import json, os, sys, time

bundle = os.path.join(os.environ["CODEX_ROLLOUT_TRACE_ROOT"], "trace-1-session")
os.makedirs(os.path.join(bundle, "payloads"), exist_ok=True)


def traced(number, kind, field):
    with open(os.path.join(bundle, "payloads", f"{number}.json"), "w") as stream:
        stream.write('{"input": "the conversation so far"}')
    event = {"type": kind, field: {"path": f"payloads/{number}.json"}}
    with open(os.path.join(bundle, "trace.jsonl"), "a") as stream:
        stream.write(json.dumps({"payload": event}) + "\\n")


traced(1, "inference_started", "request_payload")
traced(2, "inference_completed", "response_payload")
request = os.path.join(bundle, "payloads", "1.json")
deadline = time.monotonic() + 30
while os.path.getsize(request) and time.monotonic() < deadline:
    time.sleep(0.05)
print(json.dumps({"type": "pruned", "while_running": not os.path.getsize(request)}))
traced(3, "inference_started", "request_payload")
sys.exit(7)
"""


async def launch_codex(
    home: Path, program: str, *, before: Callable[[], None] = lambda: None
) -> subprocess.CompletedProcess[str]:
    """Run codex-cli's launch script under ``sh`` on the Host, ``program`` as ``codex``."""
    codex = home / ".local/bin/codex"
    codex.parent.mkdir(parents=True)
    codex.write_text(f"#!{sys.executable}\n{program}")
    codex.chmod(0o755)
    prompt = home / ".orbit-harness/prompt.md"
    prompt.parent.mkdir()
    prompt.write_text("Solve it.")
    command = await CodexCliHarness().prepare_command(
        str(prompt),
        LocalSandbox(),  # type: ignore[arg-type]
        session(home=str(home)),
        native_session_id=None,
    )
    before()
    # The framework's Python of a Sandbox is the Host's here.
    script = command.script.replace(agent_python(OperatingSystem.LINUX), sys.executable)
    return subprocess.run(
        ["sh", "-c", script], cwd=home, env=command.env, capture_output=True, text=True, timeout=60
    )


async def test_codex_launch_prunes_its_trace_while_it_runs_and_keeps_its_status(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"

    done = await launch_codex(home, FAKE_CODEX)

    assert done.returncode == 7, done.stderr
    assert json.loads(done.stdout) == {"type": "pruned", "while_running": True}
    payloads = home / ".codex-orbit/rollout-traces/trace-1-session/payloads"
    # The last request was emptied after Codex exited; the response is kept.
    assert [(payloads / f"{n}.json").stat().st_size == 0 for n in (1, 2, 3)] == [
        True,
        False,
        True,
    ]


async def test_codex_launch_keeps_its_status_when_the_pruner_cannot_be_stopped(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    stop = home / ".codex-orbit/orbit-prune-trace.stop"

    # Nothing can write the stop file where a directory is.
    done = await launch_codex(home, "import sys; sys.exit(7)", before=stop.mkdir)

    assert done.returncode == 7, done.stderr
    assert stop.is_dir()


def test_openclaw_nested_spawns_nest_their_trajectories(tmp_path: Path) -> None:
    def session(name: str, first: str, spawns: str | None) -> None:
        records: list[dict[str, object]] = [
            {"type": "message", "message": {"role": "user", "content": first}}
        ]
        if spawns is not None:
            records += [
                {
                    "type": "message",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "toolCall", "id": f"spawn-{spawns}", "name": "sessions_spawn"}
                        ],
                    },
                },
                {
                    "type": "message",
                    "message": {
                        "role": "toolResult",
                        "toolCallId": f"spawn-{spawns}",
                        "toolName": "sessions_spawn",
                        "content": [{"type": "text", "text": "accepted"}],
                        "details": {"status": "accepted", "childSessionKey": f"key-{spawns}"},
                    },
                },
            ]
        openclaw_session(tmp_path, name, records)

    session("session", "Use the task MCP.", "child")
    session("child", "Help session", "grandchild")
    session("grandchild", "Help child", None)
    openclaw_key(tmp_path, "key-session", "session")
    openclaw_key(tmp_path, "key-child", "child", "key-session")
    openclaw_key(tmp_path, "key-grandchild", "grandchild", "key-child")

    trajectory = OpenClawCliHarness().parse_trajectory(context(tmp_path, "openclaw"))
    (child,) = trajectory.children_of(trajectory.root.trajectory_id)
    (grandchild,) = trajectory.children_of(child.trajectory_id)

    assert subagent_refs(trajectory.root) == {"spawn-child": ["openclaw-trajectory-subagent-child"]}
    assert subagent_refs(child) == {
        "spawn-grandchild": ["openclaw-trajectory-subagent-child-subagent-grandchild"]
    }
    assert [text_of(step) for step in grandchild.steps] == ["Help child"]
    assert "parse_issues" not in (trajectory.root.trajectory.extensions or {}).get(ORBIT, {})


@pytest.mark.parametrize("name", ["grok", "openclaw"])
def test_turns_missing_from_the_native_session_come_from_stdout_with_their_failures(
    tmp_path: Path, name: str
) -> None:
    """A resume that failed before writing to the session still appears, with its error."""
    if name == "grok":
        harness = GrokBuildHarness()
        write_jsonl(
            tmp_path / ".grok-orbit/sessions/session/chat_history.jsonl",
            [
                {
                    "type": "user",
                    "prompt_index": 0,
                    "content": [{"type": "text", "text": "<user_query>\nfirst\n</user_query>"}],
                },
                {"type": "assistant", "content": "one"},
            ],
        )
        stdout = [
            json.dumps({"type": "error", "message": "late failure", "sessionId": "session"}),
            json.dumps({"type": "error", "message": "could not resume", "sessionId": "session"}),
        ]
    else:
        harness = OpenClawCliHarness()
        openclaw_session(
            tmp_path,
            "session",
            [
                {"type": "message", "message": {"role": "user", "content": "first"}},
                {
                    "type": "message",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "one"}]},
                },
            ],
        )
        meta = {"agentMeta": {"sessionId": "session"}}
        stdout = [
            json.dumps(
                {
                    "payloads": [{"text": "one"}, {"text": "late failure", "isError": True}],
                    "meta": meta,
                }
            ),
            json.dumps({"status": "error", "error": "could not resume", "meta": meta}),
        ]
    first = stdout[0] + "\n"
    native_path(tmp_path, STDOUT_PATH).write_text(first + stdout[1] + "\n")
    native_path(tmp_path, INVOCATIONS_PATH).write_text(
        json.dumps({"prompt": "first", "session_id": None, "stdout_offset": 0})
        + "\n"
        + json.dumps({"prompt": "second", "session_id": "session", "stdout_offset": len(first)})
        + "\n"
    )
    trajectory = harness.parse_trajectory(context(tmp_path, name))

    assert [(step.source, text_of(step)) for step in trajectory.root.steps] == [
        ("user", "first"),
        ("agent", "one"),
        ("system", "late failure"),
        ("user", "second"),
        ("system", "could not resume"),
    ]
    assert {
        "reason": "prompt_not_in_native_session",
        "invocation": 2,
    } in trajectory.root.trajectory.extensions[ORBIT]["parse_issues"]


def test_openclaw_parser_preserves_mcp_call_and_result(tmp_path: Path) -> None:
    openclaw_session(
        tmp_path,
        "session",
        [
            {"type": "message", "message": {"role": "user", "content": "Use the task MCP."}},
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "toolCall",
                            "id": "call-1",
                            "name": "task-proof__derive_fragment",
                            "arguments": {"nonce": "abc"},
                        }
                    ],
                    "usage": {
                        "input": 10,
                        "cacheRead": 30,
                        "cacheWrite": 5,
                        "output": 2,
                        "cost": {"total": 0.25},
                    },
                },
            },
            {
                "type": "message",
                "message": {
                    "role": "toolResult",
                    "toolCallId": "call-1",
                    "content": [{"type": "text", "text": "xyz"}],
                },
            },
        ],
    )
    trajectory = OpenClawCliHarness().parse_trajectory(context(tmp_path, "openclaw"))

    assert text_of(trajectory.root.steps[0]) == "Use the task MCP."
    assert trajectory.root.steps[1].actions[0].canonical.mcp.tool_name == "derive_fragment"
    assert trajectory.root.steps[1].actions[0].output[0].text == "xyz"
    # Native input excludes the cache; ATIF prompt tokens include reads and writes.
    metrics = trajectory.root.steps[1].metrics
    assert (metrics.input_tokens, metrics.cache_read_tokens, metrics.output_tokens) == (45, 30, 2)
    assert trajectory.root.trajectory.final_metrics.total_input_tokens == 45
    assert trajectory.root.trajectory.final_metrics.total_cache_read_tokens == 30
    assert "cost" not in trajectory.to_jsonl().decode()


def test_openclaw_names_the_store_s_other_sessions_but_not_its_index(tmp_path: Path) -> None:
    openclaw_session(
        tmp_path,
        "session",
        [
            {
                "type": "message",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
            }
        ],
    )
    openclaw_key(tmp_path, "agent:main:explicit:session", "session")
    # A key whose session holds no transcript is no session to convert.
    openclaw_key(tmp_path, "agent:main:explicit:gone", "gone")
    # Sessions neither the root nor spawned by it, written out of order: the first ten are named.
    for index in reversed(range(11)):
        openclaw_session(tmp_path, f"other-{index:02}", [{"type": "message"}])

    trajectory = OpenClawCliHarness().parse_trajectory(context(tmp_path, "openclaw"))

    assert trajectory.root.trajectory.extensions[ORBIT]["parse_issues"] == [
        {
            "reason": "unconverted_native_sessions",
            "count": 11,
            "session_ids": [f"other-{index:02}" for index in range(10)],
        }
    ]


def test_openclaw_reports_an_event_it_cannot_read_and_converts_the_rest(tmp_path: Path) -> None:
    reply = {
        "type": "message",
        "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
    }
    openclaw_session(tmp_path, "session", [reply])
    with openclaw_store(tmp_path) as connection:
        connection.execute(
            "insert into transcript_events (session_id, seq, event_json, event_zstd)"
            " values ('session', 5, '{not json', null), ('session', 6, null, x'00')"
        )
    connection.close()

    trajectory = OpenClawCliHarness().parse_trajectory(context(tmp_path, "openclaw"))

    assert [text_of(step) for step in trajectory.root.steps if step.source == "agent"] == ["done"]
    assert [
        (issue["reason"], issue["seq"])
        for issue in trajectory.root.trajectory.extensions[ORBIT]["parse_issues"]
    ] == [("malformed_json", 5), ("malformed_json", 6)]


def test_openclaw_reports_a_damaged_store_rather_than_the_rows_it_still_answers(
    tmp_path: Path,
) -> None:
    long = {"type": "message", "message": {"role": "user", "content": "x" * 3000}}
    openclaw_session(tmp_path, "session", [long] * 60)
    store = tmp_path / OPENCLAW_STORE
    data = bytearray(store.read_bytes())
    data[4096 * 2 + 8 : 4096 * 2 + 40] = b"\xff" * 32  # one table page's cell pointers
    store.write_bytes(bytes(data))

    trajectory = OpenClawCliHarness().parse_trajectory(context(tmp_path, "openclaw"))

    (unreadable, missing) = trajectory.root.trajectory.extensions[ORBIT]["parse_issues"]
    assert unreadable["reason"] == "native_store_unreadable"
    assert unreadable["detail"].startswith("quick_check: ")
    assert missing["reason"] == "native_session_unavailable"


def test_openclaw_reports_a_store_it_cannot_read(tmp_path: Path) -> None:
    store = tmp_path / OPENCLAW_STORE
    store.parent.mkdir(parents=True)
    store.write_bytes(b"not a database")

    trajectory = OpenClawCliHarness().parse_trajectory(context(tmp_path, "openclaw"))

    reasons = [
        issue["reason"] for issue in trajectory.root.trajectory.extensions[ORBIT]["parse_issues"]
    ]
    assert reasons == ["native_store_unreadable", "native_session_unavailable"]


def openclaw_entry(second: int | None, role: str, **message: object) -> dict[str, object]:
    """A transcript entry OpenClaw wrote at ``second``, or without a time."""
    entry: dict[str, object] = {"type": "message", "message": {"role": role, **message}}
    return entry if second is None else {"timestamp": at(second), **entry}


def openclaw_usage(fresh: int, read: int, written: int, output: int) -> dict[str, object]:
    return {"input": fresh, "cacheRead": read, "cacheWrite": written, "output": output}


def test_openclaw_steps_keep_entry_times_and_each_call_its_usage_and_response(
    tmp_path: Path,
) -> None:
    text = [{"type": "text", "text": "done"}]
    openclaw_session(
        tmp_path,
        "session",
        [
            openclaw_entry(1, "user", content="Use the task MCP."),
            openclaw_entry(
                3,
                "assistant",
                content=[{"type": "toolCall", "id": "call-1", "name": "exec", "arguments": {}}],
                usage=openclaw_usage(3, 0, 1000, 20),
                responseId="resp-1",
            ),
            openclaw_entry(None, "toolResult", toolCallId="call-1", content=text),
            openclaw_entry(
                6,
                "assistant",
                content=text,
                usage=openclaw_usage(2, 1000, 5, 4),
                responseId="msg-2",
            ),
            # A message whose usage reports no tokens, and one OpenClaw wrote without a time
            # or usage.
            openclaw_entry(7, "assistant", content=text, usage=openclaw_usage(0, 0, 0, 0)),
            openclaw_entry(None, "assistant", content=text),
        ],
    )

    trajectory = OpenClawCliHarness().parse_trajectory(context(tmp_path, "openclaw"))

    assert [(step.source, step.start_time) for step in trajectory.root.steps] == [
        ("user", at(1)),
        ("agent", at(3)),
        ("agent", at(6)),
        ("agent", at(7)),
        ("agent", None),
    ]
    # Prompt tokens include cache reads and writes.
    assert [step.metrics for step in trajectory.root.steps] == [
        None,
        StepMetrics(
            input_tokens=1003, output_tokens=20, cache_read_tokens=0, cache_write_tokens=1000
        ),
        StepMetrics(
            input_tokens=1007, output_tokens=4, cache_read_tokens=1000, cache_write_tokens=5
        ),
        None,
        None,
    ]
    assert [step.event_ids or None for step in trajectory.root.steps] == [
        None,
        ["resp-1"],
        ["msg-2"],
        None,
        None,
    ]
    assert (
        trajectory.root.trajectory.final_metrics.total_input_tokens,
        trajectory.root.trajectory.final_metrics.total_cache_read_tokens,
    ) == (2010, 1000)
    assert trajectory.root.trajectory.extensions is None


@pytest.mark.parametrize(
    ("usage", "metrics"),
    [
        # A cache count OpenClaw leaves out or gives as null: none.
        (
            {"input": 3, "output": 20, "cacheRead": None},
            StepMetrics(input_tokens=3, output_tokens=20, cache_read_tokens=0),
        ),
        # A count that is missing or no count: reported.
        ({"input": 3, "cacheRead": 0, "cacheWrite": 0}, "invalid"),
        ({**openclaw_usage(3, 0, 0, 20), "cacheRead": "many"}, "invalid"),
        ("no usage record", "invalid"),
    ],
)
def test_openclaw_reads_a_call_s_usage_only_when_it_holds_its_counts(
    tmp_path: Path, usage: object, metrics: object
) -> None:
    reply = openclaw_entry(
        2, "assistant", content=[{"type": "text", "text": "done"}], usage=usage, responseId="r1"
    )
    openclaw_session(
        tmp_path,
        "session",
        [openclaw_entry(1, "user", content="Use the task MCP."), {**reply, "id": "entry-2"}],
    )

    trajectory = OpenClawCliHarness().parse_trajectory(context(tmp_path, "openclaw"))

    assert trajectory.root.steps[1].event_ids == ["entry-2", "r1"]
    if metrics == "invalid":
        assert trajectory.root.steps[1].metrics is None
        assert trajectory.root.trajectory.final_metrics is None
        assert trajectory.root.trajectory.extensions[ORBIT]["parse_issues"] == [
            {"reason": "invalid_token_usage", "session_id": "session", "entry_id": "entry-2"}
        ]
    else:
        assert trajectory.root.steps[1].metrics == metrics
        assert trajectory.root.trajectory.extensions is None


def test_openclaw_subagent_steps_keep_their_times_usage_and_responses(tmp_path: Path) -> None:
    run = openclaw_subagent_run(
        tmp_path,
        [
            openclaw_entry(1, "user", content="[Subagent Task] Write the marker."),
            openclaw_entry(
                2,
                "assistant",
                content=[{"type": "text", "text": "Wrote the marker."}],
                usage=openclaw_usage(20, 0, 0, 1),
                responseId="resp-child",
            ),
        ],
    )

    (subagent,) = OpenClawCliHarness().parse_trajectory(run).trajectories[1:]

    assert [step.start_time for step in subagent.steps] == [at(1), at(2)]
    assert subagent.steps[1].metrics == StepMetrics(
        input_tokens=20, output_tokens=1, cache_read_tokens=0
    )
    assert subagent.steps[1].event_ids == ["resp-child"]


@pytest.mark.parametrize(
    ("workdir", "expected"), [(None, "/home/agent"), ("/srv/project", "/srv/project")]
)
async def test_the_agent_starts_where_the_task_says(workdir, expected) -> None:
    class Launched(Exception):
        pass

    started: list[str] = []

    class RecordingSandbox(FakeSandbox):
        async def exec(self, argv, **kwargs):
            if "2>> " in " ".join(str(part) for part in argv):
                started.append(kwargs["cwd"])
                raise Launched
            return await super().exec(argv, **kwargs)

    with pytest.raises(Launched):
        await CodexCliHarness().launch(
            "Do it.", RecordingSandbox(), session(workdir=workdir), timeout_sec=60
        )
    assert started == [expected]


@pytest.mark.parametrize(
    "harness", [ClaudeCodeHarness(), CodexCliHarness(), GrokBuildHarness(), OpenClawCliHarness()]
)
async def test_instruction_file_carries_full_utf8_prompt(harness) -> None:
    class CompletingSandbox(FakeSandbox):
        async def exec(self, argv, **kwargs):
            if "2>> " in " ".join(str(part) for part in argv):
                root = kwargs["cwd"] + "/.orbit-harness/"
                requested = json.loads(self.files[root + "invocations.jsonl"].splitlines()[-1])[
                    "session_id"
                ]
                if harness.name == "claude-code":
                    event = {"type": "result", "session_id": requested, "result": "done"}
                elif harness.name == "codex-cli":
                    event = {"type": "thread.started", "thread_id": "thread-1"}
                elif harness.name == "grok-build":
                    event = {"type": "end", "sessionId": requested}
                else:
                    event = {
                        "meta": {"agentMeta": {"sessionId": requested}},
                        "payloads": [{"text": "done"}],
                    }
                self.native_stdout = json.dumps(event).encode() + b"\n"
                self.native_stderr = b"a separate warning\n"
            return await super().exec(argv, **kwargs)

    instruction = "多行任务\nPreserve 'quotes', $HOME, `substitution` and \u2603 exactly."
    sandbox = CompletingSandbox()
    await harness.launch(instruction, sandbox, session(), timeout_sec=60)
    prompt = "/home/agent/.orbit-harness/prompt.md"
    assert sandbox.files[prompt] == instruction.encode("utf-8")
    record = json.loads(sandbox.files["/home/agent/.orbit-harness/invocations.jsonl"])
    assert record["prompt"] == instruction
    assert all(instruction not in " ".join(argv) for argv in sandbox.commands)
    assert all(instruction not in env.values() for env in sandbox.environments)
    assert sandbox.files["/home/agent/.orbit-harness/stderr.log"] == b"a separate warning\n"
    assert b"warning" not in sandbox.files["/home/agent/.orbit-harness/stdout.log"]
    command = sandbox.commands[-1]
    # A non-login shell on Linux, like Git Bash on Windows.
    assert command[:2] == ["sh", "-c"]
    if isinstance(harness, GrokBuildHarness):
        assert f"--prompt-file {prompt}" in command[2]
    elif isinstance(harness, OpenClawCliHarness):
        assert f"--message-file {prompt}" in command[2]
    elif isinstance(harness, CodexCliHarness):
        # Followed by the end of the script that prunes its trace.
        assert re.search(rf"codex exec [^;]* - < {re.escape(prompt)}; ", command[2])
    else:
        assert command[2].split("; }")[0].endswith(f"< {prompt}")


async def test_empty_resume_cannot_reuse_previous_success() -> None:
    harness = CodexCliHarness()
    sandbox = FakeSandbox()
    sandbox.native_stdout = b'{"type":"thread.started","thread_id":"thread-1"}\n'
    first = await harness.launch("first", sandbox, session(), timeout_sec=60)
    assert first.continuation is not None
    sandbox.native_stdout = b""
    sandbox.files["/home/agent/.codex-orbit/sessions/rollout-x-thread-1.jsonl"] = b""
    with pytest.raises(NativeContinuationError, match="session ID"):
        await harness.resume("second", first.continuation, sandbox, session(), timeout_sec=60)
    assert sandbox.files["/home/agent/.orbit-harness/prompt.md"] == b"second"
    records = [
        json.loads(line)
        for line in sandbox.files["/home/agent/.orbit-harness/invocations.jsonl"].splitlines()
    ]
    assert records[1]["stdout_offset"] > 0


def test_invocation_boundaries_preserve_resumed_events_after_partial_json(tmp_path: Path) -> None:
    from orbit.run.harnesses.base import invocations, stdout_events

    partial = b'{"type":"unfinished"'
    resumed = b'{"type":"thread.started","thread_id":"resumed"}\n'
    native_path(tmp_path, STDOUT_PATH).write_bytes(partial + resumed + b'{"type":')
    native_path(tmp_path, f"{LOG_ROOT}/invocations.jsonl").write_text(
        json.dumps({"prompt": "first", "stdout_offset": 0})
        + "\n"
        + json.dumps({"prompt": "second", "stdout_offset": len(partial)})
        + "\n"
    )
    recorded = invocations(context(tmp_path, "codex"))
    assert [item.prompt for item in recorded] == ["first", "second"]
    turns, issues = stdout_events(recorded)
    assert turns == [[], [{"type": "thread.started", "thread_id": "resumed"}]]
    # Each cut-off line is reported against its own invocation.
    assert [issue["invocation"] for issue in issues] == [1, 2]


def test_json_lines_reports_non_objects_and_partial_lines() -> None:
    events, issues = json_lines('{"a": 1}\n[1]\n{"b"')
    assert events == [{"a": 1}]
    assert [issue["line"] for issue in issues] == [2, 3]


NATIVE_ID = "0b7c5f1e-6f39-4f0a-9d47-6a0f0c8f3a11"
SESSION_FILES = {
    "claude-code": f".claude-config/projects/project/{NATIVE_ID}.jsonl",
    "codex-cli": f".codex-orbit/sessions/2026/rollout-2026-{NATIVE_ID}.jsonl",
    "grok-build": f".grok-orbit/sessions/{NATIVE_ID}/updates.jsonl",
}


@pytest.mark.parametrize(
    ("harness", "stdout"),
    [
        (ClaudeCodeHarness(), {"type": "result", "session_id": NATIVE_ID, "result": "done"}),
        (CodexCliHarness(), {"type": "thread.started", "thread_id": NATIVE_ID}),
        (GrokBuildHarness(), {"type": "end", "sessionId": NATIVE_ID}),
        (OpenClawCliHarness(), {"meta": {"agentMeta": {"sessionId": NATIVE_ID}}, "payloads": []}),
    ],
    ids=["claude", "codex", "grok", "openclaw"],
)
async def test_resume_sends_new_input_or_an_explicit_continue_and_records_each_prompt(
    harness, stdout, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = FakeSandbox()
    sandbox.native_stdout = json.dumps(stdout).encode() + b"\n"
    if harness.name != "codex-cli":
        # The CLI would confirm the ID Orbit generated; the fake reports a fixed one.
        monkeypatch.setattr("uuid.uuid4", lambda: NATIVE_ID)
    first = await harness.launch("first", sandbox, session(), timeout_sec=60)
    assert first.continuation is not None
    if harness.name in SESSION_FILES:
        sandbox.files[f"/home/agent/{SESSION_FILES[harness.name]}"] = b"{}\n"
    await harness.resume("second", first.continuation, sandbox, session(), timeout_sec=60)
    await harness.resume(None, first.continuation, sandbox, session(), timeout_sec=60)
    if isinstance(harness, OpenClawCliHarness):
        # No file is one session's: before each resume, the store is asked for the session.
        asked = [argv for argv in sandbox.commands if argv[0] == guestd.AGENT_PYTHON["linux"]]
        assert [[*argv[:3], argv[4], *argv[6:]] for argv in asked] == 2 * [
            [guestd.AGENT_PYTHON["linux"], "-I", "-c", f"/home/agent/{OPENCLAW_STORE}", NATIVE_ID]
        ]
    records = [
        json.loads(line)
        for line in sandbox.files["/home/agent/.orbit-harness/invocations.jsonl"].splitlines()
    ]
    assert [record["prompt"] for record in records] == ["first", "second", CONTINUE_PROMPT]
    assert [record["session_id"] for record in records[1:]] == [NATIVE_ID, NATIVE_ID]
    assert sandbox.files["/home/agent/.orbit-harness/prompt.md"] == CONTINUE_PROMPT.encode()


@pytest.mark.parametrize("harness", [ClaudeCodeHarness(), CodexCliHarness(), GrokBuildHarness()])
def test_session_files_match_one_exact_native_id(harness) -> None:
    path = PurePosixPath(SESSION_FILES[harness.name])
    assert harness.is_session_file(path, NATIVE_ID)
    assert not harness.is_session_file(path, NATIVE_ID[1:])
    assert not harness.is_session_file(path, NATIVE_ID[:-1])
    assert all(declared != LOG_ROOT or harness.logs[0] == LOG_ROOT for declared in harness.logs)
    assert any(path.is_relative_to(declared) for declared in harness.logs[1:])


async def test_resume_requires_the_exact_native_session_in_the_sandbox() -> None:
    harness = CodexCliHarness()
    sandbox = FakeSandbox()
    sandbox.native_stdout = json.dumps({"type": "thread.started", "thread_id": NATIVE_ID}).encode()
    first = await harness.launch("first", sandbox, session(), timeout_sec=60)
    assert first.continuation is not None
    sandbox.files[f"/home/agent/.codex-orbit/sessions/rollout-{NATIVE_ID}.jsonl.bak"] = b""
    with pytest.raises(NativeContinuationError, match="absent"):
        await harness.resume("second", first.continuation, sandbox, session(), timeout_sec=60)


async def test_openclaw_resume_asks_its_store_for_the_exact_session(tmp_path: Path) -> None:
    """No file is one session's, so the store in the Sandbox answers, on the framework's Python."""
    openclaw_session(tmp_path, NATIVE_ID, [{"type": "message"}])

    class StoreSandbox(FakeSandbox):
        async def exec(self, argv, **kwargs):  # type: ignore[no-untyped-def]
            if argv[0] != guestd.AGENT_PYTHON["linux"]:
                return await super().exec(argv, **kwargs)
            self.commands.append(list(argv))
            store = tmp_path / PurePosixPath(argv[4]).relative_to("/home/agent")
            ran = subprocess.run(
                [sys.executable, *argv[1:4], str(store), *argv[5:]],
                capture_output=True,
                check=False,
            )
            return ExecResult(exit_code=ran.returncode)

    harness = OpenClawCliHarness()
    sandbox = StoreSandbox()
    assert not harness.is_session_file(PurePosixPath(OPENCLAW_STORE), NATIVE_ID)
    assert await harness._session_exists(sandbox, session(), NATIVE_ID)  # type: ignore[arg-type]
    assert not await harness._session_exists(sandbox, session(), NATIVE_ID[:-1])  # type: ignore[arg-type]
    argv = sandbox.commands[-1]
    assert argv[1:3] == ["-I", "-c"]
    assert (argv[4], argv[6:]) == (f"/home/agent/{OPENCLAW_STORE}", [NATIVE_ID[:-1]])


INSTALLED_BYTES = b"#!/bin/sh\necho 'fixture 2.0.0'\n"
INSTALLED_SHA256 = hashlib.sha256(INSTALLED_BYTES).hexdigest()


class ReleasedHarness(ClaudeCodeHarness):
    """Claude Code's adapter, distributed as a pinned release binary instead of npm."""

    release_assets: ClassVar[ReleaseAssets] = {
        (OperatingSystem.LINUX, "x86_64"): ReleaseAsset(
            "https://example.test/fixture-linux-x86_64", INSTALLED_SHA256
        ),
        (OperatingSystem.LINUX, "aarch64"): ReleaseAsset(
            "https://example.test/fixture-linux-aarch64", "b" * 64
        ),
    }


def test_release_identity_pins_the_whole_table_in_any_order() -> None:
    reordered = dict(reversed(list(ReleasedHarness.release_assets.items())))
    assert release_identity(reordered) == ReleasedHarness().integrity()
    assert ReleasedHarness().integrity().startswith("sha256:")
    changed = {
        **ReleasedHarness.release_assets,
        (OperatingSystem.LINUX, "aarch64"): ReleaseAsset(
            "https://example.test/fixture-linux-aarch64", "c" * 64
        ),
    }
    assert release_identity(changed) != ReleasedHarness().integrity()


def test_release_assets_must_be_https_and_hex_and_only_the_pinned_version_runs() -> None:
    with pytest.raises(ValueError, match="https"):
        ReleaseAsset("http://example.test/fixture", INSTALLED_SHA256)
    with pytest.raises(ValueError, match="hex"):
        ReleaseAsset("https://example.test/fixture", INSTALLED_SHA256.upper())
    assert ReleasedHarness(cli_version=ReleasedHarness.default_version).version()
    with pytest.raises(ConfigError, match="pins release digests"):
        ReleasedHarness(cli_version="0.0.1")


@pytest.mark.parametrize(
    ("output", "version", "named"),
    [
        ("2.1.227 (Claude Code)\n", "2.1.227", True),
        ("2.1.227 (Claude Code)\n", "2.1.22", False),
        ("Muse Code 1.4.13 (1.4.13-R6996.1)\n", "1.4.13-R6996.1", True),
        ("OpenHands CLI 1.16.0\nOpenHands SDK v1.21.0\n", "1.21.1", False),
        ("forge v2.14.0\n", "2.14.0", True),
        ("", "2.14.0", False),
    ],
)
def test_the_version_output_must_name_the_pinned_version_as_a_token(
    output: str, version: str, named: bool
) -> None:
    assert (reported_version(output, version) == version) is named


def test_an_archive_member_is_pinned_with_its_own_digest() -> None:
    with pytest.raises(ValueError, match="archive member"):
        ReleaseAsset("https://example.test/a.tar.gz", INSTALLED_SHA256, member="cli")
    with pytest.raises(ValueError, match="archive member"):
        ReleaseAsset("https://example.test/a.tar.gz", INSTALLED_SHA256, member_sha256="b" * 64)
    plain = {(OperatingSystem.LINUX, "x86_64"): ReleaseAsset("https://example.test/a", "a" * 64)}
    packed = {
        (OperatingSystem.LINUX, "x86_64"): ReleaseAsset(
            "https://example.test/a", "a" * 64, member="cli", member_sha256="b" * 64
        )
    }
    assert release_identity(plain) != release_identity(packed)


@pytest.mark.asyncio
async def test_a_run_its_limit_cuts_reports_the_session_it_left() -> None:
    """A session Orbit named, or one the CLI's stream named before the cut, so the turn can
    resume in it."""
    sandbox = FakeSandbox()
    sandbox.result = ExecResult(exit_code=None, timed_out=True)
    sandbox.native_stdout = b'{"type":"thread.started","thread_id":"thread-1"}\n{"type":'
    with pytest.raises(PhaseTimeoutError) as cut:
        await CodexCliHarness().launch("work", sandbox, session(), timeout_sec=60)
    assert cut.value.native_session_id == "thread-1"
    named = FakeSandbox()
    named.result = ExecResult(exit_code=None, timed_out=True)
    with pytest.raises(PhaseTimeoutError) as cut:
        await ClaudeCodeHarness().launch("work", named, session(), timeout_sec=60)
    record = json.loads(named.files["/home/agent/.orbit-harness/invocations.jsonl"].splitlines()[0])
    assert cut.value.native_session_id == record["session_id"] is not None


def test_openclaw_compaction_retains_native_entry_and_token_references(tmp_path: Path) -> None:
    from orbit.core.context_replay import active_context

    openclaw_session(
        tmp_path,
        "session",
        [
            {"id": "start", **openclaw_entry(1, "user", content="Use the task MCP.")},
            {
                "id": "kept",
                **openclaw_entry(
                    2, "assistant", content=[{"type": "text", "text": "answer"}], responseId="resp"
                ),
            },
            {
                "id": "summary",
                "type": "compaction",
                "firstKeptEntryId": "kept",
                "tokensBefore": 123,
                "summary": "summary",
            },
        ],
    )
    steps = OpenClawCliHarness().parse_trajectory(context(tmp_path, "openclaw")).root.steps
    assert [s.event_ids for s in steps] == [["start"], ["kept", "resp"], ["summary"]]
    assert steps[2].compaction.tokens_before == 123
    assert [s.step_id for s in active_context(steps)] == [3, 2]


def test_codex_reused_native_call_ids_preserve_separate_results(tmp_path: Path) -> None:
    write_jsonl(
        tmp_path / f"{CODEX_DAY}/rollout-x-session.jsonl",
        [
            timed(0, {"type": "session_meta", "payload": {"id": "session"}}),
            timed(1, codex_message("user", "Use the task MCP.")),
            codex_reasoning(2),
            codex_shell(3, "same"),
            codex_item(4, type="function_call_output", call_id="same", output="first"),
            codex_token_count(4, 1200, 0, 40, total=1200),
            codex_shell(5, "same"),
            codex_item(6, type="function_call_output", call_id="same", output="second"),
            codex_token_count(6, 1500, 1024, 20, total=2700),
        ],
    )
    steps = CodexCliHarness().parse_trajectory(context(tmp_path, "codex")).root.steps
    assert [a.output[0].text for s in steps for a in s.actions] == ["first", "second"]
    assert steps[1].content[0].reasoning.summarized is True


def test_grok_never_attaches_one_failure_to_two_uses_of_a_tool_id(tmp_path: Path) -> None:
    session = tmp_path / ".grok-orbit/sessions/session"
    call = {
        "type": "assistant",
        "tool_calls": [{"id": "same", "name": "list_dir", "arguments": "{}"}],
    }
    write_jsonl(
        session / "chat_history.jsonl",
        [
            GROK_PROMPT,
            call,
            {"type": "tool_result", "tool_call_id": "same", "content": "first"},
            call,
            {"type": "tool_result", "tool_call_id": "same", "content": "second"},
        ],
    )
    write_jsonl(
        session / "updates.jsonl",
        [
            {
                "params": {
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "same",
                        "status": "failed",
                    }
                }
            }
        ],
    )
    doc = GrokBuildHarness().parse_trajectory(context(tmp_path, "grok")).root
    assert [(a.output[0].text, a.errored) for s in doc.steps for a in s.actions] == [
        ("first", None),
        ("second", None),
    ]
    assert {"reason": "ambiguous_tool_status", "action_id": "same"} in doc.trajectory.extensions[
        ORBIT
    ]["parse_issues"]
