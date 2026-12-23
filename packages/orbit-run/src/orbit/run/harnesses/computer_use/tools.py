"""Declare extra tools once. Only the episode's sandbox runs their commands."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from orbit.core.env import PolicyCommand
from orbit.core.errors import AgentError, ConfigError
from orbit.core.taskspec import OperatingSystem
from orbit.run import guestd

from .common import Body

type ParameterType = Literal["string", "integer", "number", "boolean"]
type Parameters = dict[
    Annotated[str, Field(pattern=r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")], ParameterType
]


class ToolDefinition(BaseModel):
    """A fixed guest command accepting one JSON object as its final argument."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    description: str = Field(min_length=1)
    parameters: Parameters
    argv: tuple[str, ...] = Field(min_length=1)


class Tool:
    def __init__(
        self,
        name: str,
        description: str,
        parameters: Parameters,
        argv: tuple[str, ...] = (),
    ):
        self.name = name
        self.description = description
        self.parameters = parameters
        self.argv = argv

    def schema(self) -> Body:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": {
                "type": "object",
                "properties": {k: {"type": v} for k, v in self.parameters.items()},
                "required": list(self.parameters),
                "additionalProperties": False,
            },
        }

    def parse(self, args: Body) -> PolicyCommand:
        types = {"string": (str,), "integer": (int,), "number": (float, int), "boolean": (bool,)}
        if (
            not isinstance(args, dict)
            or args.keys() != self.parameters.keys()
            or any(type(args[k]) not in types[t] for k, t in self.parameters.items())
        ):
            raise AgentError(f"invalid arguments to {self.name}")
        if self.name == "shell" and (not args["command"].strip() or "\x00" in args["command"]):
            raise AgentError("invalid shell command")
        if len(json.dumps(args, allow_nan=False)) > 32768:
            raise AgentError("extra tool arguments exceed 32768 characters")
        return PolicyCommand(name=self.name, arguments=args)

    def __call__(self, call: PolicyCommand, os: OperatingSystem) -> list[str]:
        if call.name != self.name:
            raise AgentError("invalid tool dispatch")
        args = self.parse(call.arguments).arguments
        if self.name == "shell":
            command = str(args["command"])
            if os is OperatingSystem.WINDOWS:
                return ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command]
            return ["/bin/bash", "-c", command]
        data = json.dumps(args, allow_nan=False)
        if self.argv:
            return [*self.argv, data]
        source = Path(__file__).with_name("file_tools.py").read_text(encoding="utf-8")
        return [guestd.PYTHON[os.value], "-I", "-c", source, self.name, data]


_BUILTINS = {
    t.name: t
    for t in (
        Tool(
            "shell",
            "Run a Bash or Windows PowerShell command in the sandbox. Timeout 30 seconds.",
            {"command": "string"},
        ),
        Tool(
            "read_file",
            "Read up to 200 lines of a UTF-8 file from start_line (1 for the beginning).",
            {"path": "string", "start_line": "integer"},
        ),
        Tool(
            "write_file",
            "Create or overwrite a UTF-8 file with content.",
            {"path": "string", "content": "string"},
        ),
        Tool(
            "edit_file",
            "Replace one unique exact match of old with new in a UTF-8 file.",
            {"path": "string", "old": "string", "new": "string"},
        ),
        Tool(
            "glob",
            "List up to 100 matching paths under a directory using a relative glob pattern.",
            {"path": "string", "pattern": "string"},
        ),
        Tool(
            "grep",
            "Find a regular expression in a UTF-8 file or directory tree. Up to 100 matches.",
            {"path": "string", "pattern": "string"},
        ),
    )
}


def resolve_tools(entries: tuple[str | ToolDefinition, ...], reserved: set[str]) -> dict[str, Tool]:
    tools = {}
    for entry in entries:
        if isinstance(entry, str):
            if entry not in _BUILTINS:
                raise ConfigError(f"unknown extra tool {entry}")
            tool = _BUILTINS[entry]
        else:
            if (
                entry.name in _BUILTINS
                or not entry.argv[0].strip()
                or any("\x00" in v for v in entry.argv)
            ):
                raise ConfigError("invalid or reserved guest command")
            tool = Tool(entry.name, entry.description, entry.parameters, entry.argv)
        if tool.name in tools or tool.name in reserved:
            raise ConfigError(f"duplicate or reserved tool {tool.name}")
        tools[tool.name] = tool
    return tools
