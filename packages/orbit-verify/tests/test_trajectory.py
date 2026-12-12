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
    directory: Path,
    text: str | bytes,
    suffix: str = ".txt",
    media_type: str = "text/plain; charset=utf-8",
) -> tuple[str, dict[str, Any]]:
    data = text.encode("utf-8") if isinstance(text, str) else text
    digest = hashlib.sha256(data).hexdigest()
    path = f"blobs/text/sha256-{digest}{suffix}"
    (directory / path).parent.mkdir(parents=True, exist_ok=True)
    (directory / path).write_bytes(data)
    label = "large text" if media_type == "text/plain; charset=utf-8" else media_type
    return f"[{label} retained at {path}]", {
        "path": path,
        "media_type": media_type,
        "sha256": f"sha256:{digest}",
        "size_bytes": len(data),
        "complete": True,
    }


@pytest.mark.parametrize(
    ("suffix", "media_type", "text"),
    [
        (".json", "application/json", '{"ok": true}'),
        (".xml", "application/xml", "<ok/>"),
        (".txt", 'text/plain; profile="a[b]"', "profile-specific result"),
        ("", "text/x-example", "plain text"),
    ],
)
def test_load_expands_text_blobs_with_optional_extensions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, suffix: str, media_type: str, text: str
) -> None:
    marker, ref = text_attachment(tmp_path, text, suffix, media_type)
    raw = document()
    raw["steps"][0].update(message=marker, extra={"orbit": {"attachments": [ref]}})
    staged(monkeypatch, tmp_path, raw)
    loaded = load_trajectory()
    assert loaded is not None and loaded.incomplete is None
    assert loaded.document["steps"][0]["message"] == text


def test_load_preserves_non_text_parts_and_tolerates_null_results(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    marker, ref = text_attachment(tmp_path, "actual text")
    other_parts = [None, "literal", {"type": "text"}, {"type": "text", "text": None}]
    raw = document()
    raw["steps"][0].update(
        message=[*other_parts, {"type": "text", "text": marker}],
        observation={"results": None},
        extra={"orbit": {"attachments": [None, {}, {"path": None}, ref]}},
    )
    staged(monkeypatch, tmp_path, raw)
    loaded = load_trajectory()
    assert loaded is not None and loaded.incomplete is None
    assert loaded.document["steps"][0]["message"] == [
        *other_parts,
        {"type": "text", "text": "actual text"},
    ]


def test_load_expands_only_referenced_text_in_messages_and_tool_results(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    first = "résultat\r\n"
    marker, ref = text_attachment(tmp_path, first)
    # The content itself can quote a marker. It must be returned verbatim.
    quoted = f"Literal: {marker}"
    second, other = text_attachment(tmp_path, quoted)
    image = {"type": "image", "source": {"media_type": "image/png", "path": "blobs/image/a.png"}}
    message = f"before{second}{marker}after"
    child = document()
    child["steps"][0].update(
        source="agent",
        message=message,
        extra={"orbit": {"attachments": [ref, other]}},
        tool_calls=[{"tool_call_id": "read", "function_name": "read", "arguments": {"q": marker}}],
        observation={
            "results": [
                {
                    "source_call_id": "read",
                    "content": [
                        {"type": "text", "text": marker},
                        image,
                        {"type": "text", "text": second},
                    ],
                    "extra": {"orbit": {"attachments": [ref]}},
                }
            ]
        },
    )
    raw = document(subagent_trajectories=[child])
    raw["steps"][0]["message"] = marker
    staged(monkeypatch, tmp_path, raw)
    saved = (tmp_path / "trajectory.json").read_bytes()

    loaded = load_trajectory()
    assert loaded is not None and loaded.incomplete is None
    assert loaded.document["steps"][0]["message"] == marker
    step = loaded.document["subagent_trajectories"][0]["steps"][0]
    assert step["message"] == f"before{quoted}{first}after"
    assert step["tool_calls"][0]["arguments"]["q"] == marker
    assert step["observation"]["results"][0]["content"] == [
        {"type": "text", "text": first},
        image,
        {"type": "text", "text": second},
    ]
    assert (tmp_path / "trajectory.json").read_bytes() == saved


@pytest.mark.parametrize("previous_reason", [None, "agent_interrupted"])
@pytest.mark.parametrize("defect", ["missing", "encoding", "wrong_marker"])
def test_unresolved_retained_text_marks_the_returned_trajectory_incomplete(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, previous_reason: str | None, defect: str
) -> None:
    data = b"caf\xe9" if defect == "encoding" else b"data"
    marker, ref = text_attachment(tmp_path, data, ".txt", "text/plain")
    if defect == "missing":
        (tmp_path / ref["path"]).unlink()
    elif defect == "wrong_marker":
        marker = f"Quoted: [large text retained at {ref['path']}]"
    raw = document(extra=None)
    if previous_reason:
        raw["extra"] = {"orbit": {"incomplete": True, "incomplete_reason": previous_reason}}
    raw["steps"][0].update(message=marker, extra={"orbit": {"attachments": [ref]}})
    staged(monkeypatch, tmp_path, raw)

    loaded = load_trajectory()
    assert loaded is not None
    assert loaded.incomplete == (previous_reason or "unresolved_text_blob")
    assert loaded.document["extra"]["orbit"]["incomplete"] is True
    assert loaded.document["steps"][0]["message"] == marker


@pytest.mark.parametrize("references", [1, 2, 3])
def test_a_repeated_marker_must_have_one_attachment_per_occurrence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, references: int
) -> None:
    marker, ref = text_attachment(tmp_path, "recorded")
    raw = document()
    raw["steps"][0].update(message=marker * 2, extra={"orbit": {"attachments": [ref] * references}})
    staged(monkeypatch, tmp_path, raw)
    loaded = load_trajectory()
    assert loaded is not None
    if references == 2:
        assert loaded.document["steps"][0]["message"] == "recorded" * 2
        assert loaded.incomplete is None
    else:
        assert loaded.document["steps"][0]["message"] == marker * 2
        assert loaded.incomplete == "unresolved_text_blob"


@pytest.mark.parametrize("defect", ["outside", "changed"])
def test_untrusted_retained_text_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, defect: str
) -> None:
    directory = tmp_path / "staged"
    marker, ref = text_attachment(directory, "original")
    path = directory / ref["path"]
    if defect == "outside":
        outside = path.rename(tmp_path / "outside")
        path.symlink_to(outside)
    else:
        path.write_bytes(b"modified")
    raw = document()
    raw["steps"][0].update(message=marker, extra={"orbit": {"attachments": [ref]}})
    staged(monkeypatch, directory, raw)

    with pytest.raises(ValueError, match="trajectory text blob"):
        load_trajectory()
