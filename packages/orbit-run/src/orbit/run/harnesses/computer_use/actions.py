"""Orbit CUA Functions and the shared subset of Responses actions."""

from orbit.core.errors import AgentError
from orbit.core.trace import DesktopAction

from .common import GRID, PIXELS_PER_CLICK, Body, chord, point, wait


def functions() -> list[Body]:
    integer = {"type": "integer"}
    xy = {"x": integer, "y": integer}
    keys = {"keys": {"type": "array", "items": {"type": "string"}}}
    button = {"button": {"type": "string", "enum": ["left", "middle", "right"]}}
    seconds = {"seconds": {"type": "number"}}
    specs = {
        "click": ("Left click", xy),
        "double_click": ("Double click", xy),
        "right_click": ("Right click", xy),
        "middle_click": ("Middle click", xy),
        "triple_click": ("Triple left click", xy),
        "back_click": ("Click the back mouse button", xy),
        "forward_click": ("Click the forward mouse button", xy),
        "zoom": (
            "Inspect [left, top, right, bottom] as the last call. Coordinates always refer "
            "to the full screen. The right and bottom edges are exclusive.",
            {"region": {"type": "array", "items": integer, "minItems": 4, "maxItems": 4}},
        ),
        "screenshot": ("Observe the screen again. Must be last in the batch.", {}),
        "move": ("Move the pointer", xy),
        "drag": (
            "Drag from start to end",
            {
                **{k: integer for k in ("start_x", "start_y", "end_x", "end_y")},
                **button,
            },
        ),
        "scroll": (
            "Scroll in pixels, positive down or right",
            {**xy, "scroll_x": integer, "scroll_y": integer},
        ),
        "type": ("Type text", {"text": {"type": "string"}}),
        "keypress": ("Press keys together", keys),
        "key_down": ("Keep keys pressed until key_up, including across turns", keys),
        "key_up": ("Release previously held keys", keys),
        "hold_key": ("Hold keys for up to 300 seconds, then release", {**keys, **seconds}),
        "mouse_down": ("Press a button at the cursor until mouse_up. Use move to drag.", button),
        "mouse_up": ("Release a held button at the cursor", button),
        "cursor_position": ("Read the current pointer coordinates", {}),
        "wait": ("Wait for a given number of seconds", seconds),
        "terminate": (
            "End the task without a text answer. Call alone. The verifier determines the score.",
            {"status": {"type": "string", "enum": ["success", "failure"]}},
        ),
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


def zoom(region: object, size: tuple[int, int] | None) -> DesktopAction:
    width, height = size or (GRID, GRID)
    if not isinstance(region, list) or len(region) != 4 or any(type(v) is not int for v in region):
        raise AgentError("expected four integer zoom edges")
    x, y, right, bottom = region
    if not (0 <= x < right <= width and 0 <= y < bottom <= height):
        raise AgentError("zoom requires a nonempty rectangle inside the desktop")
    return DesktopAction(
        type="zoom",
        coordinate=(x * GRID / width, y * GRID / height),
        to=(right * GRID / width, bottom * GRID / height),
    )


def actions(raw: Body, size: tuple[int, int] | None) -> list[DesktopAction]:
    name = raw["type"]
    if name == "scroll":
        dx, dy = raw.get("scroll_x", 0), raw.get("scroll_y", 0)
        if type(dx) is not int or type(dy) is not int or not (dx or dy):
            raise AgentError("expected a nonempty scroll in integer pixels")
        return [
            DesktopAction(
                type="scroll",
                coordinate=point(raw["x"], raw["y"], size),
                direction=direction,
                amount=min(50, max(1, round(abs(distance) / PIXELS_PER_CLICK))),
            )
            for distance, direction in (
                (dx, "right" if dx > 0 else "left"),
                (dy, "down" if dy > 0 else "up"),
            )
            if distance
        ]
    return [_single(raw, size)]


def _single(raw: Body, size: tuple[int, int] | None) -> DesktopAction:
    name = raw["type"]
    if name == "zoom":
        return zoom(raw["region"], size)
    if name in ("back_click", "forward_click"):
        return DesktopAction(
            type="click", coordinate=point(raw["x"], raw["y"], size), button=name.split("_")[0]
        )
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
            points = [point(p["x"], p["y"], size) for p in path]
            return DesktopAction(
                type="drag",
                coordinate=points[0],
                to=points[-1],
                via=tuple(points[1:-1]) or None,
                button=raw.get("button"),
            )
        else:
            origin = point(raw["start_x"], raw["start_y"], size)
            target = point(raw.get("end_x", raw.get("x")), raw.get("end_y", raw.get("y")), size)
        return DesktopAction(type="drag", coordinate=origin, to=target, button=raw.get("button"))
    if name == "type":
        return DesktopAction(type="type", text=raw["text"])
    if name == "keypress":
        return chord(raw["keys"])
    if name in ("key_down", "key_up", "hold_key"):
        return DesktopAction(
            type=name,
            keys=chord(raw["keys"]).keys,
            duration_ms=wait(raw["seconds"]).duration_ms if name == "hold_key" else None,
        )
    if name in ("mouse_down", "mouse_up"):
        return DesktopAction(type=name, button=raw["button"])
    if name == "cursor_position":
        return DesktopAction(type="cursor_position", cursor_size=size)
    if name == "wait":
        return wait(raw.get("seconds", 1))
    if name == "screenshot":
        return DesktopAction(type="screenshot")
    raise AgentError("unsupported computer-use action")


def function_actions(name: str, args: Body, size: tuple[int, int] | None) -> list[DesktopAction]:
    schema = next((t["parameters"] for t in functions() if t["name"] == name), None)
    if schema is None or not isinstance(args, dict) or set(args) != set(schema["properties"]):
        raise AgentError("invalid desktop function arguments")
    if any(
        spec["type"] == "integer" and type(args[key]) is not int
        for key, spec in schema["properties"].items()
    ):
        raise AgentError("expected integer desktop function arguments")
    if name in ("drag", "mouse_down", "mouse_up") and args["button"] not in (
        "left",
        "middle",
        "right",
    ):
        raise AgentError(f"invalid {name} button")
    if name == "type" and not isinstance(args["text"], str):
        raise AgentError("invalid text")
    return actions(dict(args, type=name), size)
