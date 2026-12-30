"""Pure conversion of Factory Droid evidence to ATIF."""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Iterator
from pathlib import PurePosixPath
from typing import Any

from atif.v2 import (
    Action,
    ContentPart,
    FinalMetrics,
)

from orbit.core.harness import TrajectoryParseContext
from orbit.core.trajectory import (
    ORBIT,
    ActionResult,
    AtifTrajectory,
    TrajectoryBuilder,
    agent_metadata,
    media_source,
)
from orbit.run.harnesses._actions import ToolResults, cli_action
from orbit.run.harnesses.base import (
    NativeResult,
    epoch_time,
    invocations,
    iso_time,
    json_lines,
    mirrored_files,
    native_events,
    requested_session_id,
    stdout_events,
    token_count,
    unconverted,
)

#: Droid's state directory below the agent home: ``<FACTORY_HOME_OVERRIDE>/.factory``.
STATE = ".droid-orbit/.factory"
#: Sessions are ``<cwd, with each separator a dash>/<session id>.jsonl`` below this.
SESSIONS = f"{STATE}/sessions"
#: How Droid names an MCP tool: ``<server>___<tool>``.
_MCP_SEPARATOR = "___"


def is_session_file(path: PurePosixPath, session_id: str) -> bool:
    return path.parent.parent == PurePosixPath(SESSIONS) and path.name == f"{session_id}.jsonl"


def read_result(stdout: str) -> NativeResult:
    events, _ = json_lines(stdout)
    session_id = next(
        (
            event["session_id"]
            for event in reversed(events)
            if isinstance(event.get("session_id"), str) and event["session_id"]
        ),
        None,
    )
    completion = next((event for event in events if event.get("type") == "completion"), None)
    if completion is not None:
        final = completion.get("finalText")
        return NativeResult(session_id, final if isinstance(final, str) and final else None)
    error = _stream_error(events)
    return NativeResult(session_id, None, _error_text(error) if error else None)


def parse_trajectory(context: TrajectoryParseContext) -> AtifTrajectory:
    recorded = invocations(context)
    streams, issues = stdout_events(recorded)
    expected = (
        requested_session_id(context, recorded)
        or read_result("".join(item.stdout for item in recorded)).session_id
    )
    files = mirrored_files(context, SESSIONS)
    transcripts = {
        path
        for path in files
        if path.suffix == ".jsonl" and path.parent.parent == context.logs_dir / SESSIONS
    }
    matches = sorted(path for path in transcripts if expected and path.name == f"{expected}.jsonl")
    events: list[dict[str, Any]] = []
    if len(matches) == 1:
        events, problems = native_events(context, matches[0])
        issues.extend(problems)
    else:
        issues.append({"reason": "native_session_unavailable", "session_id": expected})
    issues.extend(unconverted(context, transcripts - set(matches[:1])))

    builder = TrajectoryBuilder(
        trajectory_id=context.trajectory_id,
        session_id=expected,
        agent=agent_metadata(
            name="droid", version=context.agent_version, model_name=context.model or None
        ),
    )
    turns = list(_native_turns(events, issues, [item.prompt for item in recorded]))
    if events and len(turns) < len(recorded):
        issues.append({"reason": "prompt_not_in_native_session", "invocation": len(turns) + 1})
    for index, item in enumerate(recorded):
        stream = streams[index]
        if index < len(turns):
            reported = _native_steps(builder, turns[index], item.prompt, context)
            if not reported and (error := _stream_error(stream)):
                _add_error(builder, error)
        else:
            # The session lacks this invocation; its own stream-json is the record.
            _stream_steps(builder, stream, item.prompt, context)
    if not recorded:
        builder.add(source="user", content=context.instruction)
    if not any(step.source == "agent" for step in builder.steps) and context.final_message:
        builder.add(source="agent", content=context.final_message)
    usage: list[tuple[int, int, int, int]] = []
    for index, stream in enumerate(streams, 1):
        for event in stream:
            if event.get("type") != "completion" or event.get("usage") is None:
                continue
            try:
                usage.append(_invocation_usage(event["usage"]))
            except ValueError:
                issues.append({"reason": "invalid_token_usage", "invocation": index})
    final_metrics = (
        FinalMetrics(
            total_input_tokens=sum(prompt for prompt, _, _, _ in usage),
            total_output_tokens=sum(completion for _, completion, _, _ in usage),
            total_cache_read_tokens=sum(cached for _, _, cached, _ in usage),
            total_cache_write_tokens=sum(written for _, _, _, written in usage),
            total_steps=len(builder.steps),
        )
        if usage
        else None
    )
    trajectory = builder.build(final_metrics=final_metrics)
    extra = _extra(context, issues, native=bool(events))
    return trajectory.with_metadata(extensions=extra) if extra else trajectory


# --- the native session ---


def _native_turns(
    events: list[dict[str, Any]], issues: list[dict[str, Any]], prompts: list[str]
) -> Iterator[list[dict[str, Any]]]:
    """The session's turns, each holding the next of ``prompts``, in native order.

    Droid injects its own context before each prompt as ``llm_only`` messages; those are
    not task input and are skipped. A message Droid writes as the user's, such as a warning
    that the model's name suggests another provider, opens no turn: it stays a notice in
    the turn it falls in, or the first one.
    """
    turn: list[dict[str, Any]] = []
    waiting = [prompt.strip() for prompt in prompts]
    opened = False
    unknown: set[str] = set()
    for event in events:
        kind = event.get("type")
        if kind == "session_start":
            continue
        if kind == "message":
            message = event.get("message")
            if not isinstance(message, dict) or message.get("visibility") == "llm_only":
                continue
            if _is_prompt(message) and waiting and _text(message).strip() == waiting[0]:
                waiting.pop(0)
                if opened:
                    yield turn
                    turn = []
                opened = True
        elif kind != "agent_turn_outcome":
            unknown.add(str(kind))
            continue
        turn.append(event)
    if opened:
        yield turn
    if unknown:
        issues.append({"reason": "unknown_native_event_types", "types": sorted(unknown)[:10]})


def _native_steps(
    builder: TrajectoryBuilder,
    turn: list[dict[str, Any]],
    prompt: str,
    context: TrajectoryParseContext,
) -> bool:
    """Add one native turn, prompted by ``prompt``; whether the session itself reports how
    the turn failed."""
    results = ToolResults[ActionResult]()
    for event in turn:
        for block in _blocks(event, "assistant"):
            if block.get("type") == "tool_use":
                results.call(str(block.get("id") or ""))
        for block in _blocks(event, "user"):
            if block.get("type") == "tool_result":
                call_id = str(block.get("tool_use_id") or "")
                results.result(
                    call_id,
                    ActionResult(
                        action_id=call_id,
                        output=_content(block.get("content"), context),
                        errored=bool(block.get("is_error")),
                    ),
                )
    reported = False
    for event in turn:
        if event.get("type") == "agent_turn_outcome":
            reason = event.get("reason")
            if reason != "completed" and not reported:
                builder.add(source="system", content=f"droid turn ended: {reason}")
                reported = True
            continue
        message = event["message"]
        role = message.get("role")
        timestamp = iso_time(event.get("timestamp"))
        ids = [str(event["id"])] if event.get("id") else []
        if role == "user" and message.get("visibility") == "user_only":
            # A notice Droid shows its user, such as an unreachable provider.
            builder.add(
                source="system", content=_text(message), start_time=timestamp, event_ids=ids
            )
            reported = True
        elif role == "user" and _is_prompt(message):
            # The prompt, or a notice Droid sent the model in the user's place.
            source = "user" if _text(message).strip() == prompt.strip() else "system"
            builder.add(source=source, content=_text(message), start_time=timestamp, event_ids=ids)
        elif role == "assistant":
            text: list[str] = []
            reasoning: list[str] = []
            calls: list[Action] = []
            for block in _blocks(event, "assistant"):
                kind = block.get("type")
                if kind == "text":
                    text.append(str(block.get("text") or ""))
                elif kind == "thinking":
                    reasoning.append(str(block.get("thinking") or ""))
                elif kind == "tool_use":
                    name = str(block.get("name") or "")
                    calls.append(
                        cli_action(
                            action_id=str(block.get("id") or ""),
                            name=name,
                            arguments=_arguments(block.get("input")),
                            extensions=_mcp_extra(name),
                        )
                    )
            observed = [result for call in calls if (result := results.take(call.action_id))]
            builder.add(
                source="agent",
                content="".join(text),
                start_time=timestamp,
                reasoning="".join(reasoning) or None,
                actions=calls or None,
                results=observed,
                event_ids=ids,
            )
    return reported


def _is_prompt(message: dict[str, Any]) -> bool:
    if message.get("role") != "user" or message.get("visibility") in {"llm_only", "user_only"}:
        return False
    content = message.get("content")
    return isinstance(content, list) and not any(
        isinstance(block, dict) and block.get("type") == "tool_result" for block in content
    )


def _blocks(event: dict[str, Any], role: str) -> list[dict[str, Any]]:
    message = event.get("message")
    if event.get("type") != "message" or not isinstance(message, dict):
        return []
    if message.get("role") != role or not isinstance(message.get("content"), list):
        return []
    return [block for block in message["content"] if isinstance(block, dict)]


def _text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    return "".join(
        str(block.get("text") or "")
        for block in content or ()
        if isinstance(block, dict) and block.get("type") == "text"
    )


# --- one invocation's stream-json ---


def _stream_steps(
    builder: TrajectoryBuilder,
    stream: list[dict[str, Any]],
    prompt: str,
    context: TrajectoryParseContext,
) -> None:
    """Add one invocation from its stream-json, prompted by ``prompt``; each step takes the
    time of the event it starts with, which stream-json gives in Unix milliseconds."""
    prompted = next(
        (
            event
            for event in stream
            if event.get("type") == "message" and event.get("role") == "user"
        ),
        {},
    )
    builder.add(
        source="user", content=prompt, start_time=epoch_time(prompted.get("timestamp"), 1000)
    )
    results = ToolResults[ActionResult]()
    for event in stream:
        key = str(event.get("id") or "")
        if event.get("type") == "tool_call":
            results.call(key)
        elif event.get("type") == "tool_result":
            results.result(
                key,
                ActionResult(
                    action_id=key,
                    output=_content(
                        event["value"]
                        if "value" in event
                        else (event.get("error") or {}).get("message"),
                        context,
                    ),
                    errored=bool(event.get("isError")),
                ),
            )
    pending: list[Action] = []
    pending_message: object = None
    pending_time: str | None = None

    def flush() -> None:
        nonlocal pending
        if pending:
            observed = [result for call in pending if (result := results.take(call.action_id))]
            builder.add(
                source="agent",
                content="",
                start_time=pending_time,
                actions=pending,
                results=observed,
            )
            pending = []

    for event in stream:
        kind = event.get("type")
        if kind == "tool_call":
            if event.get("messageId") != pending_message:
                flush()
                pending_message, pending_time = (
                    event.get("messageId"),
                    epoch_time(event.get("timestamp"), 1000),
                )
            name = str(event.get("toolName") or event.get("toolId") or "")
            pending.append(
                cli_action(
                    action_id=str(event.get("id") or ""),
                    name=name,
                    arguments=_arguments(event.get("parameters")),
                    extensions=_mcp_extra(name),
                )
            )
        elif kind == "message" and event.get("role") == "assistant":
            flush()
            builder.add(
                source="agent",
                content=str(event.get("text") or ""),
                start_time=epoch_time(event.get("timestamp"), 1000),
            )
    flush()
    if error := _stream_error(stream):
        _add_error(builder, error)


def _add_error(builder: TrajectoryBuilder, error: dict[str, Any]) -> None:
    builder.add(
        source="system",
        content=_error_text(error),
        start_time=epoch_time(error.get("timestamp"), 1000),
    )


def _stream_error(events: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The event reporting the invocation's failure, unless it completed despite recovered
    errors."""
    if any(event.get("type") == "completion" for event in events):
        return None
    return next((event for event in reversed(events) if event.get("type") == "error"), None)


def _error_text(error: dict[str, Any]) -> str:
    return str(error.get("message") or "native error")


# --- shared ---


def _content(value: Any, context: TrajectoryParseContext) -> str | list[ContentPart]:
    if isinstance(value, str):
        return value
    parts: list[ContentPart] = []
    for block in value if isinstance(value, list) else ():
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            parts.append(ContentPart(type="text", text=str(block.get("text") or "")))
            continue
        source = block.get("source") if isinstance(block.get("source"), dict) else {}
        if block.get("type") == "image" and isinstance(source.get("data"), str):
            media_type = str(source.get("media_type") or "image/png")
            try:
                data = base64.b64decode(source["data"], validate=True)
            except (binascii.Error, ValueError):
                parts.append(ContentPart(type="text", text="[image with invalid base64]"))
                continue
            blob = context.blobs.put(data, media_type=media_type)
            parts.append(
                ContentPart(
                    type="image",
                    source=media_source(blob),
                )
            )
            continue
        parts.append(ContentPart(type="text", text=json.dumps(block, ensure_ascii=False)))
    return parts or json.dumps(value, ensure_ascii=False, default=str)


def _arguments(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return {"raw": value}
        return decoded if isinstance(decoded, dict) else {"value": decoded}
    return {} if value is None else {"value": value}


def _mcp_extra(name: str) -> dict[str, Any] | None:
    server, separator, tool = name.partition(_MCP_SEPARATOR)
    if not separator or not server or not tool:
        return None
    return {ORBIT: {"mcp": {"server": server, "tool": tool}}}


def _invocation_usage(usage: object) -> tuple[int, int, int, int]:
    """Stream-json's usage of a whole invocation as prompt, completion and cache
    counts: ``input_tokens`` leave out the cache reads and writes, ``output_tokens``
    include the thinking."""
    if not isinstance(usage, dict):
        raise ValueError(f"not a usage: {usage!r}")
    read = token_count(usage.get("cache_read_input_tokens"), optional=True)
    written = token_count(usage.get("cache_creation_input_tokens"), optional=True)
    prompt = token_count(usage.get("input_tokens")) + written + read
    return prompt, token_count(usage.get("output_tokens")), read, written


def _extra(
    context: TrajectoryParseContext, issues: list[dict[str, Any]], *, native: bool
) -> dict[str, Any] | None:
    data: dict[str, Any] = {}
    if issues:
        data["parse_issues"] = issues
    if not native:
        data["limitations"] = [
            "Only the CLI's stream-json is available; the native session is absent."
        ]
    if context.incomplete:
        data["incomplete"] = True
        data["incomplete_reason"] = context.incomplete_reason or "interrupted"
    return {ORBIT: data} if data else None
