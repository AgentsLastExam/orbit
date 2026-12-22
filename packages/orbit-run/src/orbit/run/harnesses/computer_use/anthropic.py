"""The Anthropic Messages desktop conversation."""

from __future__ import annotations

import json
from typing import Any

from orbit.core.env import Observation
from orbit.core.errors import AgentError
from orbit.core.trace import DesktopAction

from .common import GRID, Body, Call, Conversation, Decision, chord, frame, point, wait

#: Members whose results or stateful inputs Orbit's stepwise environment cannot represent.
_DISABLED_MEMBERS = (
    "zoom",
    "middle_click",
    "triple_click",
    "left_mouse_down",
    "left_mouse_up",
    "cursor_position",
    "hold_key",
)

#: Anthropic's computer-use action names mapped onto ours. Anything missing is refused
#: rather than approximated: dispatching something near what the model asked for is how a
#: trajectory quietly stops being evidence of what happened.
_ACTIONS = {
    "key": "key",
    "type": "type",
    "mouse_move": "move",
    "left_click": "click",
    "left_click_drag": "drag",
    "right_click": "right_click",
    "double_click": "double_click",
    "screenshot": "screenshot",
    "scroll": "scroll",
    "wait": "wait",
}


def _computer_tool(model: str) -> dict[str, Any]:
    if model.lower().startswith("claude"):
        return {
            "type": "computer_toolset_20260801",
            "configs": {name: {"enabled": False} for name in _DISABLED_MEMBERS},
        }
    return {
        "name": "computer",
        "description": (
            "Control the visible desktop with exactly one action per call. Coordinates "
            "use a 0-1000 grid. One screenshot follows the entire batch."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": list(_ACTIONS)},
                "coordinate": {
                    "type": "array",
                    "items": {"type": "integer", "minimum": 0, "maximum": GRID},
                    "minItems": 2,
                    "maxItems": 2,
                },
                "to": {
                    "type": "array",
                    "items": {"type": "integer", "minimum": 0, "maximum": GRID},
                    "minItems": 2,
                    "maxItems": 2,
                },
                "text": {"type": "string"},
                "keys": {"type": "array", "items": {"type": "string"}},
                "scroll_direction": {
                    "type": "string",
                    "enum": ["up", "down", "left", "right"],
                },
                "scroll_amount": {"type": "integer", "minimum": 1},
            },
            "required": ["action"],
        },
    }


def translate_action(raw: dict[str, Any]) -> DesktopAction:
    """Convert one computer-use tool call."""
    name = str(raw.get("action", "")).lower()
    if name not in _ACTIONS:
        raise AgentError(f"unsupported computer-use action {name!r}")
    kind = _ACTIONS[name]

    coordinate = raw.get("coordinate")
    raw_keys = raw.get("keys", raw.get("text")) if kind == "key" else None
    if isinstance(raw_keys, str):
        try:
            decoded_keys = json.loads(raw_keys)
        except json.JSONDecodeError:
            decoded_keys = raw_keys
    else:
        decoded_keys = raw_keys
    key_values = decoded_keys if isinstance(decoded_keys, list) else [decoded_keys]
    key_parts = [
        part
        for value in key_values
        if isinstance(value, str)
        for part in value.replace("-", "+").replace(" ", "+").split("+")
        if part.strip()
    ]
    if kind == "key":
        return chord(key_parts)
    if kind == "type" and not isinstance(raw.get("text"), str):
        raise AgentError("computer-use requires text")
    if kind == "scroll" and raw.get("scroll_direction") not in ("left", "right", "up", "down"):
        raise AgentError("computer-use requires a scroll direction")
    if kind in ("move", "drag") and (not coordinate or (kind == "drag" and not raw.get("to"))):
        raise AgentError("computer-use requires mouse coordinates")
    for pos in (coordinate, raw.get("to")):
        if pos is not None and (
            not isinstance(pos, list)
            or len(pos) != 2
            or not all(type(x) in (int, float) and 0 <= x <= GRID for x in pos)
        ):
            raise AgentError("computer-use coordinates are outside the grid")
    return DesktopAction(
        type=kind,  # type: ignore[arg-type]
        coordinate=tuple(coordinate) if coordinate else None,  # type: ignore[arg-type]
        to=tuple(raw["to"]) if raw.get("to") else None,
        text=raw.get("text") if kind == "type" else None,
        direction=raw.get("scroll_direction"),
        amount=raw.get("scroll_amount"),
        duration_ms=raw.get("duration_ms"),
    )


def _toolset_actions(
    name: str, arguments: dict[str, Any], screen_size: tuple[int, int] | None
) -> list[DesktopAction]:
    if name in _DISABLED_MEMBERS or name not in _ACTIONS:
        raise AgentError(f"unsupported computer-use member {name!r}")
    raw = dict(arguments, action=name)
    if name not in {"type", "key"} and raw.get("text"):
        raise AgentError("computer-use mouse modifiers are not supported")
    if name == "left_click_drag":
        raw["to"] = raw.get("coordinate")
        raw["coordinate"] = raw.get("start_coordinate")
    for key in ("coordinate", "to"):
        coordinate = raw.get(key)
        if coordinate is None:
            continue
        if screen_size is None:
            raise AgentError("computer-use coordinates require a screenshot first")
        if not isinstance(coordinate, list) or len(coordinate) != 2:
            raise AgentError("invalid computer-use coordinates")
        raw[key] = list(point(*coordinate, screen_size))
    if name in {"mouse_move", "left_click_drag"} and (
        raw.get("coordinate") is None or (name == "left_click_drag" and raw.get("to") is None)
    ):
        raise AgentError("computer-use mouse actions require explicit coordinates")
    repeat = raw.get("repeat", 1) if name == "key" else 1
    if type(repeat) is not int or not 1 <= repeat <= 100:
        raise AgentError("computer-use key repeat must be between 1 and 100")
    if name == "wait":
        return [wait(raw["duration"])]
    return [translate_action(raw)] * repeat


class Messages(Conversation):
    path = "/v1/messages"

    def __init__(self, model: str, max_tokens: int):
        super().__init__(model, max_tokens)
        self.native = model.lower().startswith("claude")
        self.messages: list[Body] = []

    def request(self, observation: Observation) -> Body:
        content: list[Body] = []
        if observation.instruction:
            content.append({"type": "text", "text": observation.instruction})
        for result in self.results(observation):
            item: Body = {
                "type": "tool_result",
                "tool_use_id": result.call.id,
                "content": [{"type": "text", "text": result.text}],
            }
            if self.native and result.call.name not in self.extras:
                item["toolset_name"] = "computer"
            if not result.ok:
                item["is_error"] = True
            content.append(item)
        if observation.screenshot_png:
            data, self.size = frame(observation.screenshot_png, self.mime)
            parts = content[-1]["content"] if self.pending else content
            image = {
                "type": "image",
                "source": {"type": "base64", "media_type": self.mime, "data": data},
            }
            parts.append(image)
            self.remember(observation.step, lambda: parts.remove(image))
        self.messages.append({"role": "user", "content": content})
        tools = [_computer_tool(self.model)]
        for spec in self.extras.values():
            tools.append(
                {
                    "name": spec["name"],
                    "description": spec["description"],
                    "input_schema": spec["parameters"],
                }
            )
        return {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "messages": self.messages,
            "tools": tools,
        }

    def parse(self, reply: Body) -> Decision:
        content = reply["content"]
        if reply.get("stop_reason") in {"max_tokens", "refusal"}:
            raise AgentError("computer-use model did not complete its response")
        self.messages.append({"role": "assistant", "content": content})
        text = "".join(b["text"] for b in content if b["type"] == "text")
        calls = []
        for block in content:
            if block["type"] != "tool_use":
                continue
            name = block["name"]
            if name in self.extras and not block.get("toolset_name"):
                batch = [self.extra(name, block["input"])]
            elif self.native:
                if block.get("toolset_name") != "computer":
                    raise AgentError("computer-use received an unexpected toolset")
                batch = _toolset_actions(name, block["input"], self.size)
            elif name == "computer":
                batch = [translate_action(block["input"])]
            else:
                raise AgentError("computer-use received an unexpected tool")
            calls.append(Call(name, block.get("id"), batch))
        return self.decide(calls, text, reply.get("id"))
