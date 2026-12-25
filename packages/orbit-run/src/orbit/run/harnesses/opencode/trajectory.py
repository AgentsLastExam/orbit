"""Pure conversion of OpenCode evidence to ATIF."""

from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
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
    text_of,
)
from orbit.run.harnesses._actions import cli_action
from orbit.run.harnesses._diagnostics import error_text
from orbit.run.harnesses.base import (
    Invocation,
    NativeResult,
    call_metrics,
    epoch_time,
    invocations,
    json_lines,
    requested_session_id,
    token_count,
    unconverted,
)

#: ``OPENCODE_CONFIG_DIR``.
STATE = ".opencode-orbit"
#: Orbit's configuration document, which names each MCP server as declared.
CONFIG = f"{STATE}/orbit.json"
#: One export per invocation of the session and every session it spawned:
#: ``<root session id>/<time>/<session id>.json``.
EXPORTS = f"{STATE}/exports"
#: The custom provider every model call goes through.
PROVIDER = "orbit"
_DATA_URI = re.compile(r"data:([a-z]+/[a-z0-9.+-]+);base64,(.*)", re.DOTALL)
#: The image types ATIF records, by the type a data URI names.
_IMAGES = {
    "image/png": "image/png",
    "image/jpeg": "image/jpeg",
    "image/jpg": "image/jpeg",
    "image/gif": "image/gif",
    "image/webp": "image/webp",
}
#: Bookkeeping a session records that is no part of the conversation.
_BOOKKEEPING = frozenset({"agent-switched", "model-switched", "location-switched"})


def is_session_file(path: PurePosixPath, session_id: str) -> bool:
    return (
        path.parent.parent == PurePosixPath(EXPORTS, session_id)
        and not path.parent.name.startswith(".")
        and path.name == f"{session_id}.json"
    )


def read_result(stdout: str) -> NativeResult:
    """The session and final answer of one invocation's JSON events, and its error."""
    events, _ = json_lines(stdout)
    session_id = next(
        (
            event["sessionID"]
            for event in reversed(events)
            if isinstance(event.get("sessionID"), str) and event["sessionID"]
        ),
        None,
    )
    texts = _texts(events)
    error = next(
        (
            error_text(event.get("error")) or "opencode reported an error"
            for event in reversed(events)
            if event.get("type") == "error"
        ),
        None,
    )
    return NativeResult(session_id, texts[-1] if texts else None, error)


def parse_trajectory(context: TrajectoryParseContext) -> AtifTrajectory:
    recorded = invocations(context)
    expected = requested_session_id(context, recorded) or next(
        (found for item in reversed(recorded) if (found := read_result(item.stdout).session_id)),
        None,
    )
    issues: list[dict[str, Any]] = []
    exported = _latest_export(context, expected, issues)
    root = exported.get(expected or "")
    parse = _Parse(context, _mcp_servers(context), exported, issues)
    turns = _Turns(
        recorded, [read_result(item.stdout).error for item in recorded], root is not None
    )
    builder = _builder(context, context.trajectory_id, expected)
    if root is not None:
        parse.convert(builder, expected or "", root, turns)
    parse.rebuild(builder, turns, len(recorded))
    if not any(step.source == "agent" for step in builder.steps) and context.final_message:
        builder.add(source="agent", content=context.final_message)
    issues.extend(
        {"reason": "unlinked_subagent", "session_id": session_id}
        for session_id in sorted(set(exported) - parse.claimed - {expected})
    )
    issues.extend(
        {"reason": "unknown_message_type", "type": kind, "count": count}
        for kind, count in sorted(parse.unknown.items())
    )
    issues.extend(unconverted(context, _other_sessions(context, expected)))
    trajectory = builder.build(children=parse.children or None)
    extra = _extra(context, issues, native=root is not None)
    return trajectory.with_metadata(extensions=extra) if extra else trajectory


@dataclass
class _Turns:
    """The recorded invocations, matched in order to the prompts a session holds."""

    recorded: list[Invocation]
    failures: list[str | None]
    #: Whether a session export exists, so that a turn missing from it is an issue.
    native: bool
    #: The first invocation no prompt of the session has matched.
    pending: int = 0
    #: The invocation whose turn the session is in, if an invocation sent its prompt.
    current: int | None = None

    def match(self, prompt: str) -> int | None:
        """The next pending invocation that sent ``prompt``."""
        return next(
            (
                index
                for index in range(self.pending, len(self.recorded))
                if self.recorded[index].prompt == prompt
            ),
            None,
        )


@dataclass
class _Parse:
    """Conversion state shared by a session and the sessions it spawned."""

    context: TrajectoryParseContext
    servers: dict[str, str]
    exported: dict[str, dict[str, Any]]
    issues: list[dict[str, Any]]
    children: list[AtifTrajectory] = field(default_factory=list)
    claimed: set[str] = field(default_factory=set)
    #: The sessions being converted, which no call of theirs may embed again.
    converting: set[str] = field(default_factory=set)
    unknown: dict[str, int] = field(default_factory=dict)

    def convert(
        self,
        builder: TrajectoryBuilder,
        session_id: str,
        data: dict[str, Any],
        turns: _Turns | None = None,
        children: list[AtifTrajectory] | None = None,
    ) -> None:
        """Add one exported session's steps; ``turns`` match its prompts to invocations."""
        spawned = self.children if children is None else children
        self.converting.add(session_id)
        recorded_failure = False
        messages = data.get("messages")
        for message in messages if isinstance(messages, list) else ():
            if not isinstance(message, dict):
                continue
            kind = message.get("type") if isinstance(message.get("type"), str) else ""
            time = message.get("time") if isinstance(message.get("time"), dict) else {}
            timestamp = epoch_time(time.get("created"), 1000)
            if kind == "user":
                text = str(message.get("text") or "")
                if turns is not None:
                    _turn_failure(builder, turns, recorded_failure)
                    recorded_failure = False
                    matched = turns.match(text)
                    if matched is not None:
                        # Invocations whose prompt never reached the session come first.
                        self.rebuild(builder, turns, matched)
                        turns.pending = matched + 1
                    turns.current = matched
                builder.add(source="user", content=text, start_time=timestamp)
            elif kind == "assistant":
                self._assistant(builder, session_id, message, time, spawned)
            elif kind in {"synthetic", "system", "skill"}:
                builder.add(
                    source="system", content=str(message.get("text") or ""), start_time=timestamp
                )
            elif kind == "shell":
                output = message.get("output")
                text = output if isinstance(output, str) else json.dumps(output, sort_keys=True)
                builder.add(
                    source="system",
                    content=f"$ {message.get('command') or ''}\n{text if output else ''}".rstrip(),
                    start_time=timestamp,
                )
            elif kind == "compaction":
                summary = message.get("summary")
                if not isinstance(summary, str):
                    summary = f"compaction failed: {error_text(message.get('error'))}"
                    builder.add(source="system", content=summary, start_time=timestamp)
                else:
                    builder.compact(summary=summary, start_time=timestamp)
            elif kind == "idle":
                if message.get("outcome") not in (None, "succeeded"):
                    recorded_failure = True
                    failure = error_text(message.get("error")) or f"turn {message.get('outcome')}"
                    # A turn that ends on its last step's error repeats it.
                    last = builder.last_step
                    if last is None or (last.source, text_of(last)) != ("system", failure):
                        builder.add(source="system", content=failure, start_time=timestamp)
            elif kind not in _BOOKKEEPING:
                self.unknown[kind] = self.unknown.get(kind, 0) + 1
        if turns is not None:
            _turn_failure(builder, turns, recorded_failure)
            turns.current = None
        self.converting.discard(session_id)

    def rebuild(self, builder: TrajectoryBuilder, turns: _Turns, until: int) -> None:
        """The pending invocations before ``until``, each its prompt and JSON events."""
        for index in range(turns.pending, until):
            item = turns.recorded[index]
            if turns.native:
                self.issues.append(
                    {"reason": "prompt_not_in_native_session", "invocation": index + 1}
                )
            events, problems = json_lines(item.stdout)
            self.issues.extend({"invocation": index + 1, **problem} for problem in problems)
            builder.add(source="user", content=item.prompt)
            self.stdout_turn(builder, events)
            if failure := turns.failures[index]:
                builder.add(source="system", content=failure)
        turns.pending = max(turns.pending, until)

    def _assistant(
        self,
        builder: TrajectoryBuilder,
        session_id: str,
        message: dict[str, Any],
        time: dict[str, Any],
        spawned: list[AtifTrajectory],
    ) -> None:
        """One model call's message as a step, at the time its response finished streaming.

        ``created`` is when OpenCode sent the request, before the model output anything. A
        call that failed or was cut off before its stream finished takes the time it ended,
        as does its failure.
        """
        ended = epoch_time(time.get("completed"), 1000)
        texts: list[str] = []
        thoughts: list[str] = []
        calls: list[Action] = []
        observed: list[ActionResult] = []
        content = message.get("content")
        for part in content if isinstance(content, list) else ():
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text" and isinstance(part.get("text"), str):
                texts.append(part["text"])
            elif part.get("type") == "reasoning" and isinstance(part.get("text"), str):
                thoughts.append(part["text"])
            elif part.get("type") == "tool":
                call_id, name = str(part.get("id") or ""), str(part.get("name") or "")
                if any(call.action_id == call_id for call in calls):
                    self.issues.append(
                        {"reason": "duplicate_tool_call", "session_id": session_id, "id": call_id}
                    )
                    continue
                state = part.get("state") if isinstance(part.get("state"), dict) else {}
                calls.append(
                    cli_action(
                        action_id=call_id,
                        name=name,
                        arguments=_arguments(state.get("input")),
                        extensions=self._mcp(name),
                    )
                )
                if state.get("status") in ("completed", "error"):
                    observed.append(
                        self._result(builder, session_id, call_id, name, state, spawned)
                    )
        model = message.get("model") if isinstance(message.get("model"), dict) else {}
        builder.add(
            source="agent",
            content="\n\n".join(text for text in texts if text),
            start_time=epoch_time(time.get("streamed"), 1000) or ended,
            model_name=model.get("id") if isinstance(model.get("id"), str) else None,
            reasoning="\n\n".join(thoughts) or None,
            actions=calls or None,
            results=observed,
            metrics=self._usage(message.get("id"), message.get("tokens")),
        )
        if failure := error_text(message.get("error")):
            builder.add(source="system", content=failure, start_time=ended)

    def _result(
        self,
        builder: TrajectoryBuilder,
        session_id: str,
        call_id: str,
        name: str,
        state: dict[str, Any],
        spawned: list[AtifTrajectory],
    ) -> ActionResult:
        parts = self._content(state.get("content"))
        failure = error_text(state.get("error")) if state.get("status") == "error" else ""
        if failure:
            parts.insert(0, ContentPart(type="text", text=failure))
        refs: list[str] = []
        metadata = state.get("metadata") if isinstance(state.get("metadata"), dict) else {}
        child_id = metadata.get("sessionID") if name == "subagent" else None
        if isinstance(child_id, str) and (
            child := self._child(builder.trajectory_id, session_id, child_id, spawned)
        ):
            refs.append(child)
        content: str | list[ContentPart] = (
            "\n".join(part.text or "" for part in parts)
            if all(part.type == "text" for part in parts)
            else parts
        )
        return ActionResult(
            action_id=call_id,
            output=content,
            children=refs or None,
            errored=bool(state.get("status") == "error"),
        )

    def _child(
        self, trajectory_id: str, spawner: str, child_id: str, spawned: list[AtifTrajectory]
    ) -> str | None:
        """The trajectory ID of a session the ``spawner`` session's call started, embedded
        in the spawner's trajectory, ``trajectory_id``, the first time a call names it."""
        data = self.exported.get(child_id)
        info = data.get("info") if isinstance(data, dict) else None
        if not isinstance(info, dict):
            self.issues.append({"reason": "subagent_session_unavailable", "session_id": child_id})
            return None
        if info.get("parentID") != spawner or child_id in self.converting:
            return None
        trajectory_id = f"{trajectory_id}-subagent-{child_id}"
        if child_id in self.claimed:
            return trajectory_id
        self.claimed.add(child_id)
        builder = _builder(self.context, trajectory_id, child_id)
        nested: list[AtifTrajectory] = []
        self.convert(builder, child_id, data or {}, children=nested)
        if not builder.steps:
            builder.add(source="user", content=str(info.get("title") or ""))
        spawned.append(builder.build(children=nested or None))
        return trajectory_id

    def _content(self, value: Any) -> list[ContentPart]:
        parts: list[ContentPart] = []
        for item in value if isinstance(value, list) else ():
            if not isinstance(item, dict):
                continue
            if item.get("type") == "text":
                parts.append(ContentPart(type="text", text=str(item.get("text") or "")))
            elif item.get("type") == "file":
                parts.append(self._file(item))
        return parts

    def _file(self, item: dict[str, Any]) -> ContentPart:
        uri, mime = str(item.get("uri") or ""), str(item.get("mime") or "")
        match = _DATA_URI.fullmatch(uri)
        media = _IMAGES.get(match.group(1)) if match else None
        if match and media:
            try:
                data = base64.b64decode(match.group(2), validate=True)
            except (binascii.Error, ValueError):
                return ContentPart(type="text", text=f"[image {mime} with invalid base64]")
            blob = self.context.blobs.put(data, media_type=media)
            return ContentPart(
                type="image",
                source=media_source(blob),
            )
        # Any other file, an image ATIF has no type for included, is named, not embedded.
        shown = f"data:{match.group(1)}" if match else uri
        named = (str(item.get("name") or ""), mime, shown)
        return ContentPart(type="text", text=f"[file {' '.join(part for part in named if part)}]")

    def stdout_turn(self, builder: TrajectoryBuilder, events: list[dict[str, Any]]) -> None:
        """One turn from its JSON events alone: each model step's text and tool calls."""
        steps: dict[str, dict[str, Any]] = {}
        for event in events:
            part = event.get("part") if isinstance(event.get("part"), dict) else None
            if part is None or not isinstance(part.get("messageID"), str):
                continue
            step = steps.setdefault(part["messageID"], {"texts": {}, "tools": {}, "tokens": None})
            if event.get("type") == "text":
                key = str(part.get("id") or "")
                step["texts"][key] = step["texts"].get(key, "") + str(part.get("text") or "")
            elif event.get("type") == "tool_use":
                step["tools"][str(part.get("id") or "")] = part
            elif event.get("type") == "step_finish":
                step["tokens"] = part.get("tokens")
        for message_id, step in steps.items():
            calls, observed = [], []
            for call_id, part in step["tools"].items():
                name = str(part.get("tool") or "")
                state = part.get("state") if isinstance(part.get("state"), dict) else {}
                calls.append(
                    cli_action(
                        action_id=call_id,
                        name=name,
                        arguments=_arguments(state.get("input")),
                        extensions=self._mcp(name),
                    )
                )
                if state.get("status") not in ("completed", "error"):
                    continue
                failed = state.get("status") == "error"
                observed.append(
                    ActionResult(
                        action_id=call_id,
                        output=error_text(state.get("error"))
                        if failed
                        else str(state.get("output") or ""),
                        errored=bool(failed),
                    )
                )
            builder.add(
                source="agent",
                content="\n\n".join(text for text in step["texts"].values() if text),
                actions=calls or None,
                results=observed,
                metrics=self._usage(message_id, step["tokens"]),
            )

    def _usage(self, message_id: Any, tokens: Any) -> StepMetrics | None:
        """A model call's ``tokens``, if it recorded any; usage that cannot be read is an
        issue."""
        if tokens is None:
            return None
        try:
            return _metrics(tokens)
        except ValueError:
            self.issues.append({"reason": "invalid_token_usage", "message_id": message_id})
            return None

    def _mcp(self, name: str) -> dict[str, Any] | None:
        """``<server>_<tool>``, each as OpenCode normalizes it, for a configured server."""
        for normalized in sorted(self.servers, key=len, reverse=True):
            prefix = f"{normalized}_"
            if name.startswith(prefix) and len(name) > len(prefix):
                tool = name[len(prefix) :]
                return {ORBIT: {"mcp": {"server": self.servers[normalized], "tool": tool}}}
        return None


def _builder(
    context: TrajectoryParseContext, trajectory_id: str, session_id: str | None
) -> TrajectoryBuilder:
    return TrajectoryBuilder(
        trajectory_id=trajectory_id,
        session_id=session_id,
        agent=agent_metadata(
            name="opencode", version=context.agent_version, model_name=context.model or None
        ),
    )


def _turn_failure(builder: TrajectoryBuilder, turns: _Turns, recorded: bool) -> None:
    """How the current turn ended when only its stdout says so, after the turn's own steps."""
    if not recorded and turns.current is not None and (failure := turns.failures[turns.current]):
        builder.add(source="system", content=failure)


def _texts(events: list[dict[str, Any]]) -> list[str]:
    """Each text part's whole text, in order; OpenCode prints a part's later text as
    a continuation of what it printed."""
    texts: dict[str, str] = {}
    for event in events:
        part = event.get("part") if isinstance(event.get("part"), dict) else None
        if event.get("type") == "text" and part is not None:
            key = str(part.get("id") or "")
            texts[key] = texts.get(key, "") + str(part.get("text") or "")
    return [text for text in texts.values() if text]


def _latest_export(
    context: TrajectoryParseContext, session_id: str | None, issues: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """The newest export that holds the session: it and each session it spawned, by ID."""
    base = context.logs_dir / EXPORTS
    if not session_id or not (base / session_id).is_dir():
        issues.append({"reason": "native_session_unavailable", "session_id": session_id})
        return {}
    exports = sorted(
        (path for path in (base / session_id).iterdir() if path.is_dir()),
        key=lambda path: path.name,
        reverse=True,
    )
    for directory in (path for path in exports if not path.name.startswith(".")):
        sessions: dict[str, dict[str, Any]] = {}
        for path in sorted(directory.glob("*.json")):
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                issues.append(
                    {
                        "source": path.relative_to(context.logs_dir).as_posix(),
                        "reason": "malformed_json",
                        "detail": str(exc)[:500],
                    }
                )
                continue
            if isinstance(value, dict) and isinstance(value.get("messages"), list):
                sessions[path.stem] = value
        if session_id in sessions:
            return sessions
    issues.append({"reason": "native_session_unavailable", "session_id": session_id})
    return {}


def _other_sessions(context: TrajectoryParseContext, session_id: str | None) -> list[Path]:
    """The newest export of each other session Orbit exported in this home."""
    base = context.logs_dir / EXPORTS
    found = []
    for directory in sorted(base.iterdir()) if base.is_dir() else ():
        if directory.name == session_id or not directory.is_dir():
            continue
        exports = sorted(
            (path for path in directory.iterdir() if path.is_dir() and path.name[:1] != "."),
            reverse=True,
        )
        root = exports[0] / f"{directory.name}.json" if exports else None
        if root is not None and root.is_file():
            found.append(root)
    return found


def _mcp_servers(context: TrajectoryParseContext) -> dict[str, str]:
    """OpenCode's normalized name of each configured MCP server, to its declared name."""
    path = context.logs_dir / CONFIG
    try:
        value = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, ValueError):
        return {}
    mcp = value.get("mcp") if isinstance(value, dict) else None
    servers = mcp.get("servers") if isinstance(mcp, dict) else None
    return {
        normalized_name(str(name)): str(name)
        for name in (servers if isinstance(servers, dict) else ())
    }


def normalized_name(name: str) -> str:
    """A name as OpenCode spells it in a tool's name."""
    return re.sub(r"[^a-zA-Z0-9_-]", "_", name)


def _metrics(tokens: Any) -> StepMetrics | None:
    """A model call's ``tokens``; raises ``ValueError`` when they cannot be read.

    OpenCode counts cached input and reasoning apart. As the Gateway counts them, the prompt
    includes the cache reads and writes, and the completion the reasoning.
    """
    if not isinstance(tokens, dict):
        raise ValueError(f"not a usage object: {tokens!r}")
    cache = tokens.get("cache") or {}
    if not isinstance(cache, dict):
        raise ValueError(f"not a cache count: {cache!r}")
    read = token_count(cache.get("read"), optional=True)
    written = token_count(cache.get("write"), optional=True)
    thought = token_count(tokens.get("reasoning"), optional=True)
    return call_metrics(
        token_count(tokens.get("input")) + read + written,
        token_count(tokens.get("output")) + thought,
        read,
        written=written or None,
        reasoning=thought or None,
    )


def _arguments(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        # A call still streaming its input when the session ended.
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return {"raw": value}
        return decoded if isinstance(decoded, dict) else {"value": decoded}
    return {} if value is None else {"value": value}


def _extra(
    context: TrajectoryParseContext, issues: list[dict[str, Any]], *, native: bool
) -> dict[str, Any] | None:
    data: dict[str, Any] = {}
    if issues:
        data["parse_issues"] = issues
    if not native:
        data["limitations"] = [
            "No session export is available; each turn keeps only its prompt and JSON events."
        ]
    if context.incomplete:
        data["incomplete"] = True
        data["incomplete_reason"] = context.incomplete_reason or "interrupted"
    return {ORBIT: data} if data else None
