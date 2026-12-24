from __future__ import annotations

from datetime import UTC, datetime

import pytest
from atif.v2 import (
    Action,
    ContentPart,
    MediaSource,
    StepMetrics,
)

from orbit.core.result import FailureInfo, ResultRecord
from orbit.core.trajectory import (
    AtifTrajectory,
    TrajectoryBuilder,
    agent_metadata,
)
from orbit.core.verdict import Status
from orbit.run.exporters import (
    harbor_result,
    harbor_trajectory,
    prime_verifiers_record,
    scalar_reward,
)

pytestmark = pytest.mark.unit


def fixture() -> tuple[AtifTrajectory, ResultRecord]:
    builder = TrajectoryBuilder(
        trajectory_id="trajectory",
        session_id="session",
        agent=agent_metadata(name="claude-code", version="1", model_name="model"),
    )
    builder.add(source="user", content="solve")
    builder.add(
        source="agent",
        content="checking",
        actions=[
            Action(
                action_id="call-1",
                name="lookup",
                arguments={"key": "answer"},
                output=[ContentPart(type="text", text="42")],
            )
        ],
        metrics=StepMetrics(input_tokens=10, output_tokens=2),
    )
    trajectory = builder.build()
    now = datetime.now(UTC)
    result = ResultRecord(
        episode_id="episode",
        status=Status.COMPLETED,
        rewards={"correctness": 1.0, "format": 0.5},
        metrics={"elapsed": 1.2},
        started_at=now,
        finished_at=now,
    )
    return trajectory, result


def test_harbor_export_is_direct_atif_and_preserves_all_rewards() -> None:
    trajectory, result = fixture()
    assert (
        AtifTrajectory.from_jsonl(harbor_trajectory(trajectory)).meta.schema_version == "ATIF-v2.0"
    )
    assert harbor_result(result) == {"rewards": {"correctness": 1.0, "format": 0.5}}


@pytest.mark.parametrize("step_index", [0, 1])
def test_prime_verifiers_rejects_audio_instead_of_mislabeling_or_dropping_it(
    step_index: int,
) -> None:
    trajectory, result = fixture()
    steps = list(trajectory.root.steps)
    steps[step_index] = steps[step_index].model_copy(
        update={
            "content": [
                ContentPart(
                    type="audio",
                    source=MediaSource(media_type="audio/wav", uri="question.wav"),
                )
            ]
        }
    )
    trajectory = trajectory.with_root(steps=steps)
    exported = harbor_trajectory(trajectory)
    assert AtifTrajectory.from_jsonl(exported).root.steps[step_index].content[0].type == "audio"
    with pytest.raises(ValueError, match="cannot represent ATIF audio"):
        prime_verifiers_record(trajectory, result)


def test_prime_verifiers_rejects_audio_action_output() -> None:
    trajectory, result = fixture()
    trajectory.root.steps[1].actions[0].output = [
        ContentPart(type="audio", source=MediaSource(media_type="audio/wav", uri="feedback.wav"))
    ]
    with pytest.raises(ValueError, match="cannot represent ATIF audio"):
        prime_verifiers_record(trajectory, result)


def test_prime_verifiers_record_preserves_messages_tools_calls_and_rewards() -> None:
    trajectory, result = fixture()
    transport = [
        {
            "kind": "call",
            "call_id": "gateway-1",
            "model": "model",
            "timestamp": "2026-07-29T00:00:00Z",
            "input_tokens": 10,
            "cache_read_tokens": 4,
            "output_tokens": 2,
            "latency_ms": 100,
            "stop_reason": "tool_use",
            "disposition": "forwarded",
        },
        {
            "kind": "trajectory_link",
            "call_id": "gateway-1",
            "step_id": 2,
        },
    ]
    record = prime_verifiers_record(trajectory, result, transport)
    assert [node["message"]["role"] for node in record["nodes"]] == [
        "user",
        "assistant",
        "tool",
    ]
    assert record["calls"][0]["node"] == 2 - 1
    assert record["calls"][0]["usage"] == {
        "prompt_tokens": 6,
        "completion_tokens": 2,
        "cached_input_tokens": 4,
    }
    assert record["rewards"] == result.rewards
    assert record["metrics"] == result.metrics
    assert "reward" not in record


def test_prime_verifiers_record_preserves_subagent_branch_parentage() -> None:
    trajectory, result = fixture()
    child = TrajectoryBuilder(
        trajectory_id="subagent-1", agent=agent_metadata(name="subagent", version="1")
    )
    child.add(source="user", content="research")
    child.add(source="agent", content="found it")
    builder = TrajectoryBuilder(trajectory_id="trajectory", agent=trajectory.root.trajectory.agent)
    builder.add(source="user", content="solve")
    builder.add(source="agent", content="checking", actions=trajectory.root.steps[1].actions)
    builder.link_child("subagent-1", 2, "call-1")
    trajectory = builder.build(children=[child.build()])
    record = prime_verifiers_record(trajectory, result)

    assert [node["message"]["role"] for node in record["nodes"]] == [
        "user",
        "assistant",
        "tool",
        "user",
        "assistant",
    ]
    assert record["nodes"][3]["parent"] == 1
    assert record["nodes"][4]["parent"] == 3


def test_scalar_export_requires_an_explicit_policy() -> None:
    _, result = fixture()
    assert scalar_reward(result, lambda rewards: rewards["correctness"]) == 1.0


@pytest.mark.parametrize(
    "status", [Status.TIMEOUT, Status.MEMORY_EXHAUSTED, Status.STORAGE_EXHAUSTED]
)
def test_the_agents_own_outcome_without_rewards_scores_zero(status: Status) -> None:
    """A Sandbox lost to memory or storage leaves nothing to verify; the agent still failed."""
    _, completed = fixture()
    lost = completed.model_copy(
        update={
            "status": status,
            "rewards": None,
            "failure": FailureInfo(error_type="MemoryExhaustedError", message="OOM kill"),
        }
    )
    assert scalar_reward(lost, lambda rewards: rewards["correctness"]) == 0.0


@pytest.mark.parametrize("phase", ["setup", "validate", "verify"])
def test_a_timeout_outside_the_agent_has_no_score(phase: str) -> None:
    _, completed = fixture()
    failed = completed.model_copy(
        update={
            "status": Status.TIMEOUT,
            "rewards": None,
            "failure": FailureInfo(error_type="PhaseTimeoutError", message="late", phase=phase),
        }
    )
    with pytest.raises(ValueError, match="timeout episode has no score"):
        scalar_reward(failed, lambda rewards: rewards["correctness"])


def test_an_environment_failure_has_no_score() -> None:
    _, completed = fixture()
    failed = completed.model_copy(
        update={
            "status": Status.ENV_ERROR,
            "rewards": None,
            "failure": FailureInfo(error_type="GuestUnreachableError", message="lost"),
        }
    )
    with pytest.raises(ValueError, match="env_error episode has no score"):
        scalar_reward(failed, lambda rewards: rewards["correctness"])


def test_prime_preserves_summary_and_pairs_deterministic_actions() -> None:
    doc, result = fixture()
    builder = TrajectoryBuilder(trajectory_id="t", agent=doc.root.trajectory.agent)
    builder.add(source="user", content="task")
    builder.compact(summary="summary", append=True)
    builder.add(source="system", actions=doc.root.steps[1].actions)
    nodes = prime_verifiers_record(builder.build(), result)["nodes"]
    assert nodes[1]["message"]["content"] == "summary"
    assert nodes[2]["sampled"] is False
    assert nodes[2]["message"]["role"] == "assistant"
    assert nodes[2]["message"]["tool_calls"][0]["id"] == nodes[3]["message"]["tool_call_id"]
