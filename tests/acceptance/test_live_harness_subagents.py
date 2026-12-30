"""A real agent delegates to one subagent, and Orbit attributes the child's work to it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from orbit.core.trajectory import ORBIT, AtifTrajectory

from .trajectory import LIVE, MODELS, run_task

pytestmark = [pytest.mark.needs_docker, pytest.mark.needs_llm, LIVE]

TASK = Path(__file__).resolve().parents[1] / "fixtures/tasks/subagent-smoke"
MARKER = "SUBAGENT_MARKER_7F3A"
#: Harness -> (model, settings).
CASES = {
    "claude-code": (MODELS["anthropic"], ()),
    "codex-cli": (MODELS["openai"], ()),
}


@pytest.mark.parametrize("harness", sorted(CASES))
def test_real_subagent_work_lands_in_its_own_trajectory(tmp_path: Path, harness: str) -> None:
    model, settings = CASES[harness]
    episode = run_task(
        TASK,
        tmp_path,
        run_id=f"live-{harness}-subagent",
        agent=harness,
        model=model,
        settings=settings,
    )
    result = json.loads((episode / "result.json").read_text())
    doc = AtifTrajectory.from_jsonl((episode / "trajectory.jsonl").read_bytes())
    issues = (doc.root.trajectory.extensions or {}).get(ORBIT, {}).get("parse_issues", [])
    subagents = doc.children_of(doc.root.trajectory_id)

    assert result["status"] == "completed", result
    assert result["rewards"] == {"reward": 1.0}, result
    # Every native child session was linked to its spawn and converted.
    assert not [
        issue
        for issue in issues
        if issue["reason"] in {"unlinked_subagent", "unconverted_native_sessions"}
    ], issues
    assert subagents
    # Each is referenced from the call that spawned it; ATIF validation already
    # guarantees that call is in the referencing step.
    for entry in subagents:
        meta = entry.trajectory
        assert meta.parent_action_id in {
            a.action_id for a in doc.root.steps[meta.parent_step_id - 1].actions
        }
    # The child wrote the marker, and its trajectory holds that call.
    assert any(
        MARKER in json.dumps(call.arguments, ensure_ascii=False)
        for subagent in subagents
        for step in subagent.steps
        for call in step.actions
    ), subagents
