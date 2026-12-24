"""Strict Claude Code configuration and native argv translation."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from pathlib import Path

import pytest
from atif.v2 import StepMetrics

from orbit.core.errors import (
    AgentUnsupportedError,
    BudgetExceededError,
    ConfigError,
    HarnessLimitError,
    NativeContinuationError,
    TrajectoryReferenceError,
)
from orbit.core.harness import HarnessSession, TrajectoryParseContext
from orbit.core.sandbox import ExecResult, SandboxFile
from orbit.core.trajectory import (
    ORBIT,
    text_of,
)
from orbit.run.harnesses.base import STDOUT_PATH
from orbit.run.harnesses.builtin import NopHarness
from orbit.run.harnesses.claude_code import ClaudeCodeHarness
from orbit.run.recording import BlobStore

pytestmark = pytest.mark.unit


def test_unknown_setting_is_not_silently_ignored() -> None:
    with pytest.raises(ConfigError, match="max_truns"):
        ClaudeCodeHarness(settings={"max_truns": 10})
    with pytest.raises(ConfigError, match="fallback_model"):
        ClaudeCodeHarness(settings={"fallback_model": "other"})


def test_default_and_unlimited_omit_native_limit_flags() -> None:
    default = ClaudeCodeHarness(settings={"max_turns": "default"})
    unlimited = ClaudeCodeHarness(settings={"max_turns": "unlimited"})
    assert "--max-turns" not in default._flags(native_session())
    assert "--max-turns" not in unlimited._flags(native_session())


def test_concrete_settings_map_to_native_flags() -> None:
    harness = ClaudeCodeHarness(
        settings={
            "max_turns": 12,
            "permission_mode": "manual",
            "allowed_tools": ["Bash(git status:*)"],
            "disallowed_tools": ["WebFetch"],
            "append_system_prompt": "Use the task files.",
            "effort": "high",
        }
    )
    flags = harness._flags(native_session(provider_web_tools=True))
    assert "--max-turns 12" in flags
    assert "--permission-mode default" in flags
    assert "--allowedTools 'Bash(git status:*)'" in flags
    assert "--disallowedTools WebFetch --append-system-prompt" in flags
    assert "--append-system-prompt 'Use the task files.'" in flags
    assert "--effort high" in flags


def test_web_search_is_disallowed_unless_the_task_network_is_open() -> None:
    """WebSearch runs Anthropic's server tool, outside the Sandbox's network policy."""
    assert "--disallowedTools WebSearch" in ClaudeCodeHarness()._flags(native_session())
    assert "--disallowedTools" not in ClaudeCodeHarness()._flags(
        native_session(provider_web_tools=True)
    )
    harness = ClaudeCodeHarness(settings={"disallowed_tools": ["WebSearch", "WebFetch"]})
    assert harness._flags(native_session()).split().count("WebSearch") == 1


MODEL_LIMIT_VARIABLES = {
    "context_window": "CLAUDE_CODE_MAX_CONTEXT_TOKENS",
    "auto_compact_threshold": "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
    "max_output_tokens": "CLAUDE_CODE_MAX_OUTPUT_TOKENS",
}


def test_model_limits_reach_claude_code_as_its_own_variables() -> None:
    harness = ClaudeCodeHarness(
        settings={
            "context_window": 524288,
            "auto_compact_threshold": 426216,
            "max_output_tokens": 131072,
        }
    )
    env = harness._env(native_session())
    assert {name: env[name] for name in MODEL_LIMIT_VARIABLES.values()} == {
        "CLAUDE_CODE_MAX_CONTEXT_TOKENS": "524288",
        "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "426216",
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "131072",
    }
    # Unset, Claude Code keeps its own defaults.
    assert not MODEL_LIMIT_VARIABLES.values() & ClaudeCodeHarness()._env(native_session()).keys()


@pytest.mark.parametrize("setting", ["max_turns", *MODEL_LIMIT_VARIABLES])
@pytest.mark.parametrize("value", [0, -1, False, "1000"])
def test_invalid_limit_values_fail(setting: str, value: object) -> None:
    with pytest.raises(ConfigError):
        ClaudeCodeHarness(settings={setting: value})


def test_native_limits_are_classified_and_gateway_refusals_left_to_the_gateway() -> None:
    gateway = ClaudeCodeHarness().classify_failure(
        '{"type":"orbit_limit_reached","orbit":{"limit":"max_total_tokens","value":400000}}'
    )
    native = ClaudeCodeHarness(settings={"max_turns": 12}).classify_failure(
        "Error: reached max turns"
    )

    assert not isinstance(gateway, BudgetExceededError)
    assert isinstance(native, HarnessLimitError)
    assert native.layer == "harness"
    assert native.limit == "max_turns"
    structured = ClaudeCodeHarness(settings={"max_turns": 12}).classify_failure("error_max_turns")
    assert isinstance(structured, HarnessLimitError)


class FakeSandbox:
    """Claude as far as the base can see: it echoes its prompt and keeps its session file."""

    def __init__(self, sandbox_id: str = "sandbox") -> None:
        self.sandbox_id = sandbox_id
        self.commands: list[str] = []
        self.prompts: list[str] = []
        self.files: dict[str, bytes] = {}
        self.has_state = True
        self.environments: list[dict[str, str]] = []

    async def exec(self, argv, *, env=None, **kwargs):  # type: ignore[no-untyped-def]
        command = " ".join(str(part) for part in argv)
        self.commands.append(command)
        self.environments.append(env or {})
        if argv[-1] == 'printf %s "$PATH"':
            return ExecResult(exit_code=0, stdout="/usr/bin:/bin")
        if "2>> " not in command:
            for path in re.findall(r": > (\S+)", command):
                self.files[path] = b""
            return ExecResult(exit_code=0)
        prompt = self.files["/home/agent/.orbit-harness/prompt.md"].decode()
        self.prompts.append(prompt)
        match = re.search(r"--(?:session-id|resume) ([^ ]+)", command)
        assert match
        session_id = match.group(1).strip("'")
        self.files[f"/home/agent/.claude-config/projects/home/{session_id}.jsonl"] = b"{}\n"
        line = (
            json.dumps({"type": "result", "session_id": session_id, "result": prompt}).encode()
            + b"\n"
        )
        self.files["/home/agent/.orbit-harness/stdout.log"] += line
        return ExecResult(exit_code=0)

    async def read_file(self, path, *, offset=0, length=None):
        data = self.files[str(path)]
        return data[offset:] if length is None else data[offset : offset + length]

    async def write_file(self, path, data, **kwargs):
        self.files[str(path)] = data

    async def list_files(self, path):
        return tuple(
            SandboxFile(path=name, size=len(data))
            for name, data in sorted(self.files.items())
            if name.startswith(str(path) + "/") and (self.has_state or "/projects/" not in name)
        )


def native_session(**updates: object) -> HarnessSession:
    values = {
        "episode_id": "episode",
        "gateway_url": "http://gateway",
        "token": "token",
        "model": "claude-opus-4-8",
        "sandbox_id": "sandbox",
        "resources_digest": "sha256:" + "a" * 64,
        "home": "/home/agent",
    }
    values.update(updates)
    return HarnessSession(**values)


@pytest.mark.asyncio
async def test_subscription_relay_uses_episode_token() -> None:
    sandbox = FakeSandbox()
    current = native_session(authentication="subscription")

    await ClaudeCodeHarness().launch(  # type: ignore[arg-type]
        "test", sandbox, current, timeout_sec=10
    )

    launch_env = sandbox.environments[-1]
    assert launch_env["ANTHROPIC_AUTH_TOKEN"] == "token"
    assert launch_env["ANTHROPIC_BASE_URL"] == "http://gateway"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in launch_env
    assert "unset ANTHROPIC_API_KEY CLAUDE_CODE_USE_BEDROCK" in sandbox.commands[-1]


@pytest.mark.asyncio
async def test_native_resume_uses_exact_id_and_only_new_input() -> None:
    harness = ClaudeCodeHarness()
    sandbox = FakeSandbox()
    current = native_session()

    first = await harness.launch("first", sandbox, current, timeout_sec=10)  # type: ignore[arg-type]
    assert first.continuation is not None
    second = await harness.resume(
        "second",
        first.continuation,
        sandbox,  # type: ignore[arg-type]
        current,
        timeout_sec=10,
    )

    native_id = first.continuation.native_session_id
    assert any(f"--session-id {native_id}" in command for command in sandbox.commands)
    assert any(f"--resume {native_id}" in command for command in sandbox.commands)
    assert all("--continue" not in command for command in sandbox.commands)
    assert sandbox.prompts == ["first", "second"]
    assert second.continuation == first.continuation


@pytest.mark.asyncio
async def test_native_resume_follows_the_session_files_and_rejects_another_harness() -> None:
    harness = ClaudeCodeHarness()
    sandbox = FakeSandbox()
    current = native_session()
    first = await harness.launch("first", sandbox, current, timeout_sec=10)  # type: ignore[arg-type]
    assert first.continuation is not None

    # The session is files in the agent home: another episode, Sandbox or setting resumes it.
    moved = await ClaudeCodeHarness(settings={"effort": "high"}).resume(
        "next",
        first.continuation,
        sandbox,  # type: ignore[arg-type]
        native_session(episode_id="later", sandbox_id="other"),
        timeout_sec=10,
    )
    assert moved.continuation == first.continuation
    with pytest.raises(NativeContinuationError, match="belongs to codex-cli"):
        await harness.resume(
            "next",
            first.continuation.model_copy(update={"harness": "codex-cli"}),
            sandbox,  # type: ignore[arg-type]
            current,
            timeout_sec=10,
        )
    sandbox.has_state = False
    with pytest.raises(NativeContinuationError, match="absent"):
        await harness.resume(
            "next",
            first.continuation,
            sandbox,  # type: ignore[arg-type]
            current,
            timeout_sec=10,
        )


@pytest.mark.asyncio
async def test_unsupported_native_resume_is_explicit() -> None:
    harness = ClaudeCodeHarness()
    first = await harness.launch(
        "first",
        FakeSandbox(),  # type: ignore[arg-type]
        native_session(),
        timeout_sec=10,
    )
    assert first.continuation is not None
    with pytest.raises(AgentUnsupportedError):
        await NopHarness().resume(
            "next",
            first.continuation,
            FakeSandbox(),  # type: ignore[arg-type]
            native_session(),
            timeout_sec=10,
        )


def stdout_log(tmp_path: Path) -> Path:
    path = tmp_path / STDOUT_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def parse_context(tmp_path: Path) -> TrajectoryParseContext:
    return TrajectoryParseContext(
        episode_id="episode",
        trajectory_id="trajectory",
        instruction="Do the task.",
        logs_dir=tmp_path,
        model="claude-opus-4-8",
        agent_version="2.1.220",
        blobs=BlobStore(tmp_path),
    )


def test_stream_json_parser_preserves_atif_tool_grouping_and_parse_issues(
    tmp_path: Path,
) -> None:
    transcript = stdout_log(tmp_path)
    transcript.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "content": [
                                {"type": "text", "text": "working"},
                                {
                                    "type": "tool_use",
                                    "id": "tool-bash-1",
                                    "name": "Bash",
                                    "input": {"command": "printf '%s' hello"},
                                },
                                {
                                    "type": "tool_use",
                                    "id": "tool-mcp-1",
                                    "name": "mcp__docs__search",
                                    "input": {"query": "Orbit"},
                                },
                                {
                                    "type": "tool_use",
                                    "id": "tool-mcp-2",
                                    "name": "mcp__cua-desktop__click",
                                    "input": {"coordinate": [500, 500]},
                                },
                            ]
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "message": {
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "tool-bash-1",
                                    "content": "hello",
                                },
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "tool-mcp-1",
                                    "content": '{"matches": 3}',
                                },
                            ]
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "message": {
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "tool-mcp-2",
                                    "content": "clicked",
                                }
                            ]
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "result",
                        "session_id": "session-1",
                        "result": "done",
                    }
                ),
                '{"type":"assistant"',
            ]
        )
        + "\n"
    )
    harness = ClaudeCodeHarness()

    first = harness.parse_trajectory(parse_context(tmp_path))
    second = harness.parse_trajectory(parse_context(tmp_path))

    assert first == second
    agent = first.root.steps[1]
    assert [call.name for call in agent.actions] == [
        "Bash",
        "mcp__docs__search",
        "mcp__cua-desktop__click",
    ]
    assert [result.action_id for result in agent.actions] == [
        "tool-bash-1",
        "tool-mcp-1",
        "tool-mcp-2",
    ]
    cua = agent.actions[2]
    assert (cua.canonical.mcp.server_name, cua.canonical.mcp.tool_name) == ("cua-desktop", "click")
    assert cua.canonical.extension.data["type"] == "click"
    assert first.root.session_id == "session-1"
    assert first.root.trajectory.extensions[ORBIT]["parse_issues"][0]["reason"] == "malformed_json"


def test_stream_json_parser_keeps_missing_result_absent(tmp_path: Path) -> None:
    stdout_log(tmp_path).write_text(
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "missing-result",
                            "name": "mcp__docs__search",
                            "input": {"query": "Orbit"},
                        }
                    ]
                },
            }
        )
        + "\n"
    )

    trajectory = ClaudeCodeHarness().parse_trajectory(parse_context(tmp_path))
    assert trajectory.root.steps[1].actions[0].action_id == "missing-result"
    assert not trajectory.root.steps[1].actions[0].output


def test_stream_json_parser_rejects_orphan_results(tmp_path: Path) -> None:
    stdout_log(tmp_path).write_text(
        json.dumps(
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "unknown-result",
                            "content": "orphan",
                        }
                    ]
                },
            }
        )
        + "\n"
    )
    with pytest.raises(TrajectoryReferenceError, match="unknown calls"):
        ClaudeCodeHarness().parse_trajectory(parse_context(tmp_path))


def test_stream_json_parser_externalizes_document_and_binary_results(
    tmp_path: Path,
) -> None:
    document = base64.b64encode(b"%PDF-demo").decode()
    binary = base64.b64encode(b"\x00\x01\x02").decode()
    stdout_log(tmp_path).write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "content": [
                                {
                                    "type": "tool_use",
                                    "id": "attachments",
                                    "name": "mcp__files__read",
                                    "input": {},
                                }
                            ]
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "message": {
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "attachments",
                                    "content": [
                                        {
                                            "type": "document",
                                            "source": {
                                                "media_type": "application/pdf",
                                                "data": document,
                                            },
                                        },
                                        {
                                            "type": "resource",
                                            "resource": {
                                                "mimeType": "application/octet-stream",
                                                "blob": binary,
                                            },
                                        },
                                    ],
                                }
                            ]
                        },
                    }
                ),
            ]
        )
        + "\n"
    )

    parsed = ClaudeCodeHarness().parse_trajectory(parse_context(tmp_path))
    result = parsed.root.steps[1].actions[0]
    refs = result.extensions[ORBIT]["attachments"]
    assert [ref["media_type"] for ref in refs] == [
        "application/pdf",
        "application/octet-stream",
    ]
    assert all((tmp_path / ref["path"]).is_file() for ref in refs)
    assert document not in parsed.model_dump_json()
    assert binary not in parsed.model_dump_json()


def test_native_root_and_linked_child_are_collected_without_duplicate_stream_messages(
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    native_root = tmp_path / ".claude-config/projects/project"
    native_root.mkdir(parents=True)
    root_events = [
        {
            "type": "assistant",
            "sessionId": "root",
            "message": {
                "id": "root-message",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "delegate",
                        "name": "Task",
                        "input": {"prompt": "child task"},
                    }
                ],
            },
        },
        {
            "type": "user",
            "sessionId": "root",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "delegate", "content": "child done"}
                ],
            },
        },
    ]
    serialized = "".join(json.dumps(event) + "\n" for event in root_events)
    (native_root / "root.jsonl").write_text(serialized)
    stdout_log(tmp_path).write_text(serialized)
    (native_root / "unrelated.jsonl").write_text(
        json.dumps({"type": "assistant", "message": {"content": "ignore me"}})
    )
    children = native_root / "root/subagents"
    children.mkdir(parents=True)
    (children / "agent-child.jsonl").write_text(
        json.dumps(
            {
                "type": "assistant",
                "sessionId": "child-session",
                "isSidechain": True,
                "agentId": "child",
                "message": {
                    "id": "child-message",
                    "content": [{"type": "text", "text": "child done"}],
                },
            }
        )
        + "\n"
    )
    (children / "agent-child.meta.json").write_text(json.dumps({"toolUseId": "delegate"}))
    trajectory = ClaudeCodeHarness().parse_trajectory(
        replace(parse_context(tmp_path), session_id="root")
    )
    calls = [call for step in trajectory.root.steps for call in step.actions]
    assert [call.action_id for call in calls] == ["delegate"]
    assert len(trajectory.children_of(trajectory.root.trajectory_id)) == 1
    assert text_of(trajectory.trajectories[1].steps[-1]) == "child done"
    assert "ignore me" not in trajectory.model_dump_json()


@pytest.mark.parametrize("native", [True, False])
def test_stdout_subagent_events_belong_to_the_subagent(tmp_path: Path, native: bool) -> None:
    """Stream-json marks a subagent's messages with ``parent_tool_use_id`` only."""
    from dataclasses import replace

    delegate = {
        "id": "root-message",
        "content": [
            {"type": "tool_use", "id": "delegate", "name": "Task", "input": {"prompt": "child"}}
        ],
    }
    delegated = {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "delegate", "content": "child done"}],
    }
    child_call = {
        "id": "child-message",
        "content": [{"type": "tool_use", "id": "child-call", "name": "Bash", "input": {}}],
    }
    child_result = {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "child-call", "content": "a b"}],
    }
    if native:
        project = tmp_path / ".claude-config/projects/project"
        (project / "root/subagents").mkdir(parents=True)
        (project / "root.jsonl").write_text(
            "".join(
                json.dumps({"type": kind, "sessionId": "root", "message": message}) + "\n"
                for kind, message in (
                    ("user", {"role": "user", "content": "Do the task."}),
                    ("assistant", delegate),
                    ("user", delegated),
                )
            )
        )
        (project / "root/subagents/agent-child.jsonl").write_text(
            "".join(
                json.dumps(
                    {
                        "type": kind,
                        "sessionId": "root",
                        "isSidechain": True,
                        "agentId": "child",
                        "message": message,
                    }
                )
                + "\n"
                for kind, message in (("assistant", child_call), ("user", child_result))
            )
        )
        (project / "root/subagents/agent-child.meta.json").write_text(
            json.dumps({"toolUseId": "delegate"})
        )
    stdout_log(tmp_path).write_text(
        "".join(
            json.dumps({"session_id": "root", "parent_tool_use_id": parent, **event}) + "\n"
            for parent, event in (
                (None, {"type": "system", "subtype": "init"}),
                (None, {"type": "assistant", "message": delegate}),
                ("delegate", {"type": "assistant", "message": child_call}),
                ("delegate", {"type": "user", "message": child_result}),
                (None, {"type": "user", "message": delegated}),
                (None, {"type": "result", "result": "done"}),
            )
        )
    )
    trajectory = ClaudeCodeHarness().parse_trajectory(
        replace(parse_context(tmp_path), session_id="root")
    )

    def calls(document) -> list[str]:  # type: ignore[no-untyped-def]
        return [call.action_id for step in document.steps for call in step.actions]

    assert calls(trajectory.root) == ["delegate"]
    assert text_of(trajectory.root.steps[0]) == "Do the task."
    assert [calls(child) for child in trajectory.children_of(trajectory.root.trajectory_id)] == [
        ["child-call"]
    ]


@pytest.mark.parametrize("native", [True, False])
def test_tool_result_is_what_the_model_saw(tmp_path: Path, native: bool) -> None:
    """Claude Code's client-side result copy never replaces the model-visible result."""
    from dataclasses import replace

    call = {
        "id": "call-message",
        "content": [
            {
                "type": "tool_use",
                "id": "mcp-call",
                "name": "mcp__task-proof__derive_fragment",
                "input": {"nonce": "N"},
            }
        ],
    }
    visible = '{"fragment":"F"}'
    result = {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "mcp-call", "content": visible}],
    }
    if native:
        project = tmp_path / ".claude-config/projects/project"
        project.mkdir(parents=True)
        (project / "root.jsonl").write_text(
            "".join(
                json.dumps({"sessionId": "root", **event}) + "\n"
                for event in (
                    {"type": "user", "message": {"role": "user", "content": "Do the task."}},
                    {"type": "assistant", "message": call},
                    {
                        "type": "user",
                        "message": result,
                        "toolUseResult": visible,
                        "mcpMeta": {"structuredContent": {"fragment": "F"}},
                    },
                )
            )
        )
    stdout_log(tmp_path).write_text(
        "".join(
            json.dumps({"session_id": "root", "parent_tool_use_id": None, **event}) + "\n"
            for event in (
                {"type": "assistant", "message": call},
                {
                    "type": "user",
                    "message": result,
                    "tool_use_result": {
                        "content": visible,
                        "structuredContent": {"fragment": "F"},
                    },
                },
                {"type": "result", "result": "done"},
            )
        )
    )
    trajectory = ClaudeCodeHarness().parse_trajectory(
        replace(parse_context(tmp_path), session_id="root")
    )

    [observation] = [step.actions for step in trajectory.root.steps if step.actions]
    assert [item.output[0].text for item in observation] == [visible]


#: The native log of the one subagent of session ``parent-1``, without its suffix.
CHILD_LOG = ".claude-config/projects/project/parent-1/subagents/agent-child-1"


def delegated_run(
    tmp_path: Path, *, child_tool: str = "Bash", child_output: str | list[dict[str, object]] = ""
) -> TrajectoryParseContext:
    """Session ``parent-1``, whose ``Agent`` call ``spawn-1`` ran one subagent.

    Only the subagent's ``.meta.json`` names that call, and stdout stops at its last call.
    """
    from dataclasses import replace

    spawn = {
        "id": "parent-message",
        "content": [
            {
                "type": "tool_use",
                "id": "spawn-1",
                "name": "Agent",
                "input": {"prompt": "Write the marker."},
            }
        ],
    }
    spawned = {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "spawn-1", "content": "DONE"}],
    }
    child_call = {
        "id": "child-message-1",
        "content": [{"type": "tool_use", "id": "child-call", "name": child_tool, "input": {}}],
    }
    child_result = {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "child-call", "content": child_output}],
    }
    child_reply = {"id": "child-message-2", "content": [{"type": "text", "text": "DONE"}]}

    def native(*events: tuple[str, dict[str, object]]) -> str:
        return "".join(
            json.dumps({"type": kind, "sessionId": "parent-1", "message": message}) + "\n"
            for kind, message in events
        )

    project = tmp_path / ".claude-config/projects/project"
    (project / "parent-1/subagents").mkdir(parents=True)
    (project / "parent-1.jsonl").write_text(
        native(
            ("user", {"role": "user", "content": "Do the task."}),
            ("assistant", spawn),
            ("user", spawned),
        )
    )
    (tmp_path / f"{CHILD_LOG}.jsonl").write_text(
        native(
            ("user", {"role": "user", "content": "Write the marker."}),
            ("assistant", child_call),
            ("user", child_result),
            ("assistant", child_reply),
        )
    )
    (tmp_path / f"{CHILD_LOG}.meta.json").write_text(json.dumps({"toolUseId": "spawn-1"}))
    stdout_log(tmp_path).write_text(
        "".join(
            json.dumps(event) + "\n"
            for event in (
                {"type": "assistant", "message": spawn},
                {"type": "assistant", "parent_tool_use_id": "spawn-1", "message": child_call},
                {"type": "user", "parent_tool_use_id": "spawn-1", "message": child_result},
                {"type": "user", "message": spawned},
                {"type": "result", "result": "Delegated.", "total_cost_usd": 0.01},
            )
        )
    )
    return replace(parse_context(tmp_path), session_id="parent-1")


def mcp_resource(name: str, mime: str, data: bytes) -> dict[str, object]:
    """Reproduce a resource from the local FastMCP tools/call responses."""
    blob = base64.b64encode(data).decode()
    return {
        "type": "resource",
        "resource": {"uri": f"demo://reports/{name}", "mimeType": mime, "blob": blob},
    }


def load_child_result(
    ctx: TrajectoryParseContext, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[str], str | None]:
    from orbit_verify import load_trajectory

    path = ctx.logs_dir / "trajectory.jsonl"
    parsed = ClaudeCodeHarness().parse_trajectory(ctx)
    path.write_bytes(parsed.to_jsonl())
    monkeypatch.setenv("ORBIT_TRAJECTORY_PATH", str(path))
    loaded = load_trajectory()
    assert loaded is not None
    [child] = loaded.document["trajectories"][1:]
    [result] = child["steps"][1]["actions"]
    child_orbit = child["trajectory"].get("extensions", {}).get(ORBIT, {})
    assert child_orbit.get("incomplete_reason") == loaded.incomplete
    return [part["text"] for part in result["output"]], loaded.incomplete


def test_mcp_json_preserves_quoted_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    report = b'{"status":"ready"}'
    path = f"blobs/text/sha256-{hashlib.sha256(report).hexdigest()}.json"
    quote = f"Quoted: [large text retained at {path}]"
    content = [mcp_resource("status", "application/json", report), {"type": "text", "text": quote}]
    ctx = delegated_run(tmp_path, child_tool="mcp__demo__get_report", child_output=content)

    texts, reason = load_child_result(ctx, monkeypatch)
    assert f"[application/json retained at {path}]" in (tmp_path / "trajectory.jsonl").read_text()
    assert texts == [report.decode(), quote]
    assert reason is None


@pytest.mark.parametrize("previous_reason", [None, "collection_failed"])
def test_unsupported_mcp_text_omits_only_that_resource(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, previous_reason: str | None
) -> None:
    from dataclasses import replace

    log = "step passed\n" * 1500
    content = [
        {"type": "text", "text": log},
        mcp_resource("utf16", "text/plain; charset=utf-16le", "OK".encode("utf-16le")),
        mcp_resource("invalid", "application/json", b"\xff"),
        mcp_resource("utf8", 'text/plain; Charset="UTF-8"', "après".encode()),
    ]
    ctx = delegated_run(tmp_path, child_tool="mcp__demo__get_mixed", child_output=content)
    ctx = replace(ctx, incomplete=previous_reason is not None, incomplete_reason=previous_reason)

    texts, reason = load_child_result(ctx, monkeypatch)
    assert reason == (previous_reason or "unresolved_text_blob")
    assert texts == [
        log,
        "[text/plain; charset=utf-16le omitted: unsupported text encoding]",
        "[application/json omitted: unsupported text encoding]",
        "après",
    ]
    stored = {p.read_bytes() for p in (tmp_path / "blobs/text").iterdir()}
    assert stored == {log.encode(), "après".encode()}


def test_native_subagent_is_linked_through_its_meta_file(tmp_path: Path) -> None:
    """Claude Code names the spawning call in ``agent-<id>.meta.json``, not on the events."""
    trajectory = ClaudeCodeHarness().parse_trajectory(delegated_run(tmp_path))
    (subagent,) = trajectory.children_of(trajectory.root.trajectory_id)
    refs = {
        result.action_id: [result.canonical.subagent.trajectory_id]
        for step in trajectory.root.steps
        for result in step.actions
        if result.canonical and result.canonical.subagent
    }

    assert subagent.trajectory_id == "trajectory-subagent-child-1"
    assert refs == {"spawn-1": [subagent.trajectory_id]}
    first, write, final = subagent.steps
    assert (first.source, text_of(first)) == ("user", "Write the marker.")
    assert [call.name for call in write.actions] == ["Bash"]
    # Only the native record has the child's reply; stdout stops at its last call.
    assert text_of(final) == "DONE"
    assert "parse_issues" not in (trajectory.root.trajectory.extensions or {}).get(ORBIT, {})
    # The native result reports a price; Orbit reports tokens only.
    assert "cost" not in trajectory.to_jsonl().decode()


def test_native_subagent_without_its_meta_file_stays_reported(tmp_path: Path) -> None:
    parse = delegated_run(tmp_path)
    (tmp_path / f"{CHILD_LOG}.meta.json").unlink()

    trajectory = ClaudeCodeHarness().parse_trajectory(parse)

    assert trajectory.root.trajectory.extensions[ORBIT]["parse_issues"] == [
        {"reason": "unlinked_subagent", "source": f"{CHILD_LOG}.jsonl"}
    ]


def test_resumed_turns_stay_in_order_without_a_repeated_final_answer(tmp_path: Path) -> None:
    from dataclasses import replace

    def assistant(message_id: str, text: str) -> dict[str, object]:
        return {
            "type": "assistant",
            "sessionId": "root",
            "message": {"id": message_id, "content": [{"type": "text", "text": text}]},
        }

    def user(text: str) -> dict[str, object]:
        return {"type": "user", "sessionId": "root", "message": {"role": "user", "content": text}}

    native = tmp_path / ".claude-config/projects/project/root.jsonl"
    native.parent.mkdir(parents=True)
    native.write_text(
        "".join(
            json.dumps(event) + "\n"
            for event in (
                user("first"),
                assistant("a", "ONE"),
                user("second"),
                assistant("b", "TWO"),
            )
        )
    )
    segments = [
        [
            {"type": "system", "subtype": "init", "session_id": "root"},
            assistant("a", "ONE"),
            {"type": "result", "session_id": "root", "result": "ONE"},
        ],
        [
            {"type": "system", "subtype": "init", "session_id": "root"},
            assistant("b", "TWO"),
            {"type": "result", "session_id": "root", "result": "TWO"},
        ],
    ]
    stdout = [
        "".join(json.dumps(event) + "\n" for event in segment).encode() for segment in segments
    ]
    stdout_log(tmp_path).write_bytes(b"".join(stdout))
    (tmp_path / ".orbit-harness/invocations.jsonl").write_text(
        json.dumps({"prompt": "first", "session_id": "root", "stdout_offset": 0})
        + "\n"
        + json.dumps({"prompt": "second", "session_id": "root", "stdout_offset": len(stdout[0])})
        + "\n"
    )
    trajectory = ClaudeCodeHarness().parse_trajectory(
        replace(parse_context(tmp_path), session_id="root")
    )
    assert [(step.source, text_of(step)) for step in trajectory.root.steps] == [
        ("user", "first"),
        ("agent", "ONE"),
        ("user", "second"),
        ("agent", "TWO"),
    ]


def test_a_compacted_session_keeps_each_record_once(tmp_path: Path) -> None:
    from dataclasses import replace

    def record(uuid: str, kind: str, content: object, **extra: object) -> dict[str, object]:
        message: dict[str, object] = {"role": kind, "content": content}
        if kind == "assistant":
            message["id"] = f"msg-{uuid}"
        return {"type": kind, "uuid": uuid, "sessionId": "root", "message": message, **extra}

    def call(call_id: str) -> list[dict[str, object]]:
        return [{"type": "tool_use", "id": call_id, "name": "Bash", "input": {"command": "ls"}}]

    def result(call_id: str) -> list[dict[str, object]]:
        return [{"type": "tool_result", "tool_use_id": call_id, "content": f"out {call_id}"}]

    before = [
        record("u1", "user", "Do the task."),
        record("a1", "assistant", call("call-1")),
        record("r1", "user", result("call-1")),
        record("a2", "assistant", call("call-2")),
        record("r2", "user", result("call-2")),
    ]
    compaction = [
        {
            "type": "system",
            "subtype": "compact_boundary",
            "uuid": "boundary",
            "sessionId": "root",
            "content": "Conversation compacted",
            "compactMetadata": {"trigger": "auto"},
        },
        record("summary", "user", "Summary of the work so far.", isCompactSummary=True),
    ]
    after = [
        record("a3", "assistant", call("call-3")),
        record("r3", "user", result("call-3")),
        record("a4", "assistant", [{"type": "text", "text": "Done."}]),
    ]
    # Compaction writes the turn it kept, the last call and its result, a second time.
    events = [*before, *compaction, *before[3:], *after]
    native = tmp_path / ".claude-config/projects/project/root.jsonl"
    native.parent.mkdir(parents=True)
    native.write_text("".join(json.dumps(event) + "\n" for event in events))
    stdout_log(tmp_path).write_text(
        json.dumps(after[-1])
        + "\n"
        + json.dumps({"type": "result", "session_id": "root", "result": "Done."})
        + "\n"
    )

    trajectory = ClaudeCodeHarness().parse_trajectory(
        replace(parse_context(tmp_path), session_id="root")
    )

    (boundary,) = [step.compaction for step in trajectory.root.steps if step.compaction]
    assert (boundary.boundary, boundary.step_id_start, boundary.step_id_end) == ("replace", 1, 2)
    assert trajectory.root.trajectory.extensions is None
    assert [
        (step.source, text_of(step), [call.action_id for call in step.actions])
        for step in trajectory.root.steps
    ] == [
        ("user", "Do the task.", []),
        ("agent", "", ["call-1"]),
        ("agent", "", ["call-2"]),
        ("system", "Summary of the work so far.", []),
        ("agent", "", ["call-3"]),
        ("agent", "Done.", []),
    ]
    assert [result.output[0].text for step in trajectory.root.steps for result in step.actions] == [
        "out call-1",
        "out call-2",
        "out call-3",
    ]


def test_without_a_native_session_each_turn_starts_with_its_recorded_prompt(
    tmp_path: Path,
) -> None:
    first = json.dumps({"type": "result", "session_id": "root", "result": "ONE"}) + "\n"
    second = json.dumps({"type": "result", "session_id": "root", "result": "TWO"}) + "\n"
    stdout_log(tmp_path).write_text(first + second)
    (tmp_path / ".orbit-harness/invocations.jsonl").write_text(
        json.dumps({"prompt": "first", "stdout_offset": 0})
        + "\n"
        + json.dumps({"prompt": "second", "stdout_offset": len(first)})
        + "\n"
    )
    trajectory = ClaudeCodeHarness().parse_trajectory(parse_context(tmp_path))
    assert [(step.source, text_of(step)) for step in trajectory.root.steps] == [
        ("user", "first"),
        ("agent", "ONE"),
        ("user", "second"),
        ("agent", "TWO"),
    ]
    assert trajectory.root.trajectory.extensions[ORBIT]["parse_issues"] == [
        {"reason": "native_session_unavailable", "session_id": "root"}
    ]


def claude_usage(fresh: int, written: int, read: int, output: int) -> dict[str, int]:
    return {
        "input_tokens": fresh,
        "cache_creation_input_tokens": written,
        "cache_read_input_tokens": read,
        "output_tokens": output,
    }


def claude_assistant(
    second: int, message_id: str, part: dict[str, object], usage: object = None
) -> dict[str, object]:
    """One content block of response ``message_id``, as Claude Code records each on a line."""
    message: dict[str, object] = {"id": message_id, "content": [part]}
    if usage is not None:
        message["usage"] = usage
    return {
        "type": "assistant",
        "sessionId": "root",
        "timestamp": f"2026-10-26T00:00:{second:02d}.000Z",
        "message": message,
    }


@pytest.mark.parametrize("native", [True, False])
def test_steps_keep_native_times_and_each_model_call_its_usage_once(
    tmp_path: Path, native: bool
) -> None:
    from dataclasses import replace

    full = claude_usage(2, 300, 1000, 40)
    call = {"type": "tool_use", "id": "call-1", "name": "Bash", "input": {}}
    result = {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "call-1", "content": "a.txt"}],
    }
    events = [
        {
            "type": "user",
            "sessionId": "root",
            "timestamp": "2026-10-26T00:00:00.000Z",
            "message": {"role": "user", "content": "Do the task."},
        },
        # Every block of a response repeats its full usage; only the first step takes it.
        claude_assistant(1, "msg_one", {"type": "thinking", "thinking": "Look."}, full),
        claude_assistant(2, "msg_one", call, full),
        {"type": "user", "sessionId": "root", "message": result},
        # A cache count the usage leaves out or gives as null is zero.
        claude_assistant(
            3,
            "msg_two",
            {"type": "text", "text": "a"},
            {"input_tokens": 9, "cache_read_input_tokens": None, "output_tokens": 3},
        ),
        claude_assistant(4, "msg_bad", {"type": "text", "text": "b"}, {"output_tokens": 3}),
        # A line that names no zone, or no time, is untimed; usage with no tokens, as on a
        # message Claude Code writes itself, is none.
        {
            **claude_assistant(
                0, "msg_zero", {"type": "text", "text": "c"}, claude_usage(0, 0, 0, 0)
            ),
            "timestamp": "2026-10-26T00:00:05",
        },
        {**claude_assistant(0, "msg_none", {"type": "text", "text": "d"}), "timestamp": "late"},
    ]
    if native:
        project = tmp_path / ".claude-config/projects/project"
        project.mkdir(parents=True)
        (project / "root.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    # Stdout counts a response's output tokens only as far as each block.
    partial = claude_usage(2, 300, 1000, 1)
    stdout_log(tmp_path).write_text(
        "".join(
            json.dumps({"session_id": "root", **event}) + "\n"
            for event in (
                claude_assistant(1, "msg_one", {"type": "thinking", "thinking": "Look."}, partial),
                claude_assistant(2, "msg_one", call, partial),
                {"type": "user", "message": result},
            )
        )
    )

    trajectory = ClaudeCodeHarness().parse_trajectory(
        replace(parse_context(tmp_path), session_id="root")
    )

    agent = [step for step in trajectory.root.steps if step.source == "agent"]
    if not native:
        assert [step.start_time for step in agent] == [
            "2026-10-26T00:00:01.000Z",
        ]
        assert all(step.metrics is None for step in agent)
        return
    assert [step.start_time for step in trajectory.root.steps] == [
        *(f"2026-10-26T00:00:{second:02d}.000Z" for second in (0, 1, 3, 4)),
        None,
        None,
    ]
    assert [step.event_ids for step in agent] == [
        ["msg_one"],
        ["msg_two"],
        ["msg_bad"],
        ["msg_zero"],
        ["msg_none"],
    ]
    # Input counts the cache writes and reads, as the Gateway does.
    assert [step.metrics for step in agent] == [
        StepMetrics(
            input_tokens=1302, output_tokens=40, cache_read_tokens=1000, cache_write_tokens=300
        ),
        StepMetrics(input_tokens=9, output_tokens=3, cache_read_tokens=0),
        None,
        None,
        None,
    ]
    assert trajectory.root.trajectory.extensions[ORBIT]["parse_issues"] == [
        {"reason": "invalid_token_usage", "message_id": "msg_bad"}
    ]


def test_a_subagent_step_carries_its_own_model_call_usage(tmp_path: Path) -> None:
    parse = delegated_run(tmp_path)
    child = tmp_path / f"{CHILD_LOG}.jsonl"
    events = [json.loads(line) for line in child.read_text().splitlines()]
    events[1]["message"]["usage"] = claude_usage(5, 0, 0, 7)
    child.write_text("".join(json.dumps(event) + "\n" for event in events))

    (subagent,) = ClaudeCodeHarness().parse_trajectory(parse).trajectories[1:]

    assert [step.metrics for step in subagent.steps] == [
        None,
        StepMetrics(input_tokens=5, output_tokens=7, cache_read_tokens=0),
        None,
    ]
