"""The Anthropic Messages dialect.

Everything dialect-specific lives here so the server stays about sessions, limits and
tracing. Adding a second dialect means adding a module beside this one, not editing the
server.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from orbit.run.gateway import DEEPSEEK_WEB_TOOLS
from orbit.run.gateway.session import CallUsage

__all__ = [
    "MAX_REQUEST_BYTES",
    "extract_usage",
    "policy_body",
    "quota",
    "refusal_body",
    "stream_completed",
    "stream_error",
    "usage_from_stream",
    "web_tools",
]

#: The largest request body the Messages API accepts: 128 MB.
MAX_REQUEST_BYTES = 128 * 1024 * 1024

#: Server tool types that reach the network from the provider's side, by family: every
#: version of web search and web fetch, such as ``web_search_20260209``, starts with its
#: family's name, and the MCP connector's ``mcp_toolset`` calls a remote server.
_WEB_TOOL_FAMILIES = ("web_search", "web_fetch", "mcp_toolset")

_USAGE_FIELDS = (
    "input_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "output_tokens",
)


def _call_usage(fields: dict[str, int]) -> CallUsage:
    """Anthropic reports uncached input apart from cache reads and cache writes."""
    read = fields["cache_read_input_tokens"]
    write = fields["cache_creation_input_tokens"]
    return CallUsage(
        input_tokens=fields["input_tokens"] + read + write,
        cache_read_tokens=read,
        cache_write_tokens=write,
        output_tokens=fields["output_tokens"],
    )


def _fields(usage: object) -> dict[str, int]:
    values = usage if isinstance(usage, dict) else {}
    return {name: int(values.get(name) or 0) for name in _USAGE_FIELDS}


def _compaction_fields(usage: object) -> dict[str, int]:
    # Top-level totals already include every non-compaction iteration.
    counts = dict.fromkeys(_USAGE_FIELDS, 0)
    if isinstance(usage, dict):
        for item in usage.get("iterations") or ():
            if isinstance(item, dict) and item.get("type") == "compaction":
                for name, count in _fields(item).items():
                    counts[name] += count
    return counts


def extract_usage(payload: dict[str, Any]) -> tuple[CallUsage, str | None]:
    """Read token counts and stop reason from a non-streaming response."""
    usage = payload.get("usage")
    counts = _fields(usage)
    for name, count in _compaction_fields(usage).items():
        counts[name] += count
    return _call_usage(counts), payload.get("stop_reason")


def usage_from_stream(events: list[bytes]) -> tuple[CallUsage, str | None]:
    """Read token counts from a server-sent event stream.

    Anthropic reports input and cache tokens in ``message_start`` and the output total in
    ``message_delta``, so both have to be seen; a stream cut short still yields whatever
    was counted before it stopped.

    Not every Anthropic-compatible provider agrees on which event carries what. GLM sends
    zero in ``message_start`` and the real input count in ``message_delta``, so both
    events are read for every field and the larger wins. Trusting one event meant
    recording zero input tokens for every streamed call — which reads as a free request
    rather than an unmeasured one.
    """
    observed = dict.fromkeys(_USAGE_FIELDS, 0)
    compacted = dict.fromkeys(_USAGE_FIELDS, 0)
    stop_reason: str | None = None
    for line in b"".join(events).splitlines():
        if not line.startswith(b"data:"):
            continue
        try:
            event = json.loads(line[5:].strip() or b"{}")
        except json.JSONDecodeError:
            continue
        if event.get("type") == "message_start":
            usage = (event.get("message") or {}).get("usage")
        elif event.get("type") == "message_delta":
            usage = event.get("usage")
            stop_reason = (event.get("delta") or {}).get("stop_reason") or stop_reason
        else:
            continue
        for name, value in _fields(usage).items():
            observed[name] = max(observed[name], value)
        for name, value in _compaction_fields(usage).items():
            compacted[name] = max(compacted[name], value)
    return _call_usage({k: v + compacted[k] for k, v in observed.items()}), stop_reason


def stream_completed(events: list[bytes]) -> bool:
    """Whether a stream reached ``message_stop`` without an in-band ``error`` event.

    A provider can fail inside an HTTP 200 stream (``overloaded_error``), and a stream can
    be cut short. Neither is a response a retry of the same request may be replayed.
    """
    completed = False
    for line in b"".join(events).splitlines():
        if not line.startswith(b"data:"):
            continue
        try:
            event = json.loads(line[5:].strip() or b"{}")
        except json.JSONDecodeError:
            continue
        if event.get("type") == "error":
            return False
        completed = completed or event.get("type") == "message_stop"
    return completed


def stream_error(events: list[bytes]) -> dict[str, Any] | None:
    """The in-band ``error`` event a stream failed with, if it did."""
    for line in b"".join(events).splitlines():
        if not line.startswith(b"data:"):
            continue
        try:
            event = json.loads(line[5:].strip() or b"{}")
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("type") == "error":
            return event
    return None


def quota(error: dict[str, Any], headers: Mapping[str, str]) -> bool:
    """Whether the provider failed a call for the account's own limit, which lifts in hours
    rather than within a retry: no credit left, or a subscription's usage limit reached with
    no overage to draw on."""
    detail = error.get("error") if isinstance(error.get("error"), dict) else error
    if (
        detail.get("type") == "billing_error"
        or "credit balance is too low" in str(detail.get("message", "")).lower()
    ):
        return True
    return (
        headers.get("anthropic-ratelimit-unified-status") == "rejected"
        and headers.get("anthropic-ratelimit-unified-overage-status", "rejected") == "rejected"
    )


def web_tools(payload: dict[str, Any]) -> list[str]:
    """What a request asks the provider to reach on the network: a web search or web fetch
    server tool, the MCP connector's remote servers, or an image or document given by URL,
    which the provider downloads."""
    tools = payload.get("tools")
    named = {
        kind
        for tool in _dicts(tools)
        if isinstance(kind := tool.get("type"), str)
        and (kind.startswith(_WEB_TOOL_FAMILIES) or kind in DEEPSEEK_WEB_TOOLS)
    }
    if payload.get("mcp_servers"):
        named.add("mcp_servers")
    for message in _dicts(payload.get("messages")):
        for block in _dicts(message.get("content")):
            inner = _dicts(block.get("content")) if block.get("type") == "tool_result" else []
            for part in (block, *inner):
                source = part.get("source")
                if isinstance(source, dict) and source.get("type") == "url":
                    named.add(f"{part.get('type')} source url")
    return sorted(named)


def _dicts(value: object) -> list[dict[str, Any]]:
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def policy_body(policy: str, message: str) -> dict[str, Any]:
    """A request policy's refusal, as the invalid request it is to an Anthropic client."""
    return {
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "message": message,
            "orbit": {"layer": "gateway", "policy": policy},
        },
    }


def refusal_body(
    limit: str,
    value: float,
    observed_value: float | None = None,
) -> dict[str, Any]:
    """The error an agent sees when a ceiling is reached.

    Shaped like a provider error on purpose: harnesses already know how to stop on one,
    so no agent needs to learn about Orbit to respect a budget.
    """
    return {
        "type": "error",
        "error": {
            "type": "orbit_limit_reached",
            "message": f"{limit} limit reached ({value:g})",
            "orbit": {
                "layer": "gateway",
                "limit": limit,
                "value": value,
                "observed_value": observed_value,
            },
        },
    }
