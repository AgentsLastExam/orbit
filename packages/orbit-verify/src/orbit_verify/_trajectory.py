"""The agent's trajectory, as the verifier received it."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

_RETAINED_TEXT = re.compile(
    r"\[large text retained at (blobs/text/sha256-([0-9a-f]{64})(?:\.[0-9a-z]{1,9})?)\]"
)


@dataclass(frozen=True)
class Trajectory:
    """The agent's Harbor ATIF v1.8 trajectory, its subagents' embedded in it.

    ``document`` is the ATIF JSON object, for Task code to read, condense and give a Judge
    as it sees fit. ``incomplete`` says why the trajectory is incomplete, or is None when
    it is complete: the agent was interrupted (``agent_interrupted``), its logs were not all
    copied (``collection_failed``), they could not be converted (``conversion_failed``),
    or some retained text could not be restored (``unresolved_text_blob``).
    """

    document: dict[str, Any]
    incomplete: str | None


def load_trajectory() -> Trajectory | None:
    """The agent's trajectory, or None where the episode recorded none, as when its agent
    never started. An oracle's, as in calibration, holds the instruction and its final
    message, its agent named ``oracle``.

    A validation round receives the trajectory up to the turn that ended; ``tests/``, all of
    it; ``orbit reverify``, its source episode's. Retained message and tool-result text
    is expanded in the returned document, including in embedded subagent trajectories.
    """
    path = os.environ.get("ORBIT_TRAJECTORY_PATH")
    if not path:
        return None
    trajectory = Path(path)
    document = json.loads(trajectory.read_text(encoding="utf-8"))
    if not isinstance(document, dict) or not isinstance(document.get("steps"), list):
        raise ValueError(f"the trajectory is not an ATIF document: {path}")
    orbit = (document.get("extra") or {}).get("orbit") or {}
    if _inline_retained_text(document, trajectory.parent.resolve()):
        orbit["incomplete"] = True
        orbit["incomplete_reason"] = orbit.get("incomplete_reason") or "unresolved_text_blob"
        document["extra"] = {**(document.get("extra") or {}), "orbit": orbit}
    incomplete = (
        str(orbit.get("incomplete_reason") or "incomplete") if orbit.get("incomplete") else None
    )
    return Trajectory(document, incomplete)


def _text_fields(document: dict[str, Any]) -> Iterator[tuple[dict[str, Any], str]]:
    for step in document["steps"]:
        yield step, "message"
        for result in (step.get("observation") or {}).get("results") or ():
            yield result, "content"
    for child in document.get("subagent_trajectories") or []:
        yield from _text_fields(child)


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
        return data.decode("utf-8")

    for node, field in _text_fields(document):
        orbit = (node.get("extra") or {}).get("orbit") or {}
        attachments = orbit.get("attachments") or []
        paths = Counter(
            ref["path"]
            for ref in attachments
            if isinstance(ref, dict)
            and isinstance(ref.get("path"), str)
            and ref["path"].startswith("blobs/text/")
        )
        if paths and not _expand_content(node, field, paths, read_text):
            unresolved = True
    return unresolved


def _expand_content(
    node: dict[str, Any],
    field: str,
    paths: Counter[str],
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
        return True
    # Joined text parts can quote the exact marker of a real attachment. When the
    # record cannot distinguish those occurrences, leave that marker available for audit.
    counts = Counter(m[1] for obj, key in fields for m in _RETAINED_TEXT.finditer(obj[key]))
    ambiguous = {path for path in paths if counts[path] > paths[path]}

    def replace(match: re.Match[str]) -> str:
        path, digest = match.groups()
        text = read_text(path, digest) if path in paths and path not in ambiguous else None
        return match[0] if text is None else text

    for obj, key in fields:
        obj[key] = _RETAINED_TEXT.sub(replace, obj[key])
    return not ambiguous
