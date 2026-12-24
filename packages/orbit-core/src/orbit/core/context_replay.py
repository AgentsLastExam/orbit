"""Replay ATIF context boundaries without editing any recorded step."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from itertools import groupby

from atif.v2 import CompactionInfo, Step

REMOVE_IMAGES = "orbit:remove_images"


def _ranges(ids: Iterable[int]) -> list[tuple[int, int]]:
    result = []
    for _, group in groupby(enumerate(sorted(set(ids))), key=lambda pair: pair[1] - pair[0]):
        values = [value for _, value in group]
        result.append((values[0], values[-1]))
    return result


def remove_images(ids: Iterable[int]) -> list[CompactionInfo]:
    return [
        CompactionInfo(
            trigger="pruning", boundary=REMOVE_IMAGES, step_id_start=start, step_id_end=end
        )
        for start, end in _ranges(ids)
    ]


def replace_prefix(prefix: Sequence[Step], summary: str | None) -> list[CompactionInfo]:
    """Plan a prefix update. None denotes a provider boundary with hidden state."""
    if not prefix or (summary is not None and not summary.strip()):
        raise ValueError("a replacement needs a prefix and a nonempty summary")
    ranges = _ranges(step.step_id for step in prefix)
    first = prefix[0].step_id
    head = next(pair for pair in ranges if pair[0] <= first <= pair[1])
    return [
        CompactionInfo(boundary="truncate", step_id_start=start, step_id_end=end)
        for start, end in ranges
        if (start, end) != head
    ] + [
        CompactionInfo(
            boundary="replace", step_id_start=head[0], step_id_end=head[1], summary=summary
        )
    ]


def _without_images(step: Step) -> Step | None:
    parts = [part for part in step.content if part.type != "image"]
    actions = [
        a.model_copy(update={"output": [p for p in a.output if p.type != "image"]})
        for a in step.actions
    ]
    if not parts and not actions and step.content:
        return None
    return step.model_copy(update={"content": parts, "actions": actions})


def active_context(steps: Iterable[Step]) -> list[Step]:
    """Return the effective history in context order, retaining original step IDs.

    A native log can attest to compaction without disclosing the replaced range or
    plaintext summary. Refuse exact replay at that point.
    """
    active: list[Step] = []
    for step in steps:
        apply_context_step(active, step)
    return active


def apply_context_step(active: list[Step], step: Step) -> None:
    """Advance the active prefix without mutating any step or prior snapshot."""
    info = step.compaction
    if info is None:
        active.append(step)
        return
    boundary = info.boundary
    if boundary not in {"append", "replace", "truncate", REMOVE_IMAGES}:
        raise ValueError(f"unknown context boundary at step {step.step_id}")
    if boundary in {"append", "replace"} and not (info.summary or "").strip():
        raise ValueError(f"opaque summary at step {step.step_id}")
    if boundary == "append":
        active.append(step)
        return
    start, end = info.step_id_start, info.step_id_end
    if start is None or end is None or not 1 <= start <= end < step.step_id:
        raise ValueError(f"unresolved compaction range at step {step.step_id}")
    remaining = []
    replaced = False
    for item in active:
        if not start <= item.step_id <= end:
            remaining.append(item)
        elif boundary == REMOVE_IMAGES:
            if (clean := _without_images(item)) is not None:
                remaining.append(clean)
        elif boundary == "replace":
            replaced = True
    if boundary == "replace":
        if not replaced:
            raise ValueError(f"replacement has no active target at step {step.step_id}")
        remaining.insert(0, step)
    active[:] = remaining
