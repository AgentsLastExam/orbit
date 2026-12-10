"""Qualify a host-local Antigravity subscription through the public solver entry point."""

import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from orbit.run.cli.main import app
from orbit.run.scaffold import scaffold_task
from tests.support import edit_task_config

from .trajectory import jsonl

pytestmark = [
    pytest.mark.needs_docker,
    pytest.mark.needs_llm,
    pytest.mark.skipif(
        os.environ.get("ORBIT_LIVE_AGY_SUBSCRIPTION") != "1",
        reason="set ORBIT_LIVE_AGY_SUBSCRIPTION=1 to use a local Antigravity login",
    ),
]


@pytest.mark.parametrize(
    ("limit", "rounds"),
    [(None, 0), (None, 1), ("max_model_calls", 1), ("max_input_tokens", 1)],
    ids=["work", "resume", "call-limit", "input-limit"],
)
def test_antigravity_local_subscription(tmp_path: Path, limit: str | None, rounds: int) -> None:
    task = scaffold_task(tmp_path / "write-hello")
    settings = ["--set", "gateway.limits.max_model_calls=8"]
    if rounds:
        # Even if the first turn finishes with one call, the validation round asks for another.
        edit_task_config(task, {"agent": {"validation_rounds": rounds}})
    if limit:
        settings = ["--set", f"gateway.limits.{limit}=1"]
    runs = tmp_path / "runs"
    invocation = CliRunner().invoke(
        app,
        [
            "run",
            str(task),
            "--agent",
            "antigravity-cli",
            "--auth",
            "subscription",
            "--model",
            "gemini-4-neon",
            "--runs-dir",
            str(runs),
            "--run-id",
            "live",
            "--episode-retries",
            "0",
            *settings,
        ],
        env={"ORBIT_GEMINI_API_KEY": "", "GEMINI_API_KEY": "", "GOOGLE_API_KEY": ""},
    )
    if "antigravity-cli does not support subscription authentication" in invocation.output:
        pytest.fail("Orbit rejected Antigravity subscription authentication before the episode")
    assert invocation.exit_code == (2 if limit else 0)
    (episode,) = (path.parent for path in (runs / "live").glob("*/lock.json"))
    lock = json.loads((episode / "lock.json").read_text())
    assert lock["agent"]["authentication"]["effective"] == "subscription"
    assert lock["agent"]["authentication"]["credential_exposed_to_agent"] is False
    assert lock["agent"]["authentication"]["transport"] == "gateway"
    assert lock["gateway"]["observability"] == "available"

    result = json.loads((episode / "result.json").read_text())
    calls = [r for r in jsonl(episode / "trace.transport.jsonl") if r["kind"] == "call"]
    forwarded = [r for r in calls if r["purpose"] == "agent" and r["disposition"] == "forwarded"]
    assert forwarded
    assert all(call["model"] == "gemini-4-neon" for call in forwarded)
    for field in ("input_tokens", "output_tokens"):
        assert sum(call[field] for call in forwarded) > 0
    if limit:
        assert result["status"] == "budget_exceeded"
        if limit == "max_model_calls":
            assert len(forwarded) == 1
        assert any(
            call["disposition"] == "refused" and call["refusal_limit"] == limit for call in calls
        )
    else:
        assert result["status"] == "completed"
        assert result["rewards"] == {"reward": 1.0}
        assert len(result["validation_rounds"]) == rounds
        assert lock["agent"]["native_model"] == "gemini-4-neon-high"
