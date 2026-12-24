"""The agent's trajectory, as the verifier received it."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

_TEXT_PATH = r"(blobs/text/sha256-([0-9a-f]{64})(?:\.[0-9a-z]{1,9})?)"
_PLAIN_TEXT = "text/plain; charset=utf-8"


@dataclass(frozen=True)
class Trajectory:
    """The agent's ATIF v2 trajectories document, root first.

    ``document`` is the assembled ATIF document, for Task code to read, condense and give a Judge
    as it sees fit. ``incomplete`` says why the trajectory is incomplete, or is None when
    it is complete: the agent was interrupted (``agent_interrupted``), its logs were not all
    copied (``collection_failed``), they could not be converted (``conversion_failed``),
    or some retained text could not be restored (``unresolved_text_blob``).
    """

    document: dict[str, Any]
    incomplete: str | None


def load_trajectory() -> Trajectory | None:
    """The agent's trajectory, or None where the episode recorded none, as when its agent
    never started. An oracle trajectory names the agent ``oracle`` and holds the
    instruction and any final message the solution produced.

    A validation round receives the trajectory up to the turn that ended; ``tests/``, all of
    it; ``orbit reverify``, its source episode's. Retained message and tool-result text
    is expanded in the returned document, including in subagent trajectories.
    """
    path = os.environ.get("ORBIT_TRAJECTORY_PATH")
    if not path:
        return None
    trajectory = Path(path)
    with trajectory.open("rb") as stream:
        document = _assemble(stream)
    root = document["trajectories"][0]["trajectory"]
    orbit = (root.get("extensions") or {}).get("orbit:trace") or {}
    if _inline_retained_text(document, trajectory.parent.resolve()):
        orbit["incomplete"] = True
        orbit["incomplete_reason"] = orbit.get("incomplete_reason") or "unresolved_text_blob"
        root["extensions"] = {**(root.get("extensions") or {}), "orbit:trace": orbit}
    incomplete = (
        str(orbit.get("incomplete_reason") or "incomplete") if orbit.get("incomplete") else None
    )
    return Trajectory(document, incomplete)


def _assemble(lines: Iterable[bytes]) -> dict[str, Any]:
    """Assemble the v2 JSONL records in the verifier without a host SDK dependency."""
    entries: dict[str, dict[str, Any]] = {}
    document: dict[str, Any] = {"sessions": [], "extensions": []}
    for index, line in enumerate(lines):
        record = json.loads(line)
        if not isinstance(record, dict):
            raise ValueError("expected an ATIF record")
        kind = record.get("type")
        if index == 0:
            meta = record.get("meta")
            if (
                kind != "meta"
                or not isinstance(meta, dict)
                or meta.get("schema_version") != "ATIF-v2.0"
                or meta.get("document_type") != "trajectories"
            ):
                raise ValueError("expected an ATIF v2 trajectories document")
            document["meta"] = meta
        elif kind in {"session", "extension"}:
            document[kind + "s"].append(record)
        elif kind == "trajectory":
            key = record.get("trajectory_id")
            if (
                not isinstance(key, str)
                or key in entries
                or not isinstance(record.get("trajectory"), dict)
            ):
                raise ValueError("invalid ATIF trajectory record")
            entries[key] = {**record, "steps": []}
        elif kind == "step":
            entry = entries.get(record.get("trajectory_id"))
            step = record.get("step")
            if (
                not entry
                or not isinstance(step, dict)
                or step.get("step_id") != len(entry["steps"]) + 1
            ):
                raise ValueError("invalid ATIF step record")
            entry["steps"].append(step)
        else:
            raise ValueError(f"unexpected ATIF record {kind!r}")
    if not entries or any(not entry["steps"] for entry in entries.values()):
        raise ValueError("empty ATIF trajectory")
    document["trajectories"] = list(entries.values())
    return document


def _text_fields(document: dict[str, Any]) -> Iterator[tuple[dict[str, Any], str]]:
    for entry in document["trajectories"]:
        for step in entry["steps"]:
            yield step, "content"
            for action in step.get("actions") or ():
                yield action, "output"


def _inline_retained_text(document: dict[str, Any], root: Path) -> bool:
    """Expand recorded attachments and report whether any text could not be restored."""
    unresolved = False

    @cache
    def read_text(path: str, digest: str) -> str | None:
        nonlocal unresolved
        target = (root / path).resolve()
        if not target.is_relative_to(root):
            raise ValueError(f"trajectory text blob outside its directory: {path}")
        if not target.exists():
            unresolved = True
            return None
        if not target.is_file():
            raise ValueError(f"trajectory text blob is not a file: {path}")
        data = target.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"trajectory text blob differs from its reference: {path}")
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            unresolved = True
            return None

    for node, field in _text_fields(document):
        orbit = (node.get("extensions") or {}).get("orbit:trace") or {}
        attachments = orbit.get("attachments") or []
        references: Counter[tuple[str, str]] = Counter()
        for ref in attachments:
            path = ref.get("path") if isinstance(ref, dict) else None
            if not isinstance(path, str) or not path.startswith("blobs/text/"):
                continue
            media_type = ref.get("media_type")
            if isinstance(media_type, str) and media_type:
                references[path, media_type] += 1
            else:
                unresolved = True
        if references and not _expand_content(node, field, references, read_text):
            unresolved = True
    return unresolved


def _expand_content(
    node: dict[str, Any],
    field: str,
    references: Counter[tuple[str, str]],
    read_text: Callable[[str, str], str | None],
) -> bool:
    content = node.get(field)
    if isinstance(content, str):
        fields = [(node, field)]
    elif isinstance(content, list):
        fields = [
            (part, "text")
            for part in content
            if isinstance(part, dict)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
        ]
    else:
        return False

    labels = {mime for _, mime in references}
    if _PLAIN_TEXT in labels:
        labels.add("large text")
    label_pattern = "|".join(re.escape(label) for label in sorted(labels))
    marker = re.compile(rf"\[({label_pattern}) retained at {_TEXT_PATH}\]")

    def reference(match: re.Match[str]) -> tuple[str, str]:
        label, path, _ = match.groups()
        return path, _PLAIN_TEXT if label == "large text" else label

    # Text can quote the exact marker of a real attachment. Count only markers that
    # agree with the recorded media type, and preserve indistinguishable occurrences.
    counts = Counter(reference(m) for obj, key in fields for m in marker.finditer(obj[key]))
    matched = {ref for ref, count in references.items() if counts[ref] == count}

    def replace(match: re.Match[str]) -> str:
        ref = reference(match)
        text = read_text(ref[0], match[3]) if ref in matched else None
        return match[0] if text is None else text

    for obj, key in fields:
        obj[key] = marker.sub(replace, obj[key])
    return len(matched) == len(references)
