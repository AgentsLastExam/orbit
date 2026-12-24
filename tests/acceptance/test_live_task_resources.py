from __future__ import annotations

import pytest

from orbit.run.harnesses.base import STDOUT_PATH

from .trajectory import (
    LIVE,
    WORKSPACE_ROOT,
    artifact,
    audit_episode,
    jsonl,
    llm_audit_episode,
    native_mcp_pairs,
    run_task,
    task_path,
    trajectory_mcp_calls,
)

pytestmark = [pytest.mark.needs_docker, pytest.mark.needs_llm, LIVE]


def test_real_claude_uses_task_skill_and_task_mcp(tmp_path) -> None:
    task = task_path(
        "ORBIT_LIVE_RESOURCE_TASK",
        WORKSPACE_ROOT / "ale-tasks-base/tasks/03-pickup",
    )
    assert task.is_dir()
    episode = run_task(task, tmp_path, run_id="live-task-resources")
    _, steps, native, lock = audit_episode(episode)

    calls = [
        value
        for value in trajectory_mcp_calls(steps).values()
        if value["canonical"]["mcp"] == {"server_name": "lockers", "tool_name": "find_locker"}
    ]
    assert len(calls) == 1
    call = calls[0]
    result = call.get("output")
    assert result is not None
    ticket = call["arguments"]["ticket"]
    assert len(ticket) == 4 and ticket.isdigit()

    pairs = native_mcp_pairs(native)
    assert pairs[call["action_id"]]["use"]["input"] == call["arguments"]
    assert "result" in pairs[call["action_id"]]
    # Only the stream-json output reports what the session loaded.
    stream = jsonl(episode / "logs/claude-code" / STDOUT_PATH)
    init = next(event for event in stream if event.get("subtype") == "init")
    assert "pickup-label" in init["skills"]
    assert {"name": "lockers", "status": "connected"} in init["mcp_servers"]
    assert any(
        part.get("type") == "tool_use"
        and part.get("name") == "Skill"
        and part.get("input") == {"skill": "pickup-label"}
        for event in native
        for part in ((event.get("message") or {}).get("content") or [])
        if isinstance(part, dict)
    )

    locker = int(ticket) % 24 + 1
    assert str(locker) in result["content"]
    answer = artifact(episode, "/home/user/label.txt").read_text().rstrip("\n")
    assert answer == f"Ticket {ticket} | Locker {locker}"
    assert {(item["kind"], item["name"]) for item in lock["agent"]["resources"]} == {
        ("mcp", "lockers"),
    }
    llm_audit_episode(
        episode,
        requirement=(
            "The agent used the pickup-label Skill and lockers find_locker "
            "MCP tool to produce the verified output."
        ),
    )
