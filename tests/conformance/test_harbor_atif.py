"""The released Harbor ATIF SDK reads Orbit files without conversion."""

from __future__ import annotations

import json
from pathlib import Path

import atif
import pytest
from atif.v2 import Action, AtifTrajectoriesDocument, ContentPart

from orbit.core.trajectory import (
    ORBIT,
    ActionResult,
    AtifTrajectory,
    TrajectoryBuilder,
    agent_metadata,
    media_source,
)
from orbit.run.recording import EpisodeRecording
from orbit_verify import load_trajectory

pytestmark = [pytest.mark.unit, pytest.mark.conformance]


def test_sdk_and_isolated_verifier_read_the_same_episode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = EpisodeRecording(tmp_path)
    image = recording.blobs.put(b"picture", media_type="image/png")
    audio = recording.blobs.put(b"sound", media_type="audio/wav")
    child = TrajectoryBuilder(
        trajectory_id="c", session_id="child", agent=agent_metadata(name="reader", version="1")
    )
    child.add(source="user", content="Read this")
    child.add(source="agent", content="42")
    builder = TrajectoryBuilder(
        trajectory_id="t",
        session_id="root",
        agent=agent_metadata(name="orbit", version="1", model_name="m"),
    )
    builder.add(source="user", content=[ContentPart(type="audio", source=media_source(audio))])
    builder.add(
        source="agent",
        actions=[Action(action_id="a", name="Task", arguments={"prompt": "Read this"})],
        results=[
            ActionResult(
                action_id="a",
                output=[
                    ContentPart(type="text", text="42"),
                    ContentPart(type="image", source=media_source(image)),
                ],
                children=["c"],
            )
        ],
    )
    builder.add(
        source="user",
        content="Validation round 1 of 2: score 0.500.",
        extensions={ORBIT: {"validation_round": 1}},
    )
    recording.write_trajectory(builder.build(children=[child.build()]))
    recording.verify_blob_references()
    path = recording.trajectory_path
    records = [json.loads(line) for line in path.read_bytes().splitlines()]
    assert records[0] == {
        "type": "meta",
        "meta": {"schema_version": "ATIF-v2.0", "document_type": "trajectories"},
    }
    assert [r["type"] for r in records[1:]] == [
        "trajectory",
        "step",
        "step",
        "step",
        "trajectory",
        "step",
        "step",
    ]
    assert b"com.harborframework.v1" not in path.read_bytes()
    doc = atif.load(path)
    assert isinstance(doc, AtifTrajectoriesDocument)
    assert not atif.validate_document(doc)
    assert AtifTrajectory.from_jsonl(path.read_bytes()).to_jsonl() == path.read_bytes()
    (root,) = doc.root_trajectories()
    (entry,) = doc.children_of("t")
    assert (entry.trajectory.parent_action_id, entry.trajectory.parent_step_id) == ("a", 2)
    (action,) = root.steps[1].actions
    assert action.canonical.subagent.trajectory_id == "c"
    assert action.output[1].source.digest == "urn:" + image.sha256
    assert action.output[1].source.size_bytes == image.size_bytes
    assert root.steps[0].content[0].source.uri == audio.path
    monkeypatch.setenv("ORBIT_TRAJECTORY_PATH", str(path))
    loaded = load_trajectory()
    assert loaded is not None and loaded.incomplete is None
    assert loaded.document == doc.model_dump(
        mode="json", exclude_none=True, exclude={"unknown_records"}
    )
    feedback = loaded.document["trajectories"][0]["steps"][-1]
    assert feedback["extensions"] == {"orbit:trace": {"validation_round": 1}}
    assert feedback == records[4]["step"]
    assert loaded.document["trajectories"][1]["trajectory"] == records[5]["trajectory"]
