from __future__ import annotations

from datetime import UTC, datetime

import pytest

from orbit.core.result import FailureInfo, ResultRecord
from orbit.core.trajectory import (
    AtifAgent,
    AtifAudioSource,
    AtifContentPart,
    AtifMetrics,
    AtifObservation,
    AtifObservationResult,
    AtifStep,
    AtifSubagentTrajectoryRef,
    AtifToolCall,
    AtifTrajectory,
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
    trajectory = AtifTrajectory(
        trajectory_id="trajectory",
        session_id="session",
        agent=AtifAgent(name="claude-code", version="1", model_name="model"),
        steps=[
            AtifStep(step_id=1, source="user", message="solve"),
            AtifStep(
                step_id=2,
                source="agent",
                model_name="model",
                message="checking",
                tool_calls=[
                    AtifToolCall(
                        tool_call_id="call-1",
                        function_name="lookup",
                        arguments={"key": "answer"},
                    )
                ],
                observation=AtifObservation(
                    results=[
                        AtifObservationResult(
                            source_call_id="call-1",
                            content="42",
                        )
                    ]
                ),
                metrics=AtifMetrics(prompt_tokens=10, completion_tokens=2),
            ),
        ],
    )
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
    assert harbor_trajectory(trajectory)["schema_version"] == "ATIF-v1.8"
    assert harbor_result(result) == {"rewards": {"correctness": 1.0, "format": 0.5}}


@pytest.mark.parametrize("step_index", [0, 1])
def test_prime_verifiers_rejects_audio_instead_of_mislabeling_or_dropping_it(
    step_index: int,
) -> None:
    trajectory, result = fixture()
    steps = list(trajectory.steps)
    steps[step_index] = steps[step_index].model_copy(
        update={
            "message": [
                AtifContentPart(
                    type="audio",
                    source=AtifAudioSource(media_type="audio/wav", path="question.wav"),
                )
            ]
        }
    )
    trajectory = trajectory.model_copy(update={"steps": steps})
    exported = harbor_trajectory(trajectory)
    assert exported["steps"][step_index]["message"][0]["type"] == "audio"
    with pytest.raises(ValueError, match="cannot represent ATIF audio"):
        prime_verifiers_record(trajectory, result)


def test_prime_verifiers_rejects_audio_feedback_without_a_tool_call() -> None:
    trajectory, result = fixture()
    observation = AtifObservation(
        results=[
            AtifObservationResult(
                content=[
                    AtifContentPart(
                        type="audio",
                        source=AtifAudioSource(media_type="audio/wav", path="feedback.wav"),
                    )
                ]
            )
        ]
    )
    trajectory = trajectory.model_copy(
        update={
            "steps": [
                trajectory.steps[0],
                trajectory.steps[1].model_copy(update={"observation": observation}),
            ]
        }
    )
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
    subagent = AtifTrajectory(
        trajectory_id="subagent-1",
        agent=AtifAgent(name="subagent", version="1"),
        steps=[
            AtifStep(step_id=1, source="user", message="research"),
            AtifStep(step_id=2, source="agent", message="found it"),
        ],
    )
    assistant = trajectory.steps[1]
    observation = assistant.observation
    assert observation is not None
    branch_result = observation.results[0].model_copy(
        update={"subagent_trajectory_ref": [AtifSubagentTrajectoryRef(trajectory_id="subagent-1")]}
    )
    trajectory = trajectory.model_copy(
        update={
            "steps": [
                trajectory.steps[0],
                assistant.model_copy(
                    update={
                        "observation": observation.model_copy(update={"results": [branch_result]})
                    }
                ),
            ],
            "subagent_trajectories": [subagent],
        }
    )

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


@pytest.mark.parametrize("api", ["messages", "responses", "chat", "gemini"])
def test_computer_use_exports_only_the_seen_window_and_verifies_the_pair(tmp_path, api):
    import base64
    import hashlib
    import json
    from io import BytesIO

    from PIL import Image

    from orbit.core.errors import IncompleteTrainingDataError
    from orbit.core.trace import TrajectoryLink, TransportCall
    from orbit.run.exporters import computer_use_samples
    from orbit.run.gateway import request_digest

    root = tmp_path
    logs = root / "logs/gateway"
    logs.mkdir(parents=True)
    (root / "blobs/image").mkdir(parents=True)
    trace = []
    steps = [{"source": "user", "step_id": 1, "message": "click"}]
    path = "/v1beta/models/model:generateContent" if api == "gemini" else None
    webp = []
    for i, color in enumerate(("red", "blue")):
        im = Image.new("RGB", (20, 16), color)
        png = BytesIO()
        im.save(png, "PNG")
        digest = hashlib.sha256(png.getvalue()).hexdigest()
        name = f"blobs/image/sha256-{digest}.png"
        (root / name).write_bytes(png.getvalue())
        buf = BytesIO()
        im.save(buf, "WEBP", lossless=True)
        webp.append(base64.b64encode(buf.getvalue()).decode())
        steps.append(
            {
                "source": "agent",
                "step_id": i + 2,
                "llm_call_count": 0,
                "message": "",
                "observation": {
                    "results": [
                        {
                            "content": [
                                {
                                    "type": "image",
                                    "source": {"media_type": "image/png", "path": name},
                                }
                            ]
                        }
                    ]
                },
            }
        )
    url = "data:image/webp;base64," + webp[1]
    call_id = "call_" + "a" * 32
    if api == "messages":
        image = {"type": "image", "source": {"media_type": "image/webp", "data": webp[1]}}
        req = {
            "messages": [{"role": "user", "content": [{"type": "tool_result", "content": [image]}]}]
        }
        reply = {
            "id": "r",
            "content": [{"type": "thinking", "thinking": "omit"}, {"type": "text", "text": "done"}],
        }
    elif api == "responses":
        req = {
            "input": [
                {
                    "type": "computer_call_output",
                    "output": {"type": "computer_screenshot", "image_url": url},
                }
            ]
        }
        reply = {
            "id": "r",
            "output": [
                {"type": "compaction", "encrypted_content": "omit"},
                {"type": "message", "content": [{"type": "output_text", "text": "done"}]},
            ],
        }
    elif api == "chat":
        req = {
            "messages": [
                {"role": "tool", "content": [{"type": "image_url", "image_url": {"url": url}}]}
            ]
        }
        reply = {
            "id": "r",
            "choices": [
                {"message": {"role": "assistant", "content": "done", "reasoning_content": "omit"}}
            ],
        }
    else:
        image = {"inlineData": {"mimeType": "image/webp", "data": webp[1]}}
        req = {"contents": [{"parts": [{"functionResponse": {"parts": [image]}}]}]}
        reply = {
            "responseId": "r",
            "candidates": [{"content": {"parts": [{"text": "done", "thoughtSignature": "omit"}]}}],
        }
    raw = json.dumps(reply).encode()
    (logs / f"{call_id}.request.json").write_text(json.dumps(req))
    (logs / f"{call_id}.response.json").write_bytes(raw)
    trace.append(
        TransportCall(
            call_id=call_id,
            episode_id="ep",
            model="model",
            provider_response_id="r",
            disposition="forwarded",
            request_digest="sha256:" + request_digest(req, path),
            response_digest="sha256:" + hashlib.sha256(raw).hexdigest(),
        )
    )
    trace.append(TrajectoryLink(episode_id="ep", trajectory_id="traj", step_id=4, call_id=call_id))
    (root / "trace.transport.jsonl").write_text("".join(t.model_dump_json() + "\n" for t in trace))
    orbit = {
        "native_event_ids": ["r"],
        "transport_call_ids": [call_id],
        "model_input": {"frames": [1], "image_format": "webp", "action_space": "functions"},
    }
    steps.append({"step_id": 4, "source": "agent", "message": "done", "extra": {"orbit": orbit}})
    record = {
        "agent": {"name": "computer-use", "version": "5"},
        "trajectory_id": "traj",
        "session_id": "ep",
        "steps": steps,
    }
    (root / "trajectory.json").write_text(json.dumps(record))
    (sample,) = computer_use_samples(root)
    assert sample.request == req
    assert "done" in json.dumps(sample.target) and "omit" not in json.dumps(sample.target)
    assert sample.model_input.frames == (1,)
    # Swapping two valid blobs can leave their checksums intact while changing the input.
    steps[1]["observation"], steps[2]["observation"] = (
        steps[2]["observation"],
        steps[1]["observation"],
    )
    (root / "trajectory.json").write_text(json.dumps(record))
    with pytest.raises(IncompleteTrainingDataError, match="screenshot"):
        list(computer_use_samples(root))
