from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from orbit_verify import Trajectory, load_trajectory


def document(**extra: Any) -> dict[str, Any]:
    return {
        "schema_version": "ATIF-v1.8",
        "agent": {"name": "scripted", "version": "1"},
        "steps": [{"step_id": 1, "source": "user", "message": "Solve it."}],
        **extra,
    }


def staged(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: object) -> None:
    path = tmp_path / "trajectory.json"
    path.write_text(json.dumps(value))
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
    marked = document(extra={"orbit": {"incomplete": True, "incomplete_reason": reason}})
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
        "content": [*parts, {"type": "text", "text": marker + quoted}],
        "extra": {"orbit": {"attachments": [None, {}, {"path": None}, ref]}},
    }
    child = document()
    child["steps"][0].update(
        message=quoted + marker * 2,
        extra={"orbit": {"attachments": [other, ref, ref]}},
        tool_calls=[{"arguments": {"q": marker}}],
        observation={"results": [result]},
    )
    raw = document(subagent_trajectories=[child])
    raw["steps"][0].update(message=marker, observation={"results": None})
    staged(monkeypatch, tmp_path, raw)

    loaded = load_trajectory()
    assert json.loads((tmp_path / "trajectory.json").read_bytes()) == raw
    # Only the referenced message and result change. Quoted markers stay literal.
    child["steps"][0]["message"] = f"Literal: {marker}{text}{text}"
    result["content"][-1]["text"] = text + quoted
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
        raw["extra"] = {"orbit": {"incomplete": True, "incomplete_reason": reason}}
    raw["steps"][0].update(message=marker, extra={"orbit": {"attachments": [ref]}})
    staged(monkeypatch, tmp_path, raw)

    loaded = load_trajectory()
    assert loaded is not None and loaded.incomplete == (reason or "unresolved_text_blob")
    assert loaded.document["steps"][0]["message"] == marker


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
    raw["steps"][0].update(message=marker, extra={"orbit": {"attachments": [ref]}})
    staged(monkeypatch, root, raw)
    with pytest.raises(ValueError, match="trajectory text blob"):
        load_trajectory()
