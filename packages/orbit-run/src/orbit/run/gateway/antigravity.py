"""Native Antigravity subscription RPCs, carried by the original CLI through ACP.

The client keeps its native envelope. Only the inner Gemini response participates in
usage accounting, while the exact outer bytes reach the client and replay storage.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from typing import Any

from orbit.run.gateway import gemini
from orbit.run.gateway.session import CallUsage

# These are read-only account initialization calls made by the pinned native CLI.
# Account creation, settings writes, uploads, and all unrecognized RPCs stay closed.
BOOTSTRAP_METHODS = frozenset(
    {
        "loadCodeAssist",
        "fetchAvailableModels",
        "fetchAdminControls",
        "fetchUserInfo",
        "retrieveUserQuotaSummary",
        "listExperiments",
    }
)
MAX_BOOTSTRAP_BYTES = 1024 * 1024

refusal_body = gemini.refusal_body
policy_body = gemini.policy_body
MAX_REQUEST_BYTES = gemini.MAX_REQUEST_BYTES


def response(payload: dict[str, Any]) -> dict[str, Any]:
    """Unwrap only responses; an outer error must never become a successful inner reply."""
    if "error" in payload:
        return payload
    inner = payload.get("response")
    return inner if isinstance(inner, dict) else payload


def _events(chunks: list[bytes]) -> Iterator[dict[str, Any]]:
    for line in b"".join(chunks).splitlines():
        if not line.startswith(b"data:"):
            continue
        try:
            parsed = json.loads(line[5:])
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(parsed, dict):
            yield response(parsed)


def extract_usage(payload: dict[str, Any]) -> tuple[CallUsage, str | None]:
    return gemini.extract_usage(response(payload))


def usage_from_stream(chunks: list[bytes]) -> tuple[CallUsage, str | None]:
    usage, stop = CallUsage(), None
    for event in _events(chunks):
        observed, reason = gemini.extract_usage(event)
        if "usageMetadata" in event:
            usage = observed
        stop = reason or stop
    return usage, stop


def stream_completed(chunks: list[bytes]) -> bool:
    completed = False
    for event in _events(chunks):
        if "error" in event:
            return False
        _, stop = gemini.extract_usage(event)
        completed = completed or stop is not None
    return completed


def stream_error(chunks: list[bytes]) -> dict[str, Any] | None:
    return next((event for event in _events(chunks) if "error" in event), None)


def quota(error: dict[str, Any], headers: Mapping[str, str]) -> bool:
    return gemini.quota(response(error), headers)


def web_tools(payload: dict[str, Any]) -> list[str]:
    inner = payload.get("request")
    return gemini.web_tools(inner if isinstance(inner, dict) else payload)


def project(payload: dict[str, Any]) -> str | None:
    value = payload.get("cloudaicompanionProject")
    if isinstance(value, dict):
        value = value.get("id")
    return value if isinstance(value, str) and value else None
