from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from orbit_verify import Trajectory, load_trajectory


def document(**metadata: Any) -> dict[str, Any]:
    return {
        "meta": {"schema_version": "ATIF-v2.0", "document_type": "trajectories"},
        "sessions": [],
        "extensions": [],
        "trajectories": [
            {
                "type": "trajectory",
                "trajectory_id": "root",
                "trajectory": {"agent": {"name": "scripted", "version": "1"}, **metadata},
                "steps": [
                    {
                        "step_id": 1,
                        "source": "user",
                        "content": [{"type": "text", "text": "Solve it."}],
                    }
                ],
            }
        ],
    }


def staged(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: Any) -> None:
    path = tmp_path / "trajectory.jsonl"
    records = [{"type": "meta", "meta": value["meta"]}] if isinstance(value, dict) else [value]
    if isinstance(value, dict):
        for entry in value["trajectories"]:
            records.append({k: v for k, v in entry.items() if k != "steps"})
            records.extend(
                {"type": "step", "trajectory_id": entry["trajectory_id"], "step": step}
                for step in entry["steps"]
            )
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    monkeypatch.setenv("ORBIT_TRAJECTORY_PATH", str(path))


def test_no_trajectory_is_none_rather_than_an_empty_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ORBIT_TRAJECTORY_PATH", raising=False)
    assert load_trajectory() is None


def test_a_complete_trajectory_is_its_document(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staged(monkeypatch, tmp_path, document())
    assert load_trajectory() == Trajectory(document(), None)


@pytest.mark.parametrize("reason", ["agent_interrupted", "collection_failed", "conversion_failed"])
def test_an_incomplete_trajectory_says_why(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reason: str
) -> None:
    marked = document(extensions={"orbit:trace": {"incomplete": True, "incomplete_reason": reason}})
    staged(monkeypatch, tmp_path, marked)
    trajectory = load_trajectory()
    assert trajectory is not None
    assert (trajectory.document, trajectory.incomplete) == (marked, reason)


def test_a_file_that_is_no_trajectory_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staged(monkeypatch, tmp_path, ["not", "a", "trajectory"])
    with pytest.raises(ValueError, match="ATIF"):
        load_trajectory()


def text_attachment(
    root: Path, data: bytes, mime: str = "text/plain; charset=utf-8", suffix: str = ".txt"
) -> tuple[str, dict[str, str]]:
    path = f"blobs/text/sha256-{hashlib.sha256(data).hexdigest()}{suffix}"
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_bytes(data)
    label = "large text" if mime == "text/plain; charset=utf-8" else mime
    return f"[{label} retained at {path}]", {"path": path, "media_type": mime}


@pytest.mark.parametrize(
    ("mime", "suffix"), [("application/xml", ".xml"), ('text/plain; profile="a[b]"', "")]
)
def test_expansion_is_local_to_referenced_fields_and_does_not_rescan_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mime: str, suffix: str
) -> None:
    text = "résultat\r\n"
    marker, ref = text_attachment(tmp_path, text.encode(), mime, suffix)
    quoted, other = text_attachment(tmp_path, f"Literal: {marker}".encode())
    parts = [None, {"type": "image"}, {"type": "text", "text": None}]
    result = {
        "output": [*parts, {"type": "text", "text": marker + quoted}],
        "extensions": {"orbit:trace": {"attachments": [None, {}, {"path": None}, ref]}},
    }
    child = document(parent_trajectory_id="root")["trajectories"][0]
    child["trajectory_id"] = "child"
    child["steps"][0].update(
        content=[{"type": "text", "text": quoted + marker * 2}],
        extensions={"orbit:trace": {"attachments": [other, ref, ref]}},
        actions=[result],
    )
    result["arguments"] = {"q": marker}
    raw = document()
    raw["trajectories"].append(child)
    raw["trajectories"][0]["steps"][0].update(content=[{"type": "text", "text": marker}])
    staged(monkeypatch, tmp_path, raw)

    before = (tmp_path / "trajectory.jsonl").read_bytes()
    loaded = load_trajectory()
    assert (tmp_path / "trajectory.jsonl").read_bytes() == before
    # Only the referenced message and result change. Quoted markers stay literal.
    child["steps"][0]["content"][0]["text"] = f"Literal: {marker}{text}{text}"
    result["output"][-1]["text"] = text + quoted
    assert loaded == Trajectory(raw, None)


@pytest.mark.parametrize(
    "defect", ["missing", "encoding", "wrong_label", "ambiguous", "interrupted"]
)
def test_unresolved_text_preserves_the_marker_and_any_prior_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, defect: str
) -> None:
    data = b"\xff" if defect == "encoding" else b"output"
    marker, ref = text_attachment(tmp_path, data, "text/plain")
    if defect == "wrong_label":
        marker = marker.replace("text/plain", "large text")
    elif defect == "ambiguous":
        marker *= 2
    elif defect in {"missing", "interrupted"}:
        (tmp_path / ref["path"]).unlink()
    reason = "agent_interrupted" if defect == "interrupted" else None
    raw = document()
    if reason:
        raw["trajectories"][0]["trajectory"]["extensions"] = {
            "orbit:trace": {"incomplete": True, "incomplete_reason": reason}
        }
    raw["trajectories"][0]["steps"][0].update(
        content=[{"type": "text", "text": marker}],
        extensions={"orbit:trace": {"attachments": [ref]}},
    )
    staged(monkeypatch, tmp_path, raw)

    loaded = load_trajectory()
    assert loaded is not None and loaded.incomplete == (reason or "unresolved_text_blob")
    assert loaded.document["trajectories"][0]["steps"][0]["content"][0]["text"] == marker


@pytest.mark.parametrize("defect", ["outside", "changed"])
def test_untrusted_retained_text_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, defect: str
) -> None:
    root = tmp_path / "staged"
    marker, ref = text_attachment(root, b"original")
    path = root / ref["path"]
    if defect == "outside":
        outside = path.rename(tmp_path / "outside")
        path.symlink_to(outside)
    else:
        path.write_bytes(b"modified")
    raw = document()
    raw["trajectories"][0]["steps"][0].update(
        content=[{"type": "text", "text": marker}],
        extensions={"orbit:trace": {"attachments": [ref]}},
    )
    staged(monkeypatch, root, raw)
    with pytest.raises(ValueError, match="trajectory text blob"):
        load_trajectory()
