"""The Anthropic Messages desktop conversation."""

from __future__ import annotations

import json
from typing import Any

from atif.v2 import ContentPart

from orbit.core.env import Observation
from orbit.core.env import PolicyCall as Call
from orbit.core.errors import AgentError
from orbit.core.trace import DesktopAction

from .actions import zoom
from .common import GRID, Body, Decision, chord, point, reasoning, wait
from .conversation import Conversation


def fit_screenshot(width: int, height: int) -> tuple[int, int]:
    """The computer toolset enforces both a long edge and a budget of 28px tiles."""
    scale = min(1.0, 2576 / max(width, height))
    while True:
        w, h = max(1, int(width * scale)), max(1, int(height * scale))
        if ((w + 27) // 28) * ((h + 27) // 28) <= 4784:
            return w, h
        scale = min((w - 1) // 28 * 28 / width, (h - 1) // 28 * 28 / height)


#: Anthropic's computer-use action names mapped onto ours. Anything missing is refused
#: rather than approximated: dispatching something near what the model asked for is how a
#: trajectory quietly stops being evidence of what happened.
_ACTIONS = {
    "key": "key",
    "type": "type",
    "mouse_move": "move",
    "left_click": "click",
    "left_mouse_down": "mouse_down",
    "left_mouse_up": "mouse_up",
    "cursor_position": "cursor_position",
    "hold_key": "hold_key",
    "middle_click": "click",
    "triple_click": "click",
    "left_click_drag": "drag",
    "right_click": "right_click",
    "double_click": "double_click",
    "screenshot": "screenshot",
    "scroll": "scroll",
    "wait": "wait",
}


def _computer_tool() -> Body:
    return {"type": "computer_toolset_20260801"}


def translate_action(raw: dict[str, Any]) -> DesktopAction:
    """Convert one computer-use tool call."""
    name = str(raw.get("action", "")).lower()
    if name not in _ACTIONS:
        raise AgentError(f"unsupported computer-use action {name!r}")
    kind = _ACTIONS[name]

    coordinate = raw.get("coordinate")
    raw_keys = raw.get("keys", raw.get("text")) if kind in ("key", "hold_key") else None
    if kind in ("key", "hold_key"):
        if isinstance(raw_keys, str) and raw_keys.startswith("["):
            try:
                decoded = json.loads(raw_keys)
            except json.JSONDecodeError:
                pass
            else:
                if isinstance(decoded, list):
                    raw_keys = decoded
        if isinstance(raw_keys, str):
            if raw_keys in ("+", "-"):
                raw_keys = [raw_keys]
            elif raw_keys.endswith("++"):
                raw_keys = [*raw_keys[:-2].split("+"), "+"]
            else:
                raw_keys = raw_keys.replace(" ", "+").split("+")
        key = chord(raw_keys)
        if kind == "key":
            return key
        return DesktopAction(
            type="hold_key", keys=key.keys, duration_ms=wait(raw["duration"]).duration_ms
        )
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
        button="middle" if name == "middle_click" else None,
        clicks=3 if name == "triple_click" else None,
        direction=raw.get("scroll_direction"),
        amount=raw.get("scroll_amount"),
        duration_ms=raw.get("duration_ms"),
    )


def _toolset_actions(
    name: str, arguments: dict[str, Any], screen_size: tuple[int, int] | None
) -> list[DesktopAction]:
    if name == "zoom":
        if screen_size is None:
            raise AgentError("zoom requires a screenshot first")
        return [zoom(arguments.get("region"), screen_size)]
    if name not in _ACTIONS:
        raise AgentError(f"unsupported computer-use member {name!r}")
    raw = dict(arguments, action=name)
    if name == "cursor_position":
        if screen_size is None:
            raise AgentError("cursor position requires a screenshot first")
        return [DesktopAction(type="cursor_position", cursor_size=screen_size)]
    modifiers = None
    if name not in {"type", "key", "hold_key"} and raw.get("text"):
        if _ACTIONS[name] not in {"click", "right_click", "double_click", "drag", "scroll"}:
            raise AgentError("unexpected mouse modifiers")
        modifiers = tuple(raw["text"].lower().split("+"))
        if not set(modifiers) <= {"ctrl", "alt", "shift", "super"}:
            raise AgentError("invalid mouse modifiers")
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
    action = translate_action(raw)
    if modifiers:
        action = action.model_copy(update={"keys": modifiers})
    return [action] * repeat


class Messages(Conversation):
    path = "/v1/messages"
    pixel_functions = True

    def request(self, observation: Observation) -> Body:
        content: list[Body] = []
        if observation.screenshot_png:
            data = self.encode_frame(observation)
        if not self.pending:
            content.append({"type": "text", "text": self.instruction(observation)})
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
            parts = content[-1]["content"] if self.pending else content
            image = {
                "type": "image",
                "source": {"type": "base64", "media_type": self.mime, "data": data},
            }
            parts.append(image)
            self.remember(observation.step, lambda: parts.remove(image))
        self.history.append({"role": "user", "content": content})
        tools = [_computer_tool()] if self.native else []
        for spec in self.schemas():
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
            "messages": self.history,
            "tools": tools,
        }

    def parse(self, reply: Body) -> Decision:
        content = reply["content"]
        if reply.get("stop_reason") in {"max_tokens", "refusal"}:
            raise AgentError("computer-use model did not complete its response")
        self.native_compacted = False
        self.native_summary = None
        for index in reversed(range(len(content))):
            block = content[index]
            if block["type"] == "compaction" and (
                block.get("content") or block.get("encrypted_content")
            ):
                # All desktop tools are synchronous. The next request can start here.
                self.native_boundary()
                self.native_summary = block.get("content")
                content = content[index:]
                break
        self.history.append({"role": "assistant", "content": content})
        parts: list[ContentPart | Call] = []
        for block in content:
            if block["type"] == "text":
                parts.append(ContentPart(type="text", text=block["text"]))
            elif block["type"] == "thinking":
                parts.append(reasoning(block.get("thinking"), block.get("signature")))
            elif block["type"] == "redacted_thinking":
                parts.append(reasoning(None, block.get("data")))
            if block["type"] != "tool_use":
                continue
            name = block["name"]
            if block.get("toolset_name"):
                if not self.native or block["toolset_name"] != "computer":
                    raise AgentError("computer-use received an unexpected toolset")
                parts.append(
                    Call(
                        name,
                        block.get("id"),
                        _toolset_actions(name, block["input"], self.size),
                        block["input"],
                    )
                )
            else:
                parts.append(self.function(name, block.get("id"), block["input"]))
        return self.decide(parts, reply.get("id"))
