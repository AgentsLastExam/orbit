"""Orbit CUA Functions and the shared subset of Responses actions."""

from orbit.core.errors import AgentError
from orbit.core.trace import DesktopAction

from .common import PIXELS_PER_CLICK, Body, chord, point, wait


def functions() -> list[Body]:
    integer = {"type": "integer"}
    xy = {"x": integer, "y": integer}
    specs = {
        "click": ("Left click", xy),
        "double_click": ("Double click", xy),
        "right_click": ("Right click", xy),
        "middle_click": ("Middle click", xy),
        "triple_click": ("Triple left click", xy),
        "screenshot": ("Observe the screen again. Must be last in the batch.", {}),
        "move": ("Move the pointer", xy),
        "drag": (
            "Drag from start to end",
            {
                **{k: integer for k in ("start_x", "start_y", "end_x", "end_y")},
                "button": {"type": "string", "enum": ["left", "middle", "right"]},
            },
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
            "name": name,
            "description": desc,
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
    if name in ("middle_click", "triple_click"):
        return DesktopAction(
            type="click",
            coordinate=point(raw["x"], raw["y"], size),
            button="middle" if name == "middle_click" else "left",
            clicks=3 if name == "triple_click" else 1,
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
        return DesktopAction(type="drag", coordinate=origin, to=target, button=raw.get("button"))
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


def function_action(name: str, args: Body, size: tuple[int, int] | None) -> DesktopAction:
    schema = next((t["parameters"] for t in functions() if t["name"] == name), None)
    if schema is None or not isinstance(args, dict) or set(args) != set(schema["properties"]):
        raise AgentError("invalid desktop function arguments")
    if any(
        spec["type"] == "integer" and type(args[key]) is not int
        for key, spec in schema["properties"].items()
    ):
        raise AgentError("expected integer desktop function arguments")
    if name == "drag" and args["button"] not in ("left", "middle", "right"):
        raise AgentError("invalid drag button")
    if name == "type" and not isinstance(args["text"], str):
        raise AgentError("invalid text")
    return action(dict(args, type=name), size)
