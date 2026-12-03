from __future__ import annotations

import pytest

from .trajectory import (
    LIVE,
    MODELS,
    WORKSPACE_ROOT,
    artifact,
    audit_episode,
    llm_audit_episode,
    run_task,
    task_path,
    trajectory_mcp_calls,
)

pytestmark = [pytest.mark.needs_docker, pytest.mark.needs_llm, LIVE]

CASES = (
    ("grok-build", MODELS["xai"], "0.2.112"),
    ("codex-cli", MODELS["openai"], "0.173.0"),
    ("openclaw-cli", MODELS["openai"], "2026.11.11"),
)


@pytest.mark.parametrize(
    ("harness", "model", "version"),
    CASES,
    ids=[case[0] for case in CASES],
)
def test_real_harness_uses_task_skill_and_task_mcp(
    tmp_path, harness: str, model: str, version: str
) -> None:
    task = task_path(
        "ORBIT_LIVE_RESOURCE_TASK",
        WORKSPACE_ROOT / "ale-tasks-base/tasks/03-pickup",
    )
    episode = run_task(
        task,
        tmp_path,
        run_id=f"live-{harness}-resources",
        agent=harness,
        model=model,
    )
    _, steps, native, lock = audit_episode(
        episode,
        model=model,
        harness=harness,
        version=version,
    )

    calls = [
        value
        for value in trajectory_mcp_calls(steps).values()
        if value["canonical"]["mcp"] == {"server_name": "lockers", "tool_name": "find_locker"}
    ]
    assert len(calls) == 1
    call = calls[0]
    result = call["output"]
    assert result and not call.get("errored")
    ticket = call["arguments"]["ticket"]
    assert len(ticket) == 4 and ticket.isdigit()
    assert native

    locker = int(ticket) % 24 + 1
    assert any(str(locker) in part.get("text", "") for part in result)
    answer = artifact(episode, "/home/user/label.txt").read_text().rstrip("\n")
    assert answer == f"Ticket {ticket} | Locker {locker}"
    assert {(item["kind"], item["name"]) for item in lock["agent"]["resources"]} == {
        ("mcp", "lockers"),
    }
    llm_audit_episode(
        episode,
        requirement=(
            f"The {harness} agent used the injected pickup-label Skill and the "
            "lockers find_locker MCP tool to produce the verifier-approved output."
        ),
    )
