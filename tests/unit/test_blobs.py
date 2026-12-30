"""Episode-local blob and inline-text contracts."""

from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from threading import Barrier

import pytest
from atif.v2 import Action, ContentPart
from pydantic import ValidationError

from orbit.core.blob import BlobRef, InlineText, MediaClass
from orbit.core.trajectory import ORBIT, TrajectoryBuilder, agent_metadata, media_source
from orbit.run import recording
from orbit.run.recording import (
    INLINE_TEXT_LIMIT,
    BlobStore,
    EpisodeRecording,
    RedactingBlobSink,
    Redactor,
    copy_trajectory,
    trajectory_text_blobs,
)

pytestmark = pytest.mark.unit


def test_trajectory_blob_sink_redacts_text_bytes_before_addressing_them(tmp_path: Path) -> None:
    sink = RedactingBlobSink(BlobStore(tmp_path), Redactor(("fixture-token",), patterns=False))
    data = b"entry\0fixture-token\xff"
    expected = b"entry\0[REDACTED]\xff"
    ref = sink.put(data, media_type="text/plain")
    assert (tmp_path / ref.path).read_bytes() == expected
    assert ref.sha256 == f"sha256:{hashlib.sha256(expected).hexdigest()}"
    assert ref.size_bytes == len(expected)
    binary = sink.put(data, media_type="application/octet-stream")
    assert (tmp_path / binary.path).read_bytes() == data


def test_blob_ref_rejects_unsafe_or_mismatched_paths() -> None:
    digest = "sha256:" + "a" * 64
    ref = BlobRef(
        path=f"blobs/image/sha256-{'a' * 64}.png",
        media_type="image/png",
        size_bytes=3,
        sha256=digest,
    )
    assert ref.media_class is MediaClass.IMAGE
    for path in (
        "/tmp/blob.png",
        "../blobs/image/file.png",
        f"blobs/text/sha256-{'a' * 64}.png",
    ):
        with pytest.raises(ValidationError):
            BlobRef(
                path=path,
                media_type="image/png",
                size_bytes=3,
                sha256=digest,
            )


def test_exact_inline_boundary_stays_inline(tmp_path: Path) -> None:
    store = BlobStore(tmp_path)
    inline = store.text("x" * INLINE_TEXT_LIMIT)
    assert isinstance(inline, InlineText)
    external = store.text("x" * (INLINE_TEXT_LIMIT + 1))
    assert isinstance(external, BlobRef)
    assert external.path.startswith("blobs/text/")


def test_content_addressing_deduplicates_and_uses_safe_mime_extension(
    tmp_path: Path,
) -> None:
    store = BlobStore(tmp_path)
    first = store.put(b"\x89PNG", media_type="image/png")
    second = store.put(b"\x89PNG", media_type="image/png")
    assert first == second
    assert first.path.endswith(".png")
    assert len(list((tmp_path / "blobs" / "image").iterdir())) == 1


def test_concurrent_same_blob_writes_deduplicate_without_temporary_file_races(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = BlobStore(tmp_path)
    workers = 8
    ready = Barrier(workers)
    replace = recording.os.replace

    def replace_together(source: Path, target: Path) -> None:
        ready.wait(timeout=5)
        replace(source, target)

    monkeypatch.setattr(recording.os, "replace", replace_together)
    payload = b"shared image payload" * 1024
    with ThreadPoolExecutor(max_workers=workers) as executor:
        writes = [
            executor.submit(store.put, payload, media_type="image/png") for _ in range(workers)
        ]
        refs = [write.result() for write in writes]
    assert refs == [refs[0]] * workers
    assert (tmp_path / refs[0].path).read_bytes() == payload
    assert list((tmp_path / "blobs/image").iterdir()) == [tmp_path / refs[0].path]


def test_failed_blob_publication_removes_its_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_replace(source: Path, target: Path) -> None:
        raise OSError("publication failed")

    monkeypatch.setattr(recording.os, "replace", fail_replace)
    with pytest.raises(OSError, match="publication failed"):
        BlobStore(tmp_path).put(b"image", media_type="image/png")
    assert list((tmp_path / "blobs/image").iterdir()) == []


@pytest.mark.parametrize(
    ("media_type", "extension"),
    [
        ("audio/wav", "wav"),
        ("audio/mpeg", "mp3"),
        ("audio/mp4", "m4a"),
        ("audio/aac", "aac"),
        ("audio/ogg", "ogg"),
        ("audio/flac", "flac"),
        ("audio/webm", "webm"),
        ("audio/aiff", "aiff"),
    ],
)
def test_atif_audio_blobs_have_stable_extensions(
    tmp_path: Path, media_type: str, extension: str
) -> None:
    ref = BlobStore(tmp_path).put(b"recorded audio", media_type=media_type)
    assert ref.path.startswith("blobs/audio/")
    assert ref.path.endswith(f".{extension}")
    assert (tmp_path / ref.path).read_bytes() == b"recorded audio"


def test_media_classes_cover_large_payload_families() -> None:
    assert {item.value for item in MediaClass} == {
        "image",
        "audio",
        "video",
        "document",
        "text",
        "binary",
    }


def test_recording_verifies_referenced_blob_bytes(tmp_path: Path) -> None:
    recording = EpisodeRecording(tmp_path)
    ref = recording.blobs.put(b"payload", media_type="application/octet-stream")
    recording.trajectory_path.write_text(_trajectory(_attached(ref)))
    recording.verify_blob_references()
    (tmp_path / ref.path).write_bytes(b"changed")
    with pytest.raises(ValueError, match=r"size mismatch|digest mismatch"):
        recording.verify_blob_references()


def _trajectory(*steps: dict) -> str:
    builder = TrajectoryBuilder(trajectory_id="t", agent=agent_metadata(name="x", version="1"))
    for step in steps:
        builder.add(**{"source": "user", "content": "x", **step})
    return builder.build().to_jsonl().decode()


def test_copied_trajectory_brings_the_blobs_it_references(tmp_path: Path) -> None:
    source = EpisodeRecording(tmp_path / "source")
    image = source.blobs.put(b"\x89PNG", media_type="image/png")
    output = source.blobs.text("x" * (INLINE_TEXT_LIMIT + 1))
    assert isinstance(output, BlobRef)
    source.blobs.put(b"unreferenced", media_type="application/octet-stream")
    source.trajectory_path.write_text(
        _trajectory(
            {
                "source": "user",
                "content": [ContentPart(type="image", source=media_source(image))],
                "extensions": {ORBIT: {"attachments": [output.model_dump()]}},
            }
        )
    )

    copy = EpisodeRecording(tmp_path / "copy")
    copy_trajectory(source.directory, copy.directory)

    assert copy.trajectory_path.read_bytes() == source.trajectory_path.read_bytes()
    copy.verify_blob_references()
    blobs = (copy.directory / "blobs").rglob("*")
    copied = {path.relative_to(copy.directory).as_posix() for path in blobs if path.is_file()}
    assert copied == {image.path, output.path}


def test_reverification_publishes_the_exact_bytes_it_validated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = EpisodeRecording(tmp_path / "source")
    copy = EpisodeRecording(tmp_path / "copy")
    image = source.blobs.put(b"frame", media_type="image/png")
    current = _trajectory({"content": [ContentPart(type="image", source=media_source(image))]})
    source.trajectory_path.write_text(current)
    previous = _trajectory({"content": "prior"})
    copy.trajectory_path.write_text(previous)
    publish = BlobStore._publish

    def replace_source(store: BlobStore, relative: PurePosixPath, data: bytes) -> None:
        assert copy.trajectory_path.read_text() == previous
        source.trajectory_path.write_text(_trajectory({"content": "changed"}))
        publish(store, relative, data)

    monkeypatch.setattr(BlobStore, "_publish", replace_source)
    copy_trajectory(source.directory, copy.directory)
    assert copy.trajectory_path.read_text() == current
    copy.verify_blob_references()


def test_agent_paths_under_blobs_are_not_blob_references(tmp_path: Path) -> None:
    source = EpisodeRecording(tmp_path / "run" / "source")
    image = source.blobs.put(b"\x89PNG", media_type="image/png")
    (tmp_path / "run" / "outside.txt").write_text("not a blob")
    source.trajectory_path.write_text(
        _trajectory(
            {
                "source": "user",
                "content": [ContentPart(type="image", source=media_source(image))],
            },
            {
                "source": "agent",
                "content": "",
                "actions": [
                    Action(action_id="write", name="write", arguments={"path": "blobs/notes.txt"}),
                    Action(
                        action_id="read", name="read", arguments={"path": "blobs/../../outside.txt"}
                    ),
                ],
            },
        )
    )
    source.verify_blob_references()

    copy = EpisodeRecording(tmp_path / "later" / "run" / "copy")
    copy_trajectory(source.directory, copy.directory)
    copy.verify_blob_references()
    assert not (tmp_path / "later" / "run" / "outside.txt").exists()

    (source.directory / image.path).unlink()
    with pytest.raises(ValueError, match="missing blob reference"):
        source.verify_blob_references()


def _attached(*refs: BlobRef) -> dict:
    return {"extensions": {ORBIT: {"attachments": [ref.model_dump() for ref in refs]}}}


def test_verifier_stages_only_referenced_text_once_including_subagents(tmp_path: Path) -> None:
    store = BlobStore(tmp_path)
    log = store.put(b"output", media_type="text/plain")
    report = store.put(b'{"ok": true}', media_type="application/json")
    image = store.put(b"image", media_type="image/png")
    unrelated = store.put(b"ignored", media_type="text/plain")
    step = _attached(log, image)
    step["extensions"][ORBIT]["attachments"].extend([None, {}, {"path": 1}])
    child = TrajectoryBuilder(trajectory_id="sub", agent=agent_metadata(name="x", version="1"))
    child.add(source="user", content="sub", **_attached(report))
    builder = TrajectoryBuilder(trajectory_id="t", agent=agent_metadata(name="x", version="1"))
    builder.add(
        source="agent",
        actions=[
            Action(action_id="a", name="Agent", arguments=unrelated.model_dump(), **_attached(log))
        ],
        **step,
    )
    builder.link_child("sub", 1, "a")
    doc = builder.build(children=[child.build()])
    assert list(trajectory_text_blobs(doc.to_jsonl(), tmp_path)) == [
        (log.path, tmp_path / log.path),
        (report.path, tmp_path / report.path),
    ]


def test_reverify_withholds_unsafe_text_even_at_a_shared_path(tmp_path: Path) -> None:
    store = BlobStore(tmp_path)
    # UTF-16LE ASCII also decodes as UTF-8 with embedded NULs.
    data = "OK".encode("utf-16le")
    plain = store.put(data, media_type="text/plain")
    utf16 = store.put(data, media_type="text/plain; charset=utf-16le")
    assert plain.path == utf16.path
    invalid = store.put(b"unfinished: \xc3", media_type="text/plain")
    # Both the credential and the multibyte character straddle a read boundary.
    prefix = b"a" * (256 * 1024 - 1)
    secret = "fixture-credential"
    legacy = store.put(prefix + secret.encode(), media_type="text/plain")
    valid = store.put(prefix + "é".encode(), media_type="text/plain")
    doc = _trajectory(_attached(plain, legacy, valid), _attached(utf16, invalid)).encode()
    assert list(trajectory_text_blobs(doc, tmp_path, secrets=(secret,))) == [
        (valid.path, tmp_path / valid.path)
    ]


@pytest.mark.parametrize("defect", ["missing", "changed", "outside"])
def test_verifier_refuses_missing_changed_or_external_text_blobs(
    tmp_path: Path, defect: str
) -> None:
    episode = tmp_path / "episode"
    output = BlobStore(episode).put(b"tool output", media_type="text/plain")
    blob = episode / output.path
    if defect == "changed":
        blob.write_bytes(b"fake output")
    elif defect == "outside":
        outside = blob.rename(tmp_path / "outside")
        blob.symlink_to(outside)
    else:
        blob.unlink()

    with pytest.raises(ValueError, match="trajectory text blob"):
        list(trajectory_text_blobs(_trajectory(_attached(output)).encode(), episode))


def test_only_typed_media_and_attachments_are_blob_references(tmp_path: Path) -> None:
    source = EpisodeRecording(tmp_path / "source")
    payload = source.blobs.put(b"image", media_type="image/png")
    outside = tmp_path / "outside"
    outside.write_bytes(b"image")
    fake = "blobs/image/sha256-" + "a" * 64 + ".png"
    source.trajectory_path.write_text(
        _trajectory(
            {
                "source": "agent",
                "actions": [
                    Action(
                        action_id="a",
                        name="read",
                        arguments={"uri": fake, "path": fake, "media_type": "image/png"},
                        output=[ContentPart(type="image", source=media_source(payload))],
                    )
                ],
            }
        )
    )
    source.verify_blob_references()
    path = source.directory / payload.path
    path.unlink()
    path.symlink_to(outside)
    with pytest.raises(ValueError, match="outside episode"):
        source.verify_blob_references()
    with pytest.raises(ValueError, match="outside episode"):
        copy_trajectory(source.directory, tmp_path / "copy")
