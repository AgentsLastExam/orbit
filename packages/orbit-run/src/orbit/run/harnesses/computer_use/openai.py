"""Responses desktop protocol and pixel actions adapted from CUA-Lite's GPT family."""

from __future__ import annotations

import json

from orbit.core.env import Observation
from orbit.core.errors import AgentError
from orbit.core.trace import DesktopAction

from .common import PIXELS_PER_CLICK, Body, Decision, chord, frame, point, wait


def functions() -> list[Body]:
    integer = {"type": "integer"}
    xy = {"x": integer, "y": integer}
    specs = {
        "click": ("Left click", xy),
        "double_click": ("Double click", xy),
        "right_click": ("Right click", xy),
        "move": ("Move the pointer", xy),
        "drag": (
            "Drag from start to end",
            {k: integer for k in ("start_x", "start_y", "end_x", "end_y")},
        ),
        "scroll": (
            "Scroll in pixels, positive down or right",
            {**xy, "scroll_x": integer, "scroll_y": integer},
        ),
        "type": ("Type text", {"text": {"type": "string"}}),
        "keypress": (
            "Press keys together",
            {"keys": {"type": "array", "items": {"type": "string"}}},
        ),
        "wait": ("Wait a second for the screen to change", {}),
    }
    return [
        {
            "type": "function",
            "name": name,
            "description": desc,
            "strict": True,
            "parameters": {
                "type": "object",
                "required": list(props),
                "properties": props,
                "additionalProperties": False,
            },
        }
        for name, (desc, props) in specs.items()
    ]


def action(raw: Body, size: tuple[int, int]) -> DesktopAction:
    name = raw["type"]
    if name in ("click", "double_click", "right_click", "move"):
        return DesktopAction(
            type=name, coordinate=point(raw["x"], raw["y"], size), button=raw.get("button")
        )
    if name == "drag":
        if "path" in raw:
            path = raw["path"]
            if not isinstance(path, list) or len(path) < 2:
                raise AgentError("computer-use requires both drag endpoints")
            start, end = path[0], path[-1]
            origin = point(start["x"], start["y"], size)
            target = point(end["x"], end["y"], size)
        else:
            origin = point(raw["start_x"], raw["start_y"], size)
            target = point(raw.get("end_x", raw.get("x")), raw.get("end_y", raw.get("y")), size)
        return DesktopAction(type="drag", coordinate=origin, to=target)
    if name == "type":
        return DesktopAction(type="type", text=raw["text"])
    if name == "keypress":
        return chord(raw["keys"])
    if name == "scroll":
        dx, dy = raw.get("scroll_x", 0), raw.get("scroll_y", 0)
        if not (dx or dy):
            raise AgentError("empty scroll")
        horizontal = abs(dx) > abs(dy)
        direction = ("right" if dx > 0 else "left") if horizontal else ("down" if dy > 0 else "up")
        return DesktopAction(
            type="scroll",
            coordinate=point(raw["x"], raw["y"], size),
            direction=direction,
            amount=min(50, max(1, round(max(abs(dx), abs(dy)) / PIXELS_PER_CLICK))),
        )
    if name == "wait":
        return wait(1)
    if name == "screenshot":
        return DesktopAction(type="screenshot")
    raise AgentError("unsupported computer-use action")


class Responses:
    path = "/v1/responses"
    automatic = True

    def __init__(self, model: str, max_tokens: int, *, native: bool):
        self.model = model
        self.max_tokens = max_tokens
        self.native = native
        self.history: list[Body] = []
        self.pending: str | None = None
        self.size: tuple[int, int] | None = None

    def request(self, observation: Observation) -> Body:
        png, self.size = frame(observation.screenshot_png)
        url = "data:image/png;base64," + png
        if self.pending and self.native:
            self.history.append(
                {
                    "type": "computer_call_output",
                    "call_id": self.pending,
                    "output": {"type": "computer_screenshot", "image_url": url},
                }
            )
        else:
            if self.pending:
                self.history.append(
                    {
                        "type": "function_call_output",
                        "call_id": self.pending,
                        "output": "See the new screenshot.",
                    }
                )
            width, height = self.size
            prompt = (observation.instruction or "") + (
                f"\nScreenshot {width}x{height}. Use absolute pixel coordinates. "
                "Make one tool call at a time. Reply in text when finished."
            )
            self.history.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": prompt},
                        {"type": "input_image", "image_url": url},
                    ],
                }
            )
        return {
            "model": self.model,
            "store": False,
            "input": self.history,
            "tools": [{"type": "computer"}] if self.native else functions(),
            "parallel_tool_calls": False,
            "max_output_tokens": self.max_tokens,
        }

    def parse(self, reply: Body) -> Decision:
        if reply.get("status", "completed") != "completed":
            raise AgentError("incomplete Responses turn")
        output = reply["output"]
        text = "".join(
            b["text"]
            for item in output
            if item["type"] == "message"
            for b in item["content"]
            if b["type"] == "output_text"
        )
        calls = [item for item in output if item["type"] not in ("message", "reasoning")]
        rid = reply.get("id")
        if not calls:
            return Decision([], text, rid)
        expected = "computer_call" if self.native else "function_call"
        if len(calls) != 1 or calls[0]["type"] != expected:
            raise AgentError(f"expected one {expected}")
        call = calls[0]
        if call.get("pending_safety_checks"):
            raise AgentError("computer-use requires human confirmation")
        self.pending = call["call_id"]
        if not isinstance(self.pending, str) or not self.pending:
            raise AgentError("missing Responses call ID")
        if self.native:
            batch = call["actions"] if "actions" in call else [call["action"]]
        else:
            if call["name"] not in {tool["name"] for tool in functions()}:
                raise AgentError("unknown desktop function")
            args = json.loads(call["arguments"])
            schema = next(
                tool["parameters"] for tool in functions() if tool["name"] == call["name"]
            )
            if not isinstance(args, dict) or set(args) != set(schema["properties"]):
                raise AgentError("invalid desktop function arguments")
            batch = [dict(args, type=call["name"])]
        if not isinstance(batch, list) or not batch or self.size is None:
            raise AgentError("empty computer action batch")
        self.history.extend(
            item for item in output if item["type"] != "reasoning" or item.get("encrypted_content")
        )
        return Decision([action(raw, self.size) for raw in batch], text, rid)
