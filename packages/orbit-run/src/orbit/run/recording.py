"""Small durable recording primitives shared by episode artifacts."""

from __future__ import annotations

import codecs
import contextvars
import hashlib
import json
import logging
import mimetypes
import os
import re
import threading
from collections import defaultdict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from email.message import Message
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile
from typing import Any, Literal

from pydantic import BaseModel

from orbit.core.blob import (
    BlobRef,
    BlobSink,
    BlobText,
    InlineText,
    InlineTextOrBlob,
    MediaClass,
    media_class_for,
)
from orbit.core.episode import EventSink
from orbit.core.lock import RunLock
from orbit.core.result import ResultRecord
from orbit.core.sandbox import ExecResult
from orbit.core.trace import (
    CommandFinished,
    CommandStarted,
    ExecutionEvent,
    ExecutionLog,
    PartialOutputRecovered,
    TransportEvent,
)
from orbit.core.trajectory import ORBIT, AtifTrajectory

__all__ = [
    "INLINE_TEXT_LIMIT",
    "BlobStore",
    "CommandRecorder",
    "EpisodeRecording",
    "JsonlWriter",
    "RedactingBlobSink",
    "Redactor",
    "allows_utf8_charset",
    "atomic_write_json",
    "copy_trajectory",
    "execution_logging",
    "install_execution_handler",
    "redact_files",
    "trajectory_text_blobs",
    "valid_trajectory_text",
    "write_trajectory",
]

INLINE_TEXT_LIMIT = 16 * 1024

_EXTENSIONS = {
    "application/json": "json",
    "application/pdf": "pdf",
    "audio/aac": "aac",
    "audio/aiff": "aiff",
    "audio/flac": "flac",
    "audio/mp4": "m4a",
    "audio/mpeg": "mp3",
    "audio/ogg": "ogg",
    "audio/wav": "wav",
    "audio/webm": "webm",
    "image/gif": "gif",
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "text/plain": "txt",
}
# The layout BlobStore.put writes. Only such a path is a blob reference: a tool call's
# arguments may hold any ``path``.
_BLOB_PATH = re.compile(
    rf"blobs/(?:{'|'.join(item.value for item in MediaClass)})/sha256-[0-9a-f]{{64}}"
    r"(?:\.[0-9a-z]{1,9})?"
)

_LOG_CONTEXT: contextvars.ContextVar[tuple[EventSink, str, str | None, str, Redactor] | None] = (
    contextvars.ContextVar("orbit_execution_context", default=None)
)
_HANDLER_LOCK = threading.Lock()


def atomic_write_json(
    path: Path,
    value: BaseModel | dict[str, Any],
    *,
    sort_keys: bool = True,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (
        value.model_dump(mode="json", exclude_none=True) if isinstance(value, BaseModel) else value
    )
    temporary = path.with_name(f".{path.name}.tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, sort_keys=sort_keys, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def write_trajectory(path: Path, trajectory: AtifTrajectory) -> None:
    _publish_trajectory(path, trajectory.to_jsonl())


def _publish_trajectory(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    try:
        with temporary.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class JsonlWriter:
    """Serialized complete-line appends with monotonic sequence assignment."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(exist_ok=True)
        self._lock = threading.Lock()
        self._next_seq = self._existing_next_seq()

    def _existing_next_seq(self) -> int:
        if not self.path.exists():
            return 0
        last = -1
        with self.path.open("rb") as handle:
            for raw in handle:
                if not raw.endswith(b"\n"):
                    break
                try:
                    record = json.loads(raw)
                except json.JSONDecodeError:
                    break
                if isinstance(record, dict) and isinstance(record.get("seq"), int):
                    last = max(last, record["seq"])
        return last + 1

    def append(self, payload: dict[str, Any], *, durable: bool = False) -> int:
        with self._lock:
            seq = self._next_seq
            self._next_seq += 1
            record = {**payload, "seq": seq}
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()
                if durable:
                    os.fsync(handle.fileno())
            return seq


class EventRecorder:
    """Validate a typed event, then let the file writer own its sequence."""

    def __init__(self, path: Path, kind: str) -> None:
        self._writer = JsonlWriter(path)
        self.kind = kind

    @property
    def path(self) -> Path:
        return self._writer.path

    def append(
        self,
        event: TransportEvent | ExecutionEvent | BaseModel | dict[str, Any],
        *,
        durable: bool = False,
    ) -> int:
        payload = (
            event.model_dump(mode="json", exclude_none=True)
            if isinstance(event, BaseModel)
            else dict(event)
        )
        payload.pop("seq", None)
        return self._writer.append(payload, durable=durable)


class BlobStore:
    """Content-addressed immutable payload storage within one episode."""

    def __init__(self, episode_dir: Path) -> None:
        self.episode_dir = episode_dir

    def put(self, data: bytes, *, media_type: str, complete: bool = True) -> BlobRef:
        digest = hashlib.sha256(data).hexdigest()
        media_class = media_class_for(media_type)
        extension = _safe_extension(media_type)
        name = f"sha256-{digest}" + (f".{extension}" if extension else "")
        relative = PurePosixPath("blobs", media_class.value, name)
        self._publish(relative, data)
        return BlobRef(
            path=relative.as_posix(),
            media_type=media_type,
            size_bytes=len(data),
            sha256=f"sha256:{digest}",
            complete=complete,
        )

    def text(self, text: str, *, complete: bool = True) -> InlineText | BlobRef:
        data = text.encode("utf-8")
        if len(data) <= INLINE_TEXT_LIMIT:
            return InlineText(inline=text, size_bytes=len(data), complete=complete)
        return self.put(data, media_type="text/plain; charset=utf-8", complete=complete)

    def partial_path(self, execution_id: str, stream: str) -> Path:
        if not execution_id or not execution_id.replace("-", "").replace("_", "").isalnum():
            raise ValueError("unsafe execution ID")
        if stream not in {"stdout", "stderr"}:
            raise ValueError("stream must be stdout or stderr")
        path = self.episode_dir / "blobs" / ".partial" / f"{execution_id}.{stream}.partial"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def _publish(self, relative: PurePosixPath, data: bytes) -> None:
        target = self.episode_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            return
        temporary: Path | None = None
        try:
            with NamedTemporaryFile(
                dir=target.parent, prefix=f".{target.name}.", suffix=".tmp", delete=False
            ) as stream:
                temporary = Path(stream.name)
                stream.write(data)
            os.replace(temporary, target)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def scoring_trajectory(episode: Path, scored_round: int | None) -> Path | None:
    """The trajectory of the work being scored. Only a whole episode may lack one."""
    if scored_round is not None:
        return episode / "validation" / str(scored_round) / "trajectory.jsonl"
    trajectory = episode / "trajectory.jsonl"
    return trajectory if trajectory.is_file() else None


def copy_trajectory(source: Path, destination: Path, *, scored_round: int | None = None) -> None:
    """Copy one episode's trajectory into another with every blob it references.

    The blobs are published first, as new ones are, so the copy never points at a payload
    that is missing or torn.
    """
    # A submission has its own trajectory, but its blobs still live at the episode root.
    trajectory = scoring_trajectory(source, scored_round)
    if trajectory is None:
        return
    blobs = BlobStore(destination)
    document = trajectory.read_bytes()
    for reference in _blob_references(AtifTrajectory.from_jsonl(document)):
        relative = PurePosixPath(reference["path"])
        blobs._publish(relative, _read_blob(source, reference))
    _publish_trajectory(destination / "trajectory.jsonl", document)


def _trajectory_text_refs(document: AtifTrajectory) -> Iterator[BlobRef]:
    for entry in document.trajectories:
        for step in entry.steps:
            for node in (step, *step.actions):
                orbit = (node.extensions or {}).get(ORBIT) or {}
                for ref in orbit.get("attachments") or ():
                    path = ref.get("path") if isinstance(ref, dict) else None
                    if isinstance(path, str) and path.startswith("blobs/text/"):
                        yield BlobRef.model_validate(ref)


def allows_utf8_charset(media_type: str) -> bool:
    """An absent charset uses UTF-8. Every explicit charset must agree."""
    if ";" not in media_type:
        return True
    header = Message()
    header["Content-Type"] = media_type
    return all(
        isinstance(value, str) and value.lower() in {"utf-8", "utf8"}
        for key, value in header.get_params()[1:]
        if key == "charset"
    )


def valid_trajectory_text(chunks: Iterable[bytes], *, secrets: tuple[str, ...] = ()) -> bool:
    """Check UTF-8 and any configured credentials, including across chunk boundaries."""
    decoder = codecs.getincrementaldecoder("utf-8")()
    overlap = max(map(len, secrets), default=0)
    tail = ""
    try:
        for chunk in chunks:
            text = tail + decoder.decode(chunk)
            if any(secret and secret in text for secret in secrets):
                return False
            if overlap:
                tail = text[-overlap:]
        decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        return False
    return True


def trajectory_text_blobs(
    trajectory: bytes, episode_dir: Path, *, secrets: tuple[str, ...] = ()
) -> Iterator[tuple[str, Path]]:
    """Locate verified UTF-8 text in the episode, including nested validation records."""
    root = episode_dir.resolve()
    references: dict[str, list[BlobRef]] = defaultdict(list)
    for ref in _trajectory_text_refs(AtifTrajectory.from_jsonl(trajectory)):
        references[ref.path].append(ref)

    for path, refs in references.items():
        target = (root / path).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise ValueError(f"missing or unsafe trajectory text blob: {path}")
        with target.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            digest = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
            if any(size != ref.size_bytes or digest != ref.sha256 for ref in refs):
                raise ValueError(f"trajectory text blob differs from its reference: {path}")
            if not all(allows_utf8_charset(ref.media_type) for ref in refs):
                continue
            # Withhold older blobs that still contain credentials. Editing them would
            # invalidate the digest in the recorded trajectory.
            stream.seek(0)
            chunks = iter(lambda: stream.read(256 * 1024), b"")
            if not valid_trajectory_text(chunks, secrets=secrets):
                continue
        yield path, target


class Redactor:
    """Remove framework-managed credentials before execution text reaches disk.

    ``patterns`` also removes anything shaped like a bearer token or provider key, which suits
    diagnostics; a record of what the agent saw or wrote loses only the known values.
    """

    def __init__(self, secrets: tuple[str, ...] = (), *, patterns: bool = True) -> None:
        self.secrets = tuple(sorted((value for value in secrets if value), key=len, reverse=True))
        self.patterns = patterns

    def __call__(self, text: str) -> str:
        for secret in self.secrets:
            text = text.replace(secret, "[REDACTED]")
        if not self.patterns:
            return text
        text = re.sub(
            r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}",
            "Bearer [REDACTED]",
            text,
        )
        return re.sub(r"\bsk-[A-Za-z0-9_-]{8,}", "sk-[REDACTED]", text)

    def json(self, value: Any) -> Any:
        """A JSON value with every string in it redacted, keys included."""
        if isinstance(value, str):
            return self(value)
        if isinstance(value, dict):
            return {self(key): self.json(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.json(item) for item in value]
        return value


class RedactingBlobSink:
    """Wrap a :class:`BlobSink` so text payloads are redacted before hashing and storage."""

    def __init__(self, blobs: BlobSink, redactor: Redactor) -> None:
        self._blobs = blobs
        self._redactor = redactor

    def put(self, data: bytes, *, media_type: str, complete: bool = True) -> BlobRef:
        if media_class_for(media_type) is MediaClass.TEXT:
            text = data.decode("utf-8", errors="surrogateescape")
            redacted = self._redactor(text)
            if redacted != text:
                data = redacted.encode("utf-8", errors="surrogateescape")
        return self._blobs.put(data, media_type=media_type, complete=complete)

    def text(self, text: str, *, complete: bool = True) -> InlineText | BlobRef:
        return self._blobs.text(self._redactor(text), complete=complete)

    def partial_path(self, execution_id: str, stream: str) -> Path:
        return self._blobs.partial_path(execution_id, stream)


def redact_files(root: Path, redactor: Redactor) -> None:
    """Redact every text file below ``root`` in place; binary files are left alone."""
    if not root.is_dir():
        return
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        data = path.read_bytes()
        if b"\0" in data:
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        redacted = redactor(text)
        if redacted != text:
            temporary = path.with_name(f".{path.name}.redacted")
            temporary.write_text(redacted, encoding="utf-8")
            os.replace(temporary, path)


class _RedactedStream:
    def __init__(self, path: Path, redactor: Redactor) -> None:
        self.path = path
        self.redactor = redactor
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.pending = ""
        self.tail_chars = max([512, *(len(secret) + 1 for secret in redactor.secrets)])

    def write(self, data: bytes) -> None:
        combined = self.pending + self.decoder.decode(data)
        if len(combined) <= self.tail_chars:
            self.pending = combined
            return
        ready, self.pending = combined[: -self.tail_chars], combined[-self.tail_chars :]
        self._append(self.redactor(ready))

    def finish(self) -> None:
        self._append(self.redactor(self.pending + self.decoder.decode(b"", final=True)))
        self.pending = ""

    def _append(self, text: str) -> None:
        if not text:
            return
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()


class CommandRecorder:
    """Stream one framework/task command into a durable terminal execution record."""

    def __init__(
        self,
        *,
        execution: EventSink,
        blobs: BlobStore,
        episode_id: str,
        phase: str,
        component: str,
        execution_id: str,
        actor: Literal["framework", "task"],
        argv: list[str],
        cwd: str | None = None,
        secrets: tuple[str, ...] = (),
    ) -> None:
        self.execution = execution
        self.blobs = blobs
        self.episode_id = episode_id
        self.phase = phase
        self.component = component
        self.execution_id = execution_id
        self.redactor = Redactor(secrets)
        self.streams = {
            name: _RedactedStream(blobs.partial_path(execution_id, name), self.redactor)
            for name in ("stdout", "stderr")
        }
        self.execution.append(
            CommandStarted(
                episode_id=episode_id,
                phase=phase,
                component=component,
                execution_id=execution_id,
                actor=actor,
                argv=argv,
                cwd=cwd,
            ),
            durable=True,
        )

    async def write(self, stream: Literal["stdout", "stderr"], data: bytes) -> None:
        self.streams[stream].write(data)

    def finish(
        self,
        result: ExecResult,
        *,
        outcome: Literal["succeeded", "failed", "timed_out", "cancelled"] | None = None,
    ) -> None:
        for stream in self.streams.values():
            stream.finish()
        actual = outcome or (
            "timed_out" if result.timed_out else "succeeded" if result.exit_code == 0 else "failed"
        )
        complete = actual not in {"timed_out", "cancelled"}
        stdout = self._finalize("stdout", result.stdout, complete=complete)
        stderr = self._finalize("stderr", result.stderr, complete=complete)
        self.execution.append(
            CommandFinished(
                episode_id=self.episode_id,
                phase=self.phase,
                component=self.component,
                level="info" if actual == "succeeded" else "error",
                execution_id=self.execution_id,
                outcome=actual,
                exit_code=result.exit_code,
                duration_ms=result.duration_ms,
                stdout=stdout,
                stderr=stderr,
                truncated=result.truncated,
            ),
            durable=True,
        )

    def _finalize(
        self, stream: Literal["stdout", "stderr"], preview: str, *, complete: bool
    ) -> InlineTextOrBlob:
        path = self.blobs.partial_path(self.execution_id, stream)
        if path.exists():
            text = path.read_text(encoding="utf-8", errors="replace")
            path.unlink()
        else:
            text = self.redactor(preview)
        retained = self.blobs.text(text, complete=complete)
        return BlobText(blob=retained) if isinstance(retained, BlobRef) else retained


class _ExecutionHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        bound = _LOG_CONTEXT.get()
        if bound is None:
            return
        sink, episode_id, phase, component, redactor = bound
        sink.append(
            ExecutionLog(
                episode_id=episode_id,
                phase=phase,
                component=component,
                level=_level(record.levelno),
                message=redactor(record.getMessage()),
                data=getattr(record, "orbit_data", {}),
            )
        )


def install_execution_handler() -> None:
    logger = logging.getLogger("orbit.execution")
    with _HANDLER_LOCK:
        if any(isinstance(handler, _ExecutionHandler) for handler in logger.handlers):
            return
        logger.addHandler(_ExecutionHandler())
        logger.setLevel(logging.DEBUG)
        logger.propagate = False


@contextmanager
def execution_logging(
    sink: EventSink,
    *,
    episode_id: str,
    phase: str | None,
    component: str,
    secrets: tuple[str, ...] = (),
):
    install_execution_handler()
    token = _LOG_CONTEXT.set((sink, episode_id, phase, component, Redactor(secrets)))
    try:
        yield
    finally:
        _LOG_CONTEXT.reset(token)


class EpisodeRecording:
    """Own the canonical artifact paths and writers for one episode."""

    def __init__(self, episode_dir: Path) -> None:
        self.directory = episode_dir
        self.directory.mkdir(parents=True, exist_ok=True)
        self.transport = EventRecorder(self.directory / "trace.transport.jsonl", "transport")
        self.execution = EventRecorder(self.directory / "trace.execution.jsonl", "execution")
        self.blobs = BlobStore(self.directory)
        self._cleanup_temps()
        self._recover_partials()

    @property
    def trajectory_path(self) -> Path:
        return self.directory / "trajectory.jsonl"

    @property
    def result_path(self) -> Path:
        return self.directory / "result.json"

    @property
    def verification_path(self) -> Path:
        return self.directory / "verification.json"

    @property
    def lock_path(self) -> Path:
        return self.directory / "lock.json"

    def write_trajectory(self, trajectory: AtifTrajectory) -> None:
        write_trajectory(self.trajectory_path, trajectory)

    def write_result(self, result: ResultRecord) -> None:
        atomic_write_json(self.result_path, result)

    def write_verification(self, result: dict[str, Any]) -> None:
        atomic_write_json(self.verification_path, result, sort_keys=False)

    def write_lock(self, lock: RunLock) -> None:
        atomic_write_json(self.lock_path, lock)

    def verify_blob_references(self) -> None:
        """Fail finalization if canonical records point at missing or changed payloads."""
        documents: list[Any] = []
        if self.trajectory_path.is_file():
            documents.append(AtifTrajectory.from_jsonl(self.trajectory_path.read_bytes()))
        if self.verification_path.is_file():
            documents.append(json.loads(self.verification_path.read_text()))
        for path in (self.transport.path, self.execution.path):
            if path.is_file():
                with path.open(encoding="utf-8") as handle:
                    documents.extend(json.loads(line) for line in handle if line.endswith("\n"))
        for document in documents:
            for reference in _blob_references(document):
                _read_blob(self.directory, reference)

    def _recover_partials(self) -> None:
        root = self.directory / "blobs" / ".partial"
        if not root.is_dir():
            return
        for path in sorted(root.glob("*.partial")):
            name = path.name.removesuffix(".partial")
            execution_id, separator, stream = name.rpartition(".")
            if not separator or stream not in {"stdout", "stderr"}:
                continue
            ref = self.blobs.put(
                path.read_bytes(),
                media_type="text/plain; charset=utf-8",
                complete=False,
            )
            path.unlink()
            self.execution.append(
                PartialOutputRecovered(
                    episode_id=self.directory.name,
                    phase=None,
                    component="recording-recovery",
                    level="warning",
                    execution_id=execution_id,
                    stream=stream,
                    output=BlobText(blob=ref),
                ),
                durable=True,
            )

    def _cleanup_temps(self) -> None:
        root = self.directory / "blobs"
        if not root.is_dir():
            return
        for path in root.rglob("*.tmp"):
            path.unlink()


def _safe_extension(media_type: str) -> str | None:
    normalized = media_type.partition(";")[0].strip().lower()
    if normalized in _EXTENSIONS:
        return _EXTENSIONS[normalized]
    guessed = mimetypes.guess_extension(normalized, strict=True)
    if guessed:
        suffix = guessed.removeprefix(".").lower()
        if suffix.isalnum() and len(suffix) <= 9:
            return suffix
    return None


def _level(value: int) -> Literal["debug", "info", "warning", "error"]:
    if value >= logging.ERROR:
        return "error"
    if value >= logging.WARNING:
        return "warning"
    if value >= logging.INFO:
        return "info"
    return "debug"


def _read_blob(directory: Path, reference: dict[str, Any]) -> bytes:
    path = reference["path"]
    target = (directory / path).resolve()
    if not target.is_relative_to(directory.resolve()):
        raise ValueError(f"blob outside episode directory: {path}")
    if not target.is_file():
        raise ValueError(f"missing blob reference {path}")
    data = target.read_bytes()
    if "size_bytes" in reference and len(data) != reference["size_bytes"]:
        raise ValueError(f"blob size mismatch for {path}")
    if (
        "sha256" in reference
        and f"sha256:{hashlib.sha256(data).hexdigest()}" != reference["sha256"]
    ):
        raise ValueError(f"blob digest mismatch for {path}")
    return data


def _blob_references(value: Any) -> Iterator[dict[str, Any]]:
    if isinstance(value, AtifTrajectory):
        # Tool arguments and model output JSON are arbitrary user data.
        for entry in value.trajectories:
            for step in entry.steps:
                for node in (step, *step.actions):
                    orbit = (node.extensions or {}).get(ORBIT) or {}
                    yield from _blob_references(orbit.get("attachments"))
                for parts in (step.content, *(action.output for action in step.actions)):
                    for part in parts:
                        source = part.source
                        if source is None:
                            continue
                        if not source.uri or not _BLOB_PATH.fullmatch(source.uri):
                            raise ValueError("expected an episode-local media blob")
                        yield BlobRef(
                            path=source.uri,
                            sha256=(source.digest or "").removeprefix("urn:"),
                            media_type=source.media_type,
                            size_bytes=source.size_bytes,
                        ).model_dump()
    elif isinstance(value, dict):
        path = value.get("path")
        if isinstance(path, str) and _BLOB_PATH.fullmatch(path):
            yield value
        for child in value.values():
            yield from _blob_references(child)
    elif isinstance(value, list):
        for child in value:
            yield from _blob_references(child)
