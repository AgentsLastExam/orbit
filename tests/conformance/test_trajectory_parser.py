"""Claude native evidence maps deterministically to the shared ATIF contract."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from orbit.core.errors import TrajectoryReferenceError
from orbit.core.harness import TrajectoryParseContext
from orbit.core.trajectory import ORBIT, text_of
from orbit.run.harnesses.base import STDOUT_PATH
from orbit.run.harnesses.claude_code import ClaudeCodeHarness
from orbit.run.recording import BlobStore

pytestmark = pytest.mark.unit


def parse(tmp_path: Path, events: list[dict], *, incomplete: bool = False):
    (tmp_path / STDOUT_PATH).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / STDOUT_PATH).write_text(
        "".join(json.dumps(event) + "\n" for event in events)
        + ('{"type":"assistant"\n' if incomplete else "")
    )
    return ClaudeCodeHarness().parse_trajectory(
        TrajectoryParseContext(
            episode_id="episode",
            trajectory_id="trajectory",
            instruction="Complete instruction.",
            logs_dir=tmp_path,
            model="model",
            agent_version="1",
            blobs=BlobStore(tmp_path),
            incomplete=incomplete,
            incomplete_reason="agent_interrupted" if incomplete else None,
        )
    )


def test_system_instruction_native_order_tool_grouping_and_subagent_refs(
    tmp_path: Path,
) -> None:
    trajectory = parse(
        tmp_path,
        [
            {"type": "system", "timestamp": "2026-07-29T00:00:00Z", "message": "system"},
            {
                "type": "user",
                "timestamp": "2026-07-29T00:00:01Z",
                "message": {"content": "Complete instruction."},
            },
            {
                "type": "assistant",
                "timestamp": "2026-07-29T00:00:02Z",
                "message": {
                    "id": "msg-root",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "delegate-1",
                            "name": "Task",
                            "input": {"prompt": "Investigate"},
                        }
                    ],
                },
            },
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "delegate-1",
                            "content": "delegated",
                        }
                    ]
                },
            },
            {
                "type": "user",
                "isSidechain": True,
                "agentId": "researcher",
                "parentToolUseID": "delegate-1",
                "sessionId": "sub-session",
                "message": {"content": "Investigate"},
            },
            {
                "type": "assistant",
                "isSidechain": True,
                "agentId": "researcher",
                "parentToolUseID": "delegate-1",
                "sessionId": "sub-session",
                "message": {"id": "msg-sub", "content": [{"type": "text", "text": "found"}]},
            },
        ],
    )

    assert [step.source for step in trajectory.root.steps[:3]] == [
        "system",
        "user",
        "agent",
    ]
    assert text_of(trajectory.root.steps[1]) == "Complete instruction."
    root = trajectory.root.steps[2]
    assert root.actions[0].action_id == "delegate-1"
    assert root.actions[0].output[0].text == "delegated"
    ref = root.actions[0].canonical.subagent
    assert ref.trajectory_id == "trajectory-subagent-researcher"
    (subagent,) = trajectory.children_of(trajectory.root.trajectory_id)
    assert subagent.trajectory_id == ref.trajectory_id
    assert subagent.session_id == "sub-session"
    assert [text_of(step) for step in subagent.steps] == ["Investigate", "found"]


def test_missing_result_stays_absent_and_partial_prefix_is_valid(tmp_path: Path) -> None:
    trajectory = parse(
        tmp_path,
        [
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "missing",
                            "name": "lookup",
                            "input": {},
                        }
                    ]
                },
            }
        ],
        incomplete=True,
    )
    assert not trajectory.root.steps[1].actions[0].output
    assert trajectory.root.trajectory.extensions[ORBIT]["incomplete"] is True
    assert (
        trajectory.root.trajectory.extensions[ORBIT]["parse_issues"][0]["reason"]
        == "malformed_json"
    )


def test_orphan_result_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(TrajectoryReferenceError, match="unknown calls"):
        parse(
            tmp_path,
            [
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "orphan",
                                "content": "x",
                            }
                        ]
                    },
                }
            ],
        )


def test_same_sandbox_resume_remains_one_logical_trajectory(tmp_path: Path) -> None:
    trajectory = parse(
        tmp_path,
        [
            {"type": "result", "session_id": "native-session", "result": "segment one"},
            {"type": "result", "session_id": "native-session", "result": "segment two"},
        ],
    )
    assert trajectory.root.session_id == "native-session"
    assert trajectory.root.trajectory.parent_trajectory_id is None
    assert [text_of(step) for step in trajectory.root.steps[1:]] == [
        "segment one",
        "segment two",
    ]
