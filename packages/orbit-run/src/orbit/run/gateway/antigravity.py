"""The ``antigravity`` dialect: agy's native RPCs, which its personal Google login serves.

Each call wraps a Gemini request in a native envelope. The Gateway imposes the run's model,
at the effort the envelope names, and the account's project; only the inner Gemini response
takes part in usage accounting, while the exact outer bytes reach the client and replay
storage.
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

#: Inference methods, and whether each streams.
METHODS = gemini.METHODS
#: The client's own headers the native service receives, beside the Host's authorization.
FORWARDED_HEADERS = frozenset({"user-agent", "content-type", "accept"})
#: The envelope fields a client may set; the Gateway sets the model and project.
_ENVELOPE = frozenset({"requestId", "requestType", "userAgent"})
#: The efforts at which the native catalog names a model, as ``<model>-<effort>``.
EFFORTS = frozenset({"none", "low", "medium", "high", "xhigh", "max"})

refusal_body = gemini.refusal_body
policy_body = gemini.policy_body
MAX_REQUEST_BYTES = gemini.MAX_REQUEST_BYTES


def upstream_model(requested: object, model: str) -> str:
    """The catalog entry of ``model`` at the effort the client's ``requested`` entry names."""
    effort = requested.rpartition("-")[2] if isinstance(requested, str) else ""
    return f"{model}-{effort}" if effort in EFFORTS else model


def inference_request(
    payload: dict[str, Any], *, model: str, project: str
) -> dict[str, Any] | None:
    """The envelope sent upstream, with the run's ``model`` and the account's project.

    ``None`` where the client's envelope holds no request object.
    """
    inner = payload.get("request")
    if not isinstance(inner, dict):
        return None
    return {
        **{key: value for key, value in payload.items() if key in _ENVELOPE},
        "model": upstream_model(payload.get("model"), model),
        "project": project,
        "request": {key: value for key, value in inner.items() if key != "model"},
    }


def bootstrap_request(method: str, payload: dict[str, Any], project: str | None) -> dict[str, Any]:
    """A startup call's body: its metadata to look the account up, then only the project."""
    if method == "loadCodeAssist":
        metadata = payload.get("metadata")
        return {"metadata": metadata if isinstance(metadata, dict) else {}}
    return {"project": project}


def bootstrap_reply(method: str, reply: dict[str, Any], model: str) -> dict[str, Any]:
    """A startup reply as the client sees it: the model catalog holds only ``model``'s
    entries."""
    if method == "fetchAvailableModels" and isinstance(reply.get("models"), dict):
        entries = {k: v for k, v in reply["models"].items() if upstream_model(k, model) == k}
        return {**reply, "models": entries}
    return reply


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
