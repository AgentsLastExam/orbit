"""Desktop operations shared by the screenshot policies."""

from __future__ import annotations

import base64
import struct
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from io import BytesIO
from typing import Any

from PIL import Image

from orbit.core.env import ActionResult, ExtraTool, Observation, PolicyAction, PolicyCommand
from orbit.core.errors import AgentError
from orbit.core.trace import DesktopAction

GRID = 1000
PIXELS_PER_CLICK = 100
type Body = dict[str, Any]


@dataclass(frozen=True)
class Decision:
    actions: list[PolicyAction]
    text: str
    response_id: str | None

    def __post_init__(self) -> None:
        if not isinstance(self.text, str):
            raise AgentError("invalid computer-use text")
        if self.response_id is not None and not isinstance(self.response_id, str):
            raise AgentError("invalid computer-use response ID")
        if not self.actions and not self.text.strip():
            raise AgentError("empty computer-use decision")
        for action in self.actions:
            if action.type == "type" and action.text is None:
                raise AgentError("missing computer-use text")
            if action.type == "scroll" and (
                not action.direction or (action.amount is not None and action.amount < 1)
            ):
                raise AgentError("invalid scroll")
        if any(a.type == "screenshot" for a in self.actions[:-1]):
            raise AgentError("only the final screen of a batch is observable")


@dataclass(frozen=True)
class Call:
    name: str
    id: str | None
    actions: list[PolicyAction]


@dataclass(frozen=True)
class Result:
    call: Call
    ok: bool
    text: str


def extra_schema(name: ExtraTool) -> Body:
    description = "Run Bash or Windows PowerShell" if name == "shell" else "Execute Python 3 code"
    return {
        "name": name,
        "description": description + " as the sandbox agent. Timeout 30 seconds.",
        "parameters": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
            "additionalProperties": False,
        },
    }


class Conversation:
    """Pair ordered calls with results, including calls that expand into several actions."""

    def __init__(self, model: str, max_tokens: int):
        self.model = model
        self.max_tokens = max_tokens
        self.pending: list[Call] = []
        self.extras: dict[ExtraTool, Body] = {}
        self.mime = "image/png"
        self.window: int | None = None
        self.overlap = 0
        self.frames: deque[tuple[int, Callable[[], None]]] = deque()
        self.size: tuple[int, int] | None = None

    @property
    def frame_steps(self) -> tuple[int, ...]:
        return tuple(step for step, _ in self.frames)

    def remember(self, step: int, remove: Callable[[], None]) -> None:
        self.frames.append((step, remove))
        if self.window and len(self.frames) > self.window:
            for _ in range(self.window - self.overlap):
                self.frames.popleft()[1]()

    def extra(self, name: str, arguments: Body) -> PolicyCommand:
        if name in self.extras and isinstance(arguments, dict) and set(arguments) == {"command"}:
            return PolicyCommand(type=name, command=arguments["command"])
        raise AgentError("unexpected or invalid extra tool")

    def decide(
        self, calls: list[Call], text: str, rid: str | None, *, optional_ids: bool = False
    ) -> Decision:
        ids = [c.id for c in calls if not optional_ids or c.id is not None]
        if any(not isinstance(i, str) or not i for i in ids) or len(set(ids)) != len(ids):
            raise AgentError("missing or duplicate tool call id")
        self.pending = calls
        return Decision([a for c in calls for a in c.actions], text, rid)

    def results(self, observation: Observation) -> Iterator[Result]:
        results = iter(observation.results)
        failed = False
        for call in self.pending:
            outcomes = [
                next(results, ActionResult(ok=True, text="accepted"))
                for a in call.actions
                if a.type != "screenshot"
            ]
            if failed:
                yield Result(
                    call, False, "Not executed: an earlier computer action in this turn failed."
                )
                continue
            failed = any(not r.ok for r in outcomes)
            yield Result(call, not failed, "\n".join(r.text for r in outcomes) or "captured")


def frame(png: bytes | None, mime: str = "image/png") -> tuple[str, tuple[int, int]]:
    if (
        not png
        or len(png) < 24
        or not png.startswith(b"\x89PNG\r\n\x1a\n")
        or png[12:16] != b"IHDR"
    ):
        raise AgentError("computer-use received an invalid PNG screenshot")
    size = struct.unpack(">II", png[16:24])
    if 0 in size:
        raise AgentError("computer-use received an empty screenshot")
    if mime == "image/webp":
        buf = BytesIO()
        with Image.open(BytesIO(png)) as source:
            source.save(buf, "WEBP", lossless=True, exact=True, method=1)
        png = buf.getvalue()
    return base64.b64encode(png).decode(), size


def point(x: float, y: float, size: tuple[int, int] | None) -> tuple[float, float]:
    """A pixel needs the observed dimensions. Grid coordinates include the far edge."""
    if size is None:
        if not all(type(v) in (int, float) and 0 <= v <= GRID for v in (x, y)):
            raise AgentError("computer-use coordinates are outside the grid")
        return x, y
    if not all(
        type(v) in (int, float) and 0 <= v < limit for v, limit in zip((x, y), size, strict=True)
    ):
        raise AgentError("computer-use coordinates are outside the screenshot")
    return x * GRID / size[0], y * GRID / size[1]


def wait(seconds: float) -> DesktopAction:
    if type(seconds) not in (int, float) or not 0 <= seconds <= 300:
        raise AgentError("computer-use wait duration must be between 0 and 300 seconds")
    return DesktopAction(type="wait", duration_ms=round(seconds * 1000))


def chord(keys: list[str]) -> DesktopAction:
    if (
        not isinstance(keys, list)
        or not keys
        or not all(isinstance(k, str) and k.strip() for k in keys)
    ):
        raise AgentError("computer-use requires nonempty key names")
    aliases = {
        "control_l": "ctrl",
        "control_r": "ctrl",
        "control": "ctrl",
        "shift_l": "shift",
        "shift_r": "shift",
        "alt_l": "alt",
        "alt_r": "alt",
    }
    return DesktopAction(type="key", keys=tuple(aliases.get(k.lower(), k) for k in keys))
