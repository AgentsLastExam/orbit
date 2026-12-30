"""Canonical CLI tool semantics, preserving native names and arguments on the action."""

from __future__ import annotations

from collections import deque
from typing import Any

import atif
from atif.v2 import (
    Action,
    CanonicalAction,
    CanonicalMcpProvenance,
    CanonicalResourceDiscovery,
    CanonicalScriptExec,
    CanonicalSearch,
)

from orbit.core.errors import TrajectoryReferenceError
from orbit.core.trajectory import ORBIT
from orbit.run.desktop_actions import desktop_mcp
from orbit.run.tools import CUA_DESKTOP_NAME

_BUILTIN = atif.BuiltinActionNormalizer()
_ALIASES = {
    "readfile": "read_file",
    "writefile": "write_file",
    "editfile": "edit_file",
    "fetchurl": "web_fetch",
    "run_in_terminal": "shell",
    "run_bash_command": "shell",
    "run_terminal_command": "shell",
    "terminal_command": "shell",
    "file_write": "write_file",
    "search_file": "search_files",
    "sessions_spawn": "spawn_agent",
    "multi_agent.spawn_agent": "spawn_agent",
    "multi_agent.send_input": "send_message",
    "multi_agent_v1__spawn_agent": "spawn_agent",
    "delegate": "subagent",
}


class ToolResults[T]:
    """Pair ordered native records before emitting ATIF steps in call order.

    A later use of the same ID starts a new slot even if the older call was
    interrupted. An observation can fill only the most recent slot.
    """

    def __init__(self) -> None:
        self._slots: dict[str, deque[T | None]] = {}

    def call(self, key: str) -> None:
        self._slots.setdefault(key, deque()).append(None)

    def result(self, key: str, value: T) -> None:
        slots = self._slots.get(key)
        if not slots:
            return  # The transcript has no call for this observation.
        if slots[-1] is not None:
            raise TrajectoryReferenceError(f"duplicate results for tool call {key!r}")
        slots[-1] = value

    def take(self, key: str) -> T | None:
        return self._slots[key].popleft()


def cli_action(
    *,
    action_id: str,
    name: str,
    arguments: dict[str, Any],
    mcp_arguments: dict[str, Any] | None = None,
    extensions: dict[str, Any] | None = None,
    parent_action_id: str | None = None,
) -> Action:
    details = dict((extensions or {}).get(ORBIT, {}))
    mcp = details.pop("mcp", None)
    action = Action(
        action_id=action_id,
        type="tool",
        name=name,
        arguments=arguments,
        parent_action_id=parent_action_id,
        extensions={ORBIT: details} if details else None,
    )
    if mcp and mcp.get("server") and mcp.get("tool"):
        provenance = CanonicalMcpProvenance(server_name=mcp["server"], tool_name=mcp["tool"])
        canonical = None
        if mcp["server"] == CUA_DESKTOP_NAME:
            # A CLI may wrap the server's arguments in its own native call.
            canonical = desktop_mcp(
                mcp["tool"], arguments if mcp_arguments is None else mcp_arguments
            )
        if canonical:
            canonical = canonical.model_copy(update={"mcp": provenance})
        else:
            canonical = CanonicalAction(type="mcp_tool", mcp=provenance)
        return action.model_copy(update={"canonical": canonical})
    # The native adapter knows whether a name is recoverable (e.g. shortened with a hash).
    if mcp or name.startswith("mcp__"):
        return action
    try:
        canonical = _canonical(action, arguments)
    except ValueError:
        # Malformed tool arguments are still evidence, including failed calls.
        return action
    return action.model_copy(update={"canonical": canonical}) if canonical else action


def _canonical(action: Action, args: dict[str, Any]) -> CanonicalAction | None:
    name = action.name.lower()
    if name == "tool_search_tool":
        query = args.get("query")
        if isinstance(query, str):
            return CanonicalAction(
                type="resource_discovery",
                resource_discovery=CanonicalResourceDiscovery(query=query),
            )
        return None
    if name == "web.run":
        query = args.get("query")
        if isinstance(query, str):
            return CanonicalAction(type="search", search=CanonicalSearch(query=query))
        return None
    if name in {"exec", "execute_code"} and isinstance(
        code := args.get("code", args.get("input")), str
    ):
        return CanonicalAction(type="script_exec", script_exec=CanonicalScriptExec(source=code))
    if name == "str_replace_editor" and args.get("command") == "view":
        name = "read_file"
    normalized = action.model_copy(update={"name": _ALIASES.get(name, name)})
    canonical = _BUILTIN.normalize(normalized)
    # The SDK infers a trajectory ID from native agent_id. Only the builder
    # can prove that a child was recorded and assign its document-local ID.
    if canonical and (subagent := canonical.subagent) and subagent.trajectory_id:
        subagent = subagent.model_copy(
            update={
                "agent_identifier": subagent.agent_identifier or subagent.trajectory_id,
                "trajectory_id": None,
            }
        )
        canonical = canonical.model_copy(update={"subagent": subagent})
    return canonical
