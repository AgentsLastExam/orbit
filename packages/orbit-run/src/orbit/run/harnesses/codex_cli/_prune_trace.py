"""Empty, while Codex runs, the rollout trace payload files Orbit's parser never reads.

Run in the Sandbox beside ``codex exec``, as the agent, by the framework's Python with the
standard library alone: ``python -I <this file> <trace root> <stop file>``.

Codex writes each payload file whole and closes it before it appends the ``trace.jsonl``
event that names it, and never opens it again. Every second this reads the events appended
to each bundle's ``trace.jsonl`` since it last looked, and truncates to nothing each payload
an event names that the parser does not read. Above all that is each model call's exact
request, which repeats the conversation so far and so would grow the trace with the square
of the calls. Once the stop file exists, written as ``codex exec`` exits, it makes a last
pass and ends; a run cut at its deadline ends with it, leaving the last second's payloads.

The parser reads a model call's response, and the invocation, runtime and result of a call
a code-mode script made (``trajectory._read_traces``). Only the paths a bundle's own
payloads have are touched, and nothing through a link: it runs as the agent, so a link the
agent made could only reach the agent's own files anyway.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import time
from collections.abc import Iterable

INTERVAL_SEC = 1.0
_PAYLOAD = re.compile(r"payloads/[0-9]+\.json")
#: The events of a script's call after it started, with the payload the parser reads.
_SCRIPT_CALL = {
    "tool_call_runtime_started": "runtime_payload",
    "tool_call_runtime_ended": "runtime_payload",
    "tool_call_ended": "result_payload",
}
#: Opens no link, and a special file without waiting on it.
_FLAGS = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)


class Bundle:
    """How far a bundle's events have been read, and what they left to do."""

    def __init__(self) -> None:
        self.offset = 0
        self.script_calls: set[str] = set()
        #: Unread payloads not yet emptied.
        self.pending: set[str] = set()


def watch(root: str, stop: str) -> None:
    bundles: dict[str, Bundle] = {}
    reported: set[str] = set()
    while True:
        stopping = os.path.lexists(stop)
        for failure in prune(root, bundles):
            if failure not in reported:
                reported.add(failure)
                print(f"orbit: could not prune Codex's rollout trace: {failure}", file=sys.stderr)
        if stopping:
            return
        time.sleep(INTERVAL_SEC)


def prune(root: str, bundles: dict[str, Bundle]) -> list[str]:
    """Empty the unread payloads that events appended below ``root`` since the last pass
    name; return what could not be read or emptied."""
    try:
        paths = [entry.path for entry in os.scandir(root) if entry.is_dir(follow_symlinks=False)]
    except FileNotFoundError:
        return []
    except OSError as exc:
        return [f"{root}: {exc}"]
    failed = []
    for path in paths:
        bundle = bundles.setdefault(path, Bundle())
        try:
            read(path, bundle)
            if not bundle.pending or not _directory(os.path.join(path, "payloads")):
                continue
        except OSError as exc:
            failed.append(f"{path}: {exc}")
            continue
        for payload in sorted(bundle.pending):
            try:
                empty(os.path.join(path, payload))
            except OSError as exc:
                failed.append(f"{path}/{payload}: {exc}")
            else:
                bundle.pending.discard(payload)
    return failed


def read(path: str, bundle: Bundle) -> None:
    """Add to ``bundle.pending`` the unread payloads of the complete events appended to its
    ``trace.jsonl``."""
    descriptor = _open(os.path.join(path, "trace.jsonl"), os.O_RDONLY)
    if descriptor is None:
        return
    with os.fdopen(descriptor, "rb") as stream:
        if os.fstat(stream.fileno()).st_size < bundle.offset:
            # Not Codex's doing, which only appends: read it again from its start.
            bundle.offset, bundle.script_calls = 0, set()
        stream.seek(bundle.offset)
        data = stream.read()
    # The last line may still be being written.
    complete = data[: data.rfind(b"\n") + 1]
    bundle.offset += len(complete)
    for line in complete.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        payload = event.get("payload") if isinstance(event, dict) else None
        if isinstance(payload, dict):
            bundle.pending |= unread(payload, bundle.script_calls)


def unread(payload: dict[str, object], script_calls: set[str]) -> set[str]:
    """The payloads an event names that the parser never reads."""
    kind = payload.get("type") if isinstance(payload.get("type"), str) else None
    call = str(payload.get("tool_call_id"))
    if kind == "inference_completed":
        kept = _paths([payload.get("response_payload")])
    elif kind == "tool_call_started" and _requester(payload) == "code_cell":
        script_calls.add(call)
        kept = _paths([payload.get("invocation_payload")])
    elif kind in _SCRIPT_CALL and call in script_calls:
        kept = _paths([payload.get(_SCRIPT_CALL[kind])])
    else:
        kept = set()
    return _paths(payload.values()) - kept


def empty(path: str) -> None:
    descriptor = _open(path, os.O_WRONLY)
    if descriptor is not None:
        try:
            if os.fstat(descriptor).st_size:
                os.ftruncate(descriptor, 0)
        finally:
            os.close(descriptor)


def _requester(payload: dict[str, object]) -> object:
    requester = payload.get("requester")
    return requester.get("type") if isinstance(requester, dict) else None


def _paths(values: Iterable[object]) -> set[str]:
    """The bundle payload paths that an event's field values name, one or a list each."""
    return {
        path
        for value in values
        for ref in (value if isinstance(value, list) else (value,))
        if isinstance(ref, dict)
        and isinstance(path := ref.get("path"), str)
        and _PAYLOAD.fullmatch(path)
    }


def _directory(path: str) -> bool:
    """Whether ``path`` is a directory itself, not a link or other reparse point to one."""
    try:
        status = os.lstat(path)
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(status.st_mode) and not getattr(status, "st_reparse_tag", 0)


def _open(path: str, flags: int) -> int | None:
    """A descriptor of the regular file at ``path``; None for anything else or nothing."""
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return None
        descriptor = os.open(path, flags | _FLAGS)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        return None
    return descriptor


if __name__ == "__main__":
    watch(sys.argv[1], sys.argv[2])
