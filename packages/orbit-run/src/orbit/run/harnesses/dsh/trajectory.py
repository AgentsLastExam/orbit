"""Pure conversion of DeepSeek Harness evidence to ATIF."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from orbit.core.harness import TrajectoryParseContext
from orbit.core.trajectory import (
    AtifAgent,
    AtifContentPart,
    AtifImageSource,
    AtifMetrics,
    AtifObservation,
    AtifObservationResult,
    AtifSubagentTrajectoryRef,
    AtifToolCall,
    AtifTrajectory,
    TrajectoryBuilder,
)
from orbit.run.harnesses._diagnostics import error_text
from orbit.run.harnesses.base import (
    NativeResult,
    call_metrics,
    epoch_time,
    invocations,
    json_lines,
    mirrored_files,
    native_events,
    requested_session_id,
    stdout_events,
    token_count,
    unconverted,
)

#: ``DSH_HOME``.
HOME = ".dsh-orbit"
#: ``sessions/<project>/<session id>/session.v4.jsonl``; a subagent's session sits beside
#: its parent's, under its own ID.
SESSIONS = f"{HOME}/sessions"
#: Images a session refers to, at ``v1/objects/<first two hex digits>/<sha256>``.
ATTACHMENTS = f"{HOME}/attachments"
SESSION_LOG = "session.v4.jsonl"
_IMAGE_TYPES = frozenset(("image/png", "image/jpeg", "image/gif", "image/webp"))
_DIGEST = re.compile(r"[0-9a-f]{64}")
#: What dsh appends to an MCP tool name it had to shorten or change: a hash of the server
#: and the tool's own name, which the name no longer holds.
_HASHED = re.compile(r".*_[0-9a-f]{12}")


def is_session_file(path: PurePosixPath, session_id: str) -> bool:
    if not path.is_relative_to(SESSIONS):
        return False
    parts = path.relative_to(SESSIONS).parts
    return len(parts) == 3 and parts[1] == session_id and parts[2] == SESSION_LOG


def read_result(stdout: str) -> NativeResult:
    events, _ = json_lines(stdout)
    final = next((event for event in reversed(events) if event.get("type") == "final"), None)
    if final is None:
        # A failure outside a turn, such as an unknown session, prints one `error` event.
        return NativeResult(_session_id(events), None, _runner_error(events) or "dsh ran no turn")
    text = final.get("text")
    return NativeResult(
        _session_id(events),
        text if isinstance(text, str) and text else None,
        _ended(final.get("reason")),
    )


def parse_trajectory(context: TrajectoryParseContext) -> AtifTrajectory:
    recorded = invocations(context)
    streams, issues = stdout_events(recorded)
    expected = requested_session_id(context, recorded) or _session_id(
        [event for stream in streams for event in stream]
    )
    logs = [
        path
        for path in mirrored_files(context, SESSIONS)
        if path.name.startswith(SESSION_LOG)
        and len(path.relative_to(context.logs_dir / SESSIONS).parts) == 3
    ]
    roots = [path for path in logs if path.name == SESSION_LOG and path.parent.name == expected]
    events: list[dict[str, Any]] = []
    used: set[Path] = set()
    if expected and len(roots) == 1:
        _, events, problems = _session(context, roots[0])
        issues.extend(problems)
        used.add(roots[0])
    else:
        issues.append({"reason": "native_session_unavailable", "session_id": expected})

    builder = TrajectoryBuilder(
        trajectory_id=context.trajectory_id, session_id=expected, agent=_agent(context)
    )
    conversation = _Conversation(context, logs, issues, used)
    prompts, subagents = conversation.walk(builder, str(expected), events, turns=streams)
    if events and prompts < len(recorded):
        issues.append({"reason": "prompt_not_in_native_session", "invocation": prompts + 1})
    # A turn the session lacks is rebuilt from its own JSON events, which carry no times
    # or response IDs.
    for index, (item, stream) in enumerate(
        zip(recorded[prompts:], streams[prompts:], strict=True), prompts + 1
    ):
        builder.add(source="user", message=item.prompt)
        for step in _from_stdout(stream, issues, index):
            _emit(builder, step)
    if not any(step.source == "agent" for step in builder.steps) and context.final_message:
        builder.add(source="agent", message=context.final_message)
    converted = {expected, *(child.session_id for child in _all(subagents))}
    for path in sorted(set(logs) - used):
        if _header(path).get("parentSession") in converted:
            issues.append(
                {
                    "reason": "unlinked_subagent",
                    "source": path.relative_to(context.logs_dir).as_posix(),
                }
            )
    issues.extend(unconverted(context, set(logs) - used))
    trajectory = builder.build(subagent_trajectories=subagents or None)
    extra = _extra(context, issues, native=bool(events))
    return trajectory.model_copy(update={"extra": extra}) if extra else trajectory


@dataclass
class _Step:
    """One native record, before it becomes ATIF."""

    source: str
    message: str | list[AtifContentPart] = ""
    timestamp: str | None = None
    reasoning: str = ""
    model: str | None = None
    calls: list[AtifToolCall] = field(default_factory=list)
    results: dict[str, AtifObservationResult] = field(default_factory=dict)
    metrics: AtifMetrics | None = None
    ids: list[str] = field(default_factory=list)


@dataclass
class _Conversation:
    """Converts sessions; a subagent's is embedded in the agent whose call started it."""

    context: TrajectoryParseContext
    logs: list[Path]
    issues: list[dict[str, Any]]
    used: set[Path]

    def walk(
        self,
        builder: TrajectoryBuilder,
        session_id: str,
        events: list[dict[str, Any]],
        *,
        turns: list[list[dict[str, Any]]] | None = None,
    ) -> tuple[int, list[AtifTrajectory]]:
        """Add one session's conversation to ``builder``; the prompts it holds and the
        subagents it started.

        ``turns`` holds the root's per-invocation stdout: a failure outside a turn is in no
        session, so it is added at the end of its turn. Each assistant message is one model
        call, written once its response has streamed, with the call's usage and response.
        """
        embedded, refs = self._children(builder.trajectory_id, session_id, events)
        steps: list[_Step] = []
        owner: dict[str, _Step] = {}
        prompts = 0
        # A step/end or turn/end appears in both projections. Only the suffix after
        # the last such record can contain observations missing from the native mirror.
        checkpoint: tuple[str, int | None, int | None] | None = None
        native_tail: list[_Step] = []
        for event_index, event in enumerate(events):
            kind = event.get("type")
            data = event.get("data") if isinstance(event.get("data"), dict) else {}
            timestamp = epoch_time(event.get("time"), 1000)
            if kind == "user/message":
                source = data.get("source")
                if isinstance(source, dict) and source.get("kind") == "user":
                    if error := _turn_error(turns, prompts):
                        steps.append(_Step("system", error))
                    prompts += 1
                    checkpoint = None
                    native_tail.clear()
                    steps.append(_Step("user", self._content(data.get("content")), timestamp))
                elif message := self._content(data.get("content")):
                    # Model-visible text dsh adds itself: the session context, a subagent's
                    # completion notice, a compaction summary.
                    steps.append(_Step("system", message, timestamp))
            elif kind == "developer/message":
                message = data.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                if text := self._content(content):
                    steps.append(_Step("system", text, timestamp))
            elif kind == "assistant/message" and isinstance(data.get("message"), dict):
                step = self._assistant(data, event, timestamp)
                for call in step.calls:
                    owner[call.tool_call_id] = step
                steps.append(step)
                native_tail.append(step)
            elif kind == "tool/result" and isinstance(data.get("message"), dict):
                message = data["message"]
                call_id = str(message.get("toolCallId") or "")
                holder = owner.get(call_id)
                # A pruned or offloaded result later replaces the original; keep the first.
                if (
                    holder is None
                    or call_id in holder.results
                    or isinstance(event.get("surfaceOp"), dict)
                ):
                    continue
                holder.results[call_id] = AtifObservationResult(
                    source_call_id=call_id,
                    content=self._content(message.get("content")),
                    subagent_trajectory_ref=refs.get(event_index),
                    extra={"orbit": {"is_error": True}} if message.get("isError") else None,
                )
            elif kind == "turn/end" and (ended := _ended(data.get("reason"))):
                steps.append(_Step("system", ended, timestamp))
            if kind in {"step/end", "turn/end"}:
                checkpoint = (kind.replace("/", "_"), data.get("turn"), data.get("step"))
                native_tail.clear()
        if turns is not None and 0 < prompts <= len(turns):
            stream = turns[prompts - 1]
            steps.extend(_complete_tail(stream, checkpoint, native_tail, self.issues, prompts))
        if error := _turn_error(turns, prompts):
            steps.append(_Step("system", error))
        for step in steps:
            _emit(builder, step)
        return prompts, embedded

    def _assistant(
        self, data: dict[str, Any], event: dict[str, Any], timestamp: str | None
    ) -> _Step:
        message = data["message"]
        step = _Step("agent", timestamp=timestamp)
        texts: list[str] = []
        reasoning: list[str] = []
        for block in message.get("content") or ():
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                texts.append(str(block.get("text") or ""))
            elif block.get("type") == "reasoning":
                reasoning.append(str(block.get("text") or ""))
            elif block.get("type") == "tool-call":
                name = str(block.get("name") or "")
                step.calls.append(
                    AtifToolCall(
                        tool_call_id=str(block.get("id") or ""),
                        function_name=name,
                        arguments=_arguments(block.get("arguments")),
                        extra=_mcp(name),
                    )
                )
        step.message, step.reasoning = "".join(texts), "".join(reasoning)
        source = message.get("source") if isinstance(message.get("source"), dict) else {}
        step.model = source.get("model") if isinstance(source.get("model"), str) else None
        replay = source.get("replayState")
        response = replay.get("response") if isinstance(replay, dict) else None
        response_id = response.get("responseId") if isinstance(response, dict) else None
        response_id = response_id if isinstance(response_id, str) and response_id else None
        step.ids = [
            value for value in (message.get("id"), response_id) if isinstance(value, str) and value
        ]
        if data.get("usage") is not None:
            try:
                step.metrics = _metrics(data["usage"])
            except ValueError:
                self.issues.append(
                    {
                        "reason": "invalid_token_usage",
                        "seq": event.get("seq"),
                        "response_id": response_id,
                    }
                )
        return step

    def _children(
        self, trajectory_id: str, session_id: str, events: list[dict[str, Any]]
    ) -> tuple[list[AtifTrajectory], dict[int, list[AtifSubagentTrajectoryRef]]]:
        """Subagents a session started, by the call that started them.

        The ``subagent`` tool's result names the child it started, which the session's
        ``subagent/catalog`` maps to the child's session ID, unique among its siblings; the
        child's session header names its parent.
        """
        children: dict[str, str] = {}
        for event in events:
            data = event.get("data")
            if event.get("type") == "subagent/catalog" and isinstance(data, dict):
                name, child = data.get("name"), data.get("childId")
                if isinstance(name, str) and isinstance(child, str) and child:
                    children.setdefault(name, child)
        spawned: dict[int, str] = {}
        for event_index, event in enumerate(events):
            data = event.get("data")
            meta = data.get("meta") if isinstance(data, dict) else None
            message = data.get("message") if isinstance(data, dict) else None
            if (
                event.get("type") == "tool/result"
                and not isinstance(event.get("surfaceOp"), dict)
                and isinstance(meta, dict)
                and meta.get("kind") == "activation"
                and meta.get("name") in children
                and isinstance(message, dict)
                and isinstance(message.get("toolCallId"), str)
            ):
                spawned[event_index] = children[meta["name"]]
        embedded: list[AtifTrajectory] = []
        refs: dict[int, list[AtifSubagentTrajectoryRef]] = {}
        for event_index, child_id in spawned.items():
            paths = [
                path
                for path in self.logs
                if path.name == SESSION_LOG and path.parent.name == child_id
            ]
            if len(paths) != 1 or paths[0] in self.used:
                continue
            header, child_events, problems = _session(self.context, paths[0])
            if header.get("parentSession") != session_id:
                continue
            self.used.add(paths[0])
            child = TrajectoryBuilder(
                trajectory_id=f"{trajectory_id}-subagent-{child_id}",
                session_id=child_id,
                agent=_agent(self.context),
                extra=_extra(self.context, [], native=True),
            )
            _, nested = self.walk(child, child_id, child_events)
            if not child.steps:
                self.used.discard(paths[0])
                continue
            self.issues.extend(problems)
            embedded.append(child.build(subagent_trajectories=nested or None))
            refs[event_index] = [
                AtifSubagentTrajectoryRef(trajectory_id=child.trajectory_id, session_id=child_id)
            ]
        return embedded, refs

    def _content(self, value: Any) -> str | list[AtifContentPart]:
        """Text and images in native order; an image is read from the attachment store."""
        if isinstance(value, str):
            return value
        parts: list[AtifContentPart] = []
        for block in value if isinstance(value, list) else ():
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                parts.append(AtifContentPart(type="text", text=str(block.get("text") or "")))
            elif block.get("type") == "image" and isinstance(block.get("attachment"), dict):
                parts.append(self._image(block["attachment"]))
            else:
                parts.append(AtifContentPart(type="text", text=f"[{block.get('type')} content]"))
        if all(part.type == "text" for part in parts):
            return "".join(part.text or "" for part in parts)
        return parts

    def _image(self, attachment: dict[str, Any]) -> AtifContentPart:
        identifier = attachment.get("attachmentId")
        media_type = attachment.get("mediaType")
        digest = identifier.removeprefix("sha256:") if isinstance(identifier, str) else ""
        data = None
        # The session is the agent's: only a digest names a file, and only in the store.
        if _DIGEST.fullmatch(digest):
            path = self.context.logs_dir / ATTACHMENTS / "v1" / "objects" / digest[:2] / digest
            data = path.read_bytes() if path.is_file() else None
        if (
            data is None
            or hashlib.sha256(data).hexdigest() != digest
            or (media_type not in _IMAGE_TYPES)
        ):
            named = identifier[:200] if isinstance(identifier, str) else None
            self.issues.append({"reason": "attachment_unavailable", "attachment": named})
            label = attachment.get("name") or media_type or "image"
            return AtifContentPart(type="text", text=f"[image unavailable: {label}]")
        stored = self.context.blobs.put(data, media_type=media_type)
        return AtifContentPart(
            type="image",
            source=AtifImageSource(media_type=media_type, path=stored.path),
        )


def _complete_tail(
    stream: list[dict[str, Any]],
    checkpoint: tuple[str, int | None, int | None] | None,
    native_tail: list[_Step],
    issues: list[dict[str, Any]],
    invocation: int,
) -> list[_Step]:
    """Complete the open native step and recover any later steps from this invocation."""
    start = 0
    if checkpoint is not None:
        for index, event in enumerate(stream):
            if (
                event.get("type") == "status"
                and (event.get("phase"), event.get("turn"), event.get("step")) == checkpoint
            ):
                start = index + 1
                break
        else:
            # Stdout itself ends before the native checkpoint.
            return []
    tail = [event for event in stream[start:] if event.get("type") != "error"]
    known = iter(native_tail)
    added = []
    recovered = False
    for projected in _from_stdout(tail, issues, invocation, whole=start == 0):
        native = next(known, None) if projected.source == "agent" else None
        if native is None:
            if (
                projected.source != "agent"
                or projected.message
                or projected.reasoning
                or projected.calls
            ):
                added.append(projected)
                recovered = True
        else:
            # assistant/message is atomic, but its tool results follow separately.
            for call in native.calls:
                call_id = call.tool_call_id
                if call_id not in native.results and call_id in projected.results:
                    native.results[call_id] = projected.results[call_id]
                    recovered = True
            if native.metrics is None and projected.metrics is not None:
                native.metrics = projected.metrics
                recovered = True
    if recovered:
        issues.append({"reason": "native_session_missing_turn_events", "invocation": invocation})
    return added


def _from_stdout(
    stream: list[dict[str, Any]],
    issues: list[dict[str, Any]],
    invocation: int,
    *,
    whole: bool = True,
) -> list[_Step]:
    """One invocation or its missing suffix in the headless JSON projection."""
    steps: list[_Step] = []
    owner: dict[str, _Step] = {}
    current: _Step | None = None
    for event in stream:
        kind = event.get("type")
        if event.get("truncated") is True:
            issues.append(
                {"reason": "truncated_json_event", "invocation": invocation, "type": kind}
            )
        phase = event.get("phase") if kind == "status" else None
        if phase == "step_start" or (current is None and kind in {"thinking", "text", "tool_call"}):
            current = _Step("agent")
            steps.append(current)
        if current is not None and kind in {"thinking", "text"}:
            text = str(event.get("text") or "")
            if kind == "thinking":
                current.reasoning += text
            else:
                current.message = f"{current.message}{text}"
        elif current is not None and kind == "tool_call":
            call = AtifToolCall(
                tool_call_id=str(event.get("callId") or ""),
                function_name=str(event.get("tool") or ""),
                arguments=_arguments(event.get("input")),
                extra=_mcp(str(event.get("tool") or "")),
            )
            current.calls.append(call)
            owner[call.tool_call_id] = current
        elif kind == "tool_result":
            call_id = str(event.get("callId") or "")
            holder = owner.get(call_id)
            if holder is not None and call_id not in holder.results:
                holder.results[call_id] = AtifObservationResult(
                    source_call_id=call_id,
                    content=str(event.get("result") or ""),
                    extra={"orbit": {"is_error": True}} if event.get("status") == "error" else None,
                )
        elif phase == "step_end":
            if current is not None and event.get("usage") is not None:
                try:
                    current.metrics = _metrics(event["usage"])
                except ValueError:
                    issues.append({"reason": "invalid_token_usage", "invocation": invocation})
            current = None
        elif phase == "turn_end" and (ended := _ended(event.get("reason"))):
            steps.append(_Step("system", ended))
        elif kind == "error":
            steps.append(_Step("system", error_text(event.get("message")) or "dsh failed"))
        elif kind == "final" and isinstance(answer := event.get("text"), str) and answer:
            # dsh summarizes the last assistant message with text, even if later
            # steps made only tool calls. Its final event is exempt from clipping.
            last_text = next(
                (s for s in reversed(steps) if s.source == "agent" and s.message), None
            )
            if last_text is not None:
                last_text.message = answer
            elif whole:
                steps.append(_Step("agent", answer))
    return steps


def _emit(builder: TrajectoryBuilder, step: _Step) -> None:
    if step.source != "agent":
        builder.add(source=step.source, message=step.message, timestamp=step.timestamp)
        return
    if not (step.message or step.reasoning or step.calls):
        return
    results = [
        step.results[call.tool_call_id] for call in step.calls if call.tool_call_id in step.results
    ]
    builder.add(
        source="agent",
        message=step.message,
        timestamp=step.timestamp,
        model_name=step.model,
        reasoning_content=step.reasoning or None,
        tool_calls=step.calls or None,
        observation=AtifObservation(results=results) if results else None,
        metrics=step.metrics,
        extra={"orbit": {"native_event_ids": step.ids}} if step.ids else None,
    )


def _session(
    context: TrajectoryParseContext, path: Path
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """A session log's header, its events, and issues for lines that are not JSON.

    A forked subagent's log starts with the history it inherited, up to its marker.
    """
    events, issues = native_events(context, path)
    header = events[0] if events and events[0].get("type") == "session" else {}
    events = events[1:] if header else events
    if header.get("isSeeded") is True:
        cut = max(
            (
                index
                for index, event in enumerate(events)
                if event.get("type") == "session/end-seed"
                and isinstance(event.get("data"), dict)
                and event["data"].get("inherited") is True
            ),
            default=-1,
        )
        events = events[cut + 1 :]
    return header, events, issues


def _header(path: Path) -> dict[str, Any]:
    with path.open("rb") as handle:
        line = handle.readline()
    try:
        header = json.loads(line)
    except ValueError:
        return {}
    return header if isinstance(header, dict) else {}


def _all(trajectories: list[AtifTrajectory]) -> list[AtifTrajectory]:
    found: list[AtifTrajectory] = []
    for trajectory in trajectories:
        found.append(trajectory)
        found.extend(_all(list(trajectory.subagent_trajectories or ())))
    return found


def _metrics(usage: Any) -> AtifMetrics | None:
    """A model call's ``usage``; raises ``ValueError`` when it cannot be read.

    dsh's ``inputTokens`` leaves out the cache reads and writes, which the prompt adds
    back; its ``outputTokens`` includes reasoning.
    """
    if not isinstance(usage, dict):
        raise ValueError(f"not a usage object: {usage!r}")
    cached = token_count(usage.get("cacheReadTokens"), optional=True)
    written = token_count(usage.get("cacheWriteTokens"), optional=True)
    prompt = token_count(usage.get("inputTokens")) + cached + written
    return call_metrics(prompt, token_count(usage.get("outputTokens")), cached)


def _ended(reason: Any) -> str | None:
    """Why a turn did not complete, or nothing when it did."""
    if isinstance(reason, dict) and reason.get("kind") == "completed":
        return None
    if isinstance(reason, dict) and reason.get("kind") == "error":
        error = reason.get("error") if isinstance(reason.get("error"), dict) else {}
        code, message = error.get("code"), error.get("message")
        detail = ": ".join(str(part) for part in (code, message) if part)
        return f"dsh turn failed: {detail}" if detail else "dsh turn failed"
    if isinstance(reason, dict) and isinstance(reason.get("kind"), str):
        return f"dsh turn ended: {reason['kind']}"
    return "dsh reported no turn outcome"


def _turn_error(turns: list[list[dict[str, Any]]] | None, prompts: int) -> str | None:
    """The failure outside a turn of the invocation that sent the last prompt seen."""
    if turns is None or not 0 < prompts <= len(turns):
        return None
    return _runner_error(turns[prompts - 1])


def _runner_error(events: list[dict[str, Any]]) -> str | None:
    """A failure outside any turn: an ``error`` event in a stream that has no ``final``."""
    if any(event.get("type") == "final" for event in events):
        return None
    return next(
        (
            error_text(event.get("message")) or "dsh failed"
            for event in reversed(events)
            if event.get("type") == "error"
        ),
        None,
    )


def _session_id(events: list[dict[str, Any]]) -> str | None:
    for event in events:
        value = event.get("sessionId") if event.get("type") in {"session", "final"} else None
        if isinstance(value, str) and value:
            return value
    return None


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


def _mcp(name: str) -> dict[str, Any] | None:
    """An MCP tool's logical server and tool, from its ``mcp__<server>__<tool>`` name.

    A server name holds no ``__`` and does not end in ``_``, so the first ``__`` ends it. A
    name dsh shortened or changed ends in its hash and names neither; one whose tool's own
    name ends like that is left unnamed too.
    """
    server, separator, tool = name.removeprefix("mcp__").partition("__")
    if (
        not name.startswith("mcp__")
        or not (separator and server and tool)
        or _HASHED.fullmatch(name)
    ):
        return None
    return {"orbit": {"mcp": {"server": server, "tool": tool}}}


def _agent(context: TrajectoryParseContext) -> AtifAgent:
    return AtifAgent(name="dsh", version=context.agent_version, model_name=context.model or None)


def _extra(
    context: TrajectoryParseContext, issues: list[dict[str, Any]], *, native: bool
) -> dict[str, Any] | None:
    data: dict[str, Any] = {}
    if issues:
        data["parse_issues"] = issues
    if not native:
        data["limitations"] = [
            "Only the CLI's JSON events are available; the native session is absent."
        ]
    if context.incomplete:
        data["incomplete"] = True
        data["incomplete_reason"] = context.incomplete_reason or "interrupted"
    return {"orbit": data} if data else None
