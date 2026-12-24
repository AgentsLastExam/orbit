"""Pure conversion of Grok Build evidence to ATIF."""

from __future__ import annotations

import base64
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from atif.v2 import (
    Action,
    ContentPart,
    StepMetrics,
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
from orbit.run.harnesses._diagnostics import error_text
from orbit.run.harnesses.base import (
    NativeResult,
    call_metrics,
    invocations,
    iso_time,
    mirrored_files,
    native_events,
    requested_session_id,
    stdout_events,
    token_count,
    unconverted,
)

_DATA_URL = re.compile(r"data:(image/(?:png|jpeg|gif|webp));base64,([A-Za-z0-9+/=_-]+)")


SESSIONS = ".grok-orbit/sessions"
#: Grok's own logs.
LOGS = ".grok-orbit/logs"
#: The one shared by every session Grok runs: when each prompt starts and what each model
#: call used.
LOG = f"{LOGS}/unified.jsonl"


@dataclass(frozen=True)
class _Call:
    """A model call Grok's log records: when it completed and its usage."""

    timestamp: str | None
    metrics: StepMetrics | None


@dataclass
class _Log:
    """What Grok's log records of one session, in order."""

    prompts: list[str | None] = field(default_factory=list)
    calls: list[_Call] = field(default_factory=list)


def is_session_file(path: PurePosixPath, session_id: str) -> bool:
    # Each session is a directory named by its ID, at whatever depth Grok chose.
    return path.is_relative_to(SESSIONS) and path.parent.name == session_id


def read_result(stdout: str) -> NativeResult:
    return NativeResult(
        _terminal_session_id(stdout), _stream_final_message(stdout), _native_error(stdout)
    )


def parse_trajectory(context: TrajectoryParseContext) -> AtifTrajectory:
    recorded = invocations(context)
    turns, issues = stdout_events(recorded)
    stream = [event for turn in turns for event in turn]
    expected = requested_session_id(context, recorded) or _terminal_session_id_from_events(stream)
    files = mirrored_files(context, SESSIONS)
    sessions = sorted(
        {
            path.parent
            for path in files
            if expected
            and is_session_file(
                PurePosixPath(path.relative_to(context.logs_dir).as_posix()), expected
            )
        }
    )
    chat: list[dict[str, Any]] = []
    updates: list[dict[str, Any]] = []
    if len(sessions) == 1:
        for name, target in (("chat_history.jsonl", chat), ("updates.jsonl", updates)):
            if (sessions[0] / name).is_file():
                events, native_issues = native_events(context, sessions[0] / name)
                target.extend(events)
                issues.extend(native_issues)
    else:
        issues.append({"reason": "native_session_unavailable", "session_id": expected})
    issues.extend(
        unconverted(
            context,
            (
                path
                for path in files
                if path.name == "chat_history.jsonl"
                and (len(sessions) != 1 or path.parent != sessions[0])
            ),
        )
    )
    results = ToolResults[dict[str, Any]]()
    occurrences: Counter[str] = Counter()
    for event in chat:
        if event.get("type") == "assistant":
            for raw in event.get("tool_calls") or ():
                if isinstance(raw, dict):
                    key = str(raw.get("id") or "")
                    results.call(key)
                    occurrences[key] += 1
        elif event.get("type") == "tool_result" and event.get("tool_call_id"):
            results.result(str(event["tool_call_id"]), event)
    errors = _tool_errors(updates)
    # The separate update stream identifies a status only by native ID.
    ambiguous = {key for key in errors if occurrences[key] > 1}
    for key in sorted(ambiguous):
        issues.append({"reason": "ambiguous_tool_status", "action_id": key})
    log = _log(context, expected, issues) if chat else _Log()
    # The log names no message, so its records pair with the session's in order, and only
    # when both hold as many prompts and model calls.
    if (log.prompts or log.calls) and (
        len(log.prompts) != sum(1 for event in chat if _is_prompt(event))
        or len(log.calls) != sum(1 for event in chat if event.get("type") == "assistant")
    ):
        issues.append({"reason": "unpaired_log_records", "session_id": expected})
        log = _Log()
    prompt_times = iter(log.prompts)
    model_calls = iter(log.calls)
    # Each native prompt is one invocation, in order; any invocation after the last one the
    # session holds is rebuilt from its own stdout.
    native_turns = max(
        sum(1 for event in chat if _is_prompt(event)),
        1 if chat else 0,
    )
    if chat and native_turns < len(recorded):
        issues.append({"reason": "prompt_not_in_native_session", "invocation": native_turns + 1})
    builder = TrajectoryBuilder(
        trajectory_id=context.trajectory_id,
        session_id=expected,
        agent=agent_metadata(
            name="grok-build",
            version=context.agent_version,
            model_name=context.model or None,
        ),
        extensions=_parse_extra(context, chat, stream, issues),
    )
    turn = 0
    if chat and not any(_is_prompt(event) for event in chat):
        builder.add(source="user", content=recorded[0].prompt)
        turn = 1
    reasoning: list[str] = []
    for event in chat:
        if _is_prompt(event):
            if turn:
                _failure(builder, turns[min(turn, len(turns)) - 1])
            builder.add(
                source="user",
                content=_user_prompt(event.get("content")),
                start_time=next(prompt_times, None),
            )
            turn += 1
            continue
        if event.get("type") == "reasoning":
            reasoning.extend(
                str(item.get("text") or "")
                for item in event.get("summary") or ()
                if isinstance(item, dict)
            )
            continue
        if event.get("type") != "assistant":
            continue
        model_call = next(model_calls, _Call(None, None))
        calls: list[Action] = []
        observations: list[ActionResult] = []
        for raw_call in event.get("tool_calls") or ():
            if not isinstance(raw_call, dict):
                continue
            call_id = str(raw_call.get("id") or "")
            arguments = _arguments(raw_call.get("arguments"))
            name = str(raw_call.get("name") or "")
            if name == "use_tool" and isinstance(arguments.get("tool_name"), str):
                name = arguments.pop("tool_name")
                arguments = arguments.get("tool_input") or {}
            calls.append(
                cli_action(
                    action_id=call_id,
                    name=name,
                    arguments=arguments,
                    extensions=_mcp_extra(name),
                )
            )
            if result := results.take(call_id):
                observations.append(
                    ActionResult(
                        action_id=call_id,
                        output=_content(result.get("content"), context),
                        errored=None if call_id in ambiguous else errors.get(call_id, False),
                    )
                )
        message = _message(event.get("content"))
        # One assistant message is one model call's output, so its step carries the call.
        if message or reasoning or calls:
            builder.add(
                source="agent",
                content=message or "",
                reasoning="\n".join(reasoning).strip() or None,
                reasoning_summarized=True,
                actions=calls or None,
                results=observations,
                start_time=model_call.timestamp,
                metrics=model_call.metrics,
            )
            reasoning.clear()
    if turn:
        _failure(builder, turns[min(turn, len(turns)) - 1])
    # Without the native session, each turn is its prompt and the text it streamed.
    for item, events in zip(recorded[turn:], turns[turn:], strict=True):
        builder.add(source="user", content=item.prompt)
        if message := _stream_final_message_from_events(events):
            builder.add(source="agent", content=message)
        _failure(builder, events)
    if not any(step.source == "agent" for step in builder.steps) and context.final_message:
        builder.add(source="agent", content=context.final_message)
    return builder.build()


def _log(
    context: TrajectoryParseContext, session_id: str | None, issues: list[dict[str, Any]]
) -> _Log:
    """The session's prompts and model calls as Grok's log records them.

    Grok records ``shell.handle_prompt.start`` as it starts each prompt and
    ``shell.turn.inference_done`` as each model call of the turn completes, with its usage.
    Its session title is a model call of its own, which it does not record there.
    """
    path = context.logs_dir / LOG
    found = _Log()
    if not session_id or not path.is_file():
        return found
    events, problems = native_events(context, path)
    issues.extend(problems)
    for event in events:
        if event.get("sid") != session_id:
            continue
        if event.get("msg") == "shell.handle_prompt.start":
            found.prompts.append(iso_time(event.get("ts")))
        elif event.get("msg") == "shell.turn.inference_done":
            # The record's context is the call's usage: its prompt tokens include the cached
            # ones, and its completion tokens the reasoning ones.
            usage, metrics = event.get("ctx"), None
            if usage is not None:
                counts = usage if isinstance(usage, dict) else {}
                try:
                    metrics = call_metrics(
                        token_count(counts.get("prompt_tokens")),
                        token_count(counts.get("completion_tokens")),
                        token_count(counts.get("cached_prompt_tokens"), optional=True),
                    )
                except ValueError:
                    issues.append(
                        {
                            "reason": "invalid_token_usage",
                            "source": LOG,
                            "session_id": session_id,
                            "timestamp": event.get("ts"),
                        }
                    )
            found.calls.append(_Call(iso_time(event.get("ts")), metrics))
    return found


def _is_prompt(event: dict[str, Any]) -> bool:
    return event.get("type") == "user" and isinstance(event.get("prompt_index"), int)


def _failure(builder: TrajectoryBuilder, events: list[dict[str, Any]]) -> None:
    """A failure only the invocation's stdout reports, at the end of its turn."""
    if error := _turn_error(events):
        builder.add(source="system", content=error)


def _terminal_session_id(text: str) -> str | None:
    return _terminal_session_id_from_events(
        [event for line in text.splitlines() if (event := _json(line)) is not None]
    )


def _native_error(text: str) -> str | None:
    return _turn_error([event for line in text.splitlines() if (event := _json(line)) is not None])


def _turn_error(events: list[dict[str, Any]]) -> str | None:
    for event in reversed(events):
        if event.get("type") == "error":
            return (
                error_text(event.get("error") or event.get("message") or event.get("data"))
                or "native error"
            )
        if event.get("type") == "end":
            return error_text(event.get("error")) or None
    return None


def _terminal_session_id_from_events(events: list[dict[str, Any]]) -> str | None:
    for event in reversed(events):
        value = event.get("sessionId")
        if event.get("type") in {"end", "error"} and isinstance(value, str):
            return value
    return None


def _stream_final_message(text: str) -> str | None:
    return _stream_final_message_from_events(
        [event for line in text.splitlines() if (event := _json(line)) is not None]
    )


def _stream_final_message_from_events(events: list[dict[str, Any]]) -> str | None:
    text = "".join(
        str(event.get("data") or "") for event in events if event.get("type") == "text"
    ).strip()
    return text or None


def _json(line: str) -> dict[str, Any] | None:
    try:
        value = json.loads(line)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _tool_errors(events: list[dict[str, Any]]) -> dict[str, bool]:
    errors: dict[str, bool] = {}
    for event in events:
        update = (event.get("params") or {}).get("update") or {}
        if update.get("sessionUpdate") == "tool_call_update":
            call_id = update.get("toolCallId")
            if isinstance(call_id, str):
                errors[call_id] = str(update.get("status") or "").lower() in {
                    "failed",
                    "error",
                    "cancelled",
                }
    return errors


def _arguments(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return {"raw": value}
        return decoded if isinstance(decoded, dict) else {"value": decoded}
    return {"value": value}


def _message(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(
            str(item.get("text") or "")
            for item in value
            if isinstance(item, dict) and item.get("type") in {"text", "output_text"}
        )
    return ""


def _user_prompt(value: Any) -> str:
    text = _message(value)
    match = re.search(r"<user_query>\s*(.*?)\s*</user_query>", text, re.DOTALL)
    return match.group(1) if match else text


def _content(value: Any, context: TrajectoryParseContext) -> str | list[ContentPart]:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    parts: list[ContentPart] = []
    cursor = 0
    for match in _DATA_URL.finditer(text):
        if match.start() > cursor:
            parts.append(ContentPart(type="text", text=text[cursor : match.start()]))
        blob = context.blobs.put(base64.b64decode(match.group(2)), media_type=match.group(1))
        parts.append(
            ContentPart(
                type="image",
                source=media_source(blob),
            )
        )
        cursor = match.end()
    if not parts:
        return text
    if cursor < len(text):
        parts.append(ContentPart(type="text", text=text[cursor:]))
    return parts


def _mcp_extra(name: str) -> dict[str, Any] | None:
    logical = name.removeprefix("mcp__")
    if "__" not in logical:
        return None
    server, tool = logical.split("__", 1)
    return {ORBIT: {"mcp": {"server": server, "tool": tool}}}


def _parse_extra(
    context: TrajectoryParseContext,
    chat: list[dict[str, Any]],
    stream: list[dict[str, Any]],
    issues: list[dict[str, Any]],
) -> dict[str, Any] | None:
    data: dict[str, Any] = {}
    if context.incomplete:
        data["incomplete"] = True
        data["incomplete_reason"] = context.incomplete_reason or "interrupted"
    if issues:
        data["parse_issues"] = issues
    if not chat:
        data["limitations"] = [
            "Native tool and conversation records are unavailable; stdout text only."
        ]
    return {ORBIT: data} if data else None
