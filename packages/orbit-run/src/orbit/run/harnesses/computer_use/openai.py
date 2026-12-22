"""Responses desktop protocol and pixel actions adapted from CUA-Lite's GPT family."""

from __future__ import annotations

import json

from orbit.core.env import Observation
from orbit.core.errors import AgentError
from orbit.core.trace import DesktopAction

from .common import (
    PIXELS_PER_CLICK,
    Body,
    Call,
    Conversation,
    Decision,
    chord,
    frame,
    point,
    wait,
)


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
        "wait": ("Wait for a given number of seconds", {"seconds": {"type": "number"}}),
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


def action(raw: Body, size: tuple[int, int] | None) -> DesktopAction:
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
        return wait(raw.get("seconds", 1))
    if name == "screenshot":
        return DesktopAction(type="screenshot")
    raise AgentError("unsupported computer-use action")


def function_action(name: str, arguments: str, size: tuple[int, int] | None) -> DesktopAction:
    args = json.loads(arguments)
    schema = next((t["parameters"] for t in functions() if t["name"] == name), None)
    if schema is None or not isinstance(args, dict) or set(args) != set(schema["properties"]):
        raise AgentError("invalid desktop function arguments")
    return action(dict(args, type=name), size)


class Responses(Conversation):
    path = "/v1/responses"

    def __init__(self, model: str, max_tokens: int, *, native: bool):
        super().__init__(model, max_tokens)
        self.native = native
        self.history: list[Body] = []

    def request(self, observation: Observation) -> Body:
        data, self.size = frame(observation.screenshot_png, self.mime)
        url = f"data:{self.mime};base64," + data
        image = {"type": "input_image", "image_url": url}
        parts: list[Body] = []
        if self.pending:
            errors = []
            for result in self.results(observation):
                if result.call.name == "computer":
                    self.history.append(
                        {
                            "type": "computer_call_output",
                            "call_id": result.call.id,
                            "output": {"type": "computer_screenshot", "image_url": url},
                        }
                    )
                    if not result.ok:
                        errors.append(result.text)
                else:
                    parts = [{"type": "input_text", "text": result.text}]
                    self.history.append(
                        {"type": "function_call_output", "call_id": result.call.id, "output": parts}
                    )
            if errors:
                self.history.append(
                    {"role": "user", "content": "Action failure: " + " ".join(errors)}
                )
            if not any(c.name == "computer" for c in self.pending):
                parts.append(image)
        else:
            width, height = self.size
            prompt = (observation.instruction or "") + (
                f"\nScreenshot {width}x{height}. Use absolute pixel coordinates. "
                "Calls run in order. One screenshot follows a batch. Finish in text."
            )
            parts = [{"type": "input_text", "text": prompt}, image]
            self.history.append({"role": "user", "content": parts})
        self.remember(observation.step, lambda: parts.remove(image))
        tools = [{"type": "computer"}] if self.native else functions()
        for spec in self.extras.values():
            tools.append({"type": "function", "strict": True, **spec})
        return {
            "model": self.model,
            "store": False,
            "input": self.history,
            "tools": tools,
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
        calls = []
        for item in output:
            kind = item["type"]
            if kind == "compaction":
                self.history.clear()
                self.frames.clear()
            if kind != "reasoning" or item.get("encrypted_content"):
                self.history.append(item)
            if kind in ("message", "reasoning", "compaction", "configuration_update"):
                continue
            if item.get("pending_safety_checks"):
                raise AgentError("computer-use requires human confirmation")
            if self.size is None:
                raise AgentError("missing screenshot")
            if kind == "computer_call" and self.native:
                if any(c.name == "computer" for c in calls):
                    raise AgentError(
                        "multiple native computer outputs require separate screenshots"
                    )
                batch = item["actions"] if "actions" in item else [item["action"]]
                if not isinstance(batch, list) or not batch:
                    raise AgentError("empty computer action batch")
                calls.append(
                    Call("computer", item["call_id"], [action(raw, self.size) for raw in batch])
                )
            elif kind == "function_call":
                name = item["name"]
                if name in self.extras or self.native:
                    operation = self.extra(name, json.loads(item["arguments"]))
                else:
                    operation = function_action(name, item["arguments"], self.size)
                calls.append(Call(name, item["call_id"], [operation]))
            else:
                raise AgentError("unexpected Responses output")
        return self.decide(calls, text, reply.get("id"))
