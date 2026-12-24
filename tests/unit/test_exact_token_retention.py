from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from atif.v2 import Action, StepMetrics

from orbit.core.errors import TrajectoryConversionError
from orbit.core.trajectory import ORBIT, AtifTrajectory, TrajectoryBuilder, agent_metadata
from orbit.run.harnesses.claude_code import ClaudeCodeHarness
from orbit.run.protocol.episode_protocol import EpisodeProtocol, _exact_token_metrics
from orbit.run.recording import EpisodeRecording

pytestmark = pytest.mark.unit


def test_exact_token_evidence_is_read_without_retokenization(tmp_path: Path) -> None:
    path = tmp_path / "logs/gateway/tokens/call-1.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "prompt_token_ids": [1, 2],
                "completion_token_ids": [3],
                "logprobs": [-0.1],
                "sampled_mask": [False, False, True],
                "temperature": 0.7,
            }
        )
    )

    metrics = _exact_token_metrics(path)

    assert metrics is not None
    assert metrics.prompt_token_ids == [1, 2]
    assert metrics.completion_token_ids == [3]
    assert metrics.logprobs == [-0.1]
    assert metrics.extensions == {
        ORBIT: {
            "sampled_mask": [False, False, True],
            "temperature": 0.7,
        }
    }
    assert path.exists()


def test_invalid_exact_token_evidence_is_retained_for_diagnosis(tmp_path: Path) -> None:
    path = tmp_path / "logs/gateway/tokens/call-1.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"prompt_token_ids":"not-a-list"}')

    with pytest.raises(TrajectoryConversionError, match="invalid exact token evidence"):
        _exact_token_metrics(path)

    assert path.is_file()


def test_round_and_final_share_exact_child_tokens_without_duplicate_links(tmp_path: Path) -> None:
    path = tmp_path / "logs/gateway/tokens/call-1.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"prompt_token_ids":[1,2],"completion_token_ids":[3],"temperature":1.0}')
    (tmp_path / "trace.transport.jsonl").write_text(
        '{"kind":"call","disposition":"forwarded","provider_response_id":"r","call_id":"call-1"}\n'
    )
    agent = agent_metadata(name="test", version="1")
    root = TrajectoryBuilder(trajectory_id="root", agent=agent)
    root.add(source="user", content="work", event_ids=["r"])
    root.add(source="agent", actions=[Action(action_id="a", name="Task")])
    root.link_child("child", 2, "a")
    child = TrajectoryBuilder(trajectory_id="child", agent=agent)
    child.add(
        source="agent",
        content="first",
        event_ids=["r"],
        metrics=StepMetrics(extensions={ORBIT: {"observed": True}}),
    )
    child.add(source="agent", content="duplicate", event_ids=["r"])
    document = root.build(children=[child.build()])
    ctx = SimpleNamespace(
        run_dir=tmp_path, secrets=(), trajectory=EpisodeRecording(tmp_path), transport=None
    )
    protocol = EpisodeProtocol(ClaudeCodeHarness())
    for _ in range(2):
        linked, links = protocol._linked_trajectory(ctx, document)
        assert links == [("call-1", "child", 1)]
        first, duplicate = linked.trajectories[1].steps
        assert first.metrics.response_id == "r"
        assert first.metrics.extensions[ORBIT] == {"observed": True, "temperature": 1.0}
        assert first.metrics.prompt_token_ids == [1, 2]
        assert duplicate.metrics is None
        assert path.exists()
    protocol._persist_trajectory(ctx, document)
    assert ctx.trajectory.trajectory_path.read_bytes() == linked.to_jsonl()
    assert not path.exists()


@pytest.mark.parametrize("failure", ["invalid", "write", "link", "duplicate", "failed", "multiple"])
def test_token_files_survive_unpublished_or_ambiguous_links(
    tmp_path: Path, failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_write(_document: AtifTrajectory) -> None:
        raise OSError("disk full")

    recording = EpisodeRecording(tmp_path)
    ctx = SimpleNamespace(
        run_dir=tmp_path,
        secrets=(),
        trajectory=recording,
        transport=recording.transport,
        episode_id="e",
    )
    protocol = EpisodeProtocol(ClaudeCodeHarness())
    builder = TrajectoryBuilder(trajectory_id="t", agent=agent_metadata(name="test", version="1"))
    directory = tmp_path / "logs/gateway/tokens"
    directory.mkdir(parents=True)
    records = []
    for index in (1, 2):
        call = f"call-{index}"
        response = "r1" if failure == "duplicate" else f"r{index}"
        records.append(
            dict(
                kind="call",
                provider_response_id=response,
                call_id=call,
                disposition="failed" if failure == "failed" else "forwarded",
            )
        )
        (directory / f"{call}.json").write_text(
            "invalid" if index == 2 and failure == "invalid" else '{"prompt_token_ids":[1]}'
        )
        if failure != "multiple":
            builder.add(source="agent", content=call, event_ids=[response])
    if failure == "multiple":
        builder.add(source="agent", content="both", event_ids=["r1", "r2"])
    recording.transport.path.write_text("".join(json.dumps(r) + "\n" for r in records))
    document = builder.build()
    if failure == "write":
        monkeypatch.setattr(recording, "write_trajectory", fail_write)
        with pytest.raises(OSError, match="disk full"):
            protocol._persist_trajectory(ctx, document)
    elif failure == "link":

        def fail_link(*args: object, **kwargs: object) -> None:
            raise OSError("link failed")

        monkeypatch.setattr(recording.transport, "append", fail_link)
        with pytest.raises(OSError, match="link failed"):
            protocol._persist_trajectory(ctx, document)
        assert recording.trajectory_path.is_file()
    elif failure == "invalid":
        with pytest.raises(TrajectoryConversionError, match="invalid exact token evidence"):
            protocol._persist_trajectory(ctx, document)
    else:
        protocol._persist_trajectory(ctx, document)
        saved = AtifTrajectory.from_jsonl(recording.trajectory_path.read_bytes())
        assert all(step.metrics is None for step in saved.root.steps)
        if failure == "duplicate":
            assert (
                saved.root.trajectory.extensions[ORBIT]["parse_issues"][0]["reason"]
                == "ambiguous_provider_response_id"
            )
    assert sorted(p.name for p in directory.iterdir()) == ["call-1.json", "call-2.json"]
