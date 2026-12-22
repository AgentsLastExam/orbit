"""Representable subset of xlang-ai/Qwen-CUA's computer_use function.

Use the typed API envelope of the serving endpoint. It owns the chat template
and any XML decoding. Use the reference 0..999 grid and signed wheel pixels.
"""

from orbit.core.env import PolicyCall as Call
from orbit.core.errors import AgentError
from orbit.core.trace import DesktopAction

from .common import PIXELS_PER_CLICK, Body, chord, point, wait

_FIELDS = {
    "type": {"text"},
    "key": {"keys"},
    "left_click": {"coordinate"},
    "right_click": {"coordinate"},
    "double_click": {"coordinate"},
    "middle_click": {"coordinate"},
    "triple_click": {"coordinate"},
    "mouse_move": {"coordinate"},
    "left_click_drag": {"coordinate"},
    "scroll": {"pixels"},
    "hscroll": {"pixels"},
    "wait": {"time"},
    "screenshot": set(),
    "terminate": {"status"},
}

QWEN_TOOL = {
    "name": "computer_use",
    "description": (
        "Control the desktop. Use coordinate [x,y] in 0..999 for clicks, mouse_move and "
        "left_click_drag (from the current cursor). Use keys for a chord, text to type, "
        "time in seconds to wait. Signed pixels scroll up when positive, hscroll right "
        "when positive. One screen follows the batch. Use terminate alone with status "
        "success or failure, or reply in text to give the final answer."
    ),
    "parameters": {
        "type": "object",
        "required": ["action"],
        "additionalProperties": False,
        "properties": {
            "action": {"type": "string", "enum": list(_FIELDS)},
            "keys": {"type": "array", "minItems": 1, "maxItems": 8, "items": {"type": "string"}},
            "text": {"type": "string", "maxLength": 10000},
            "coordinate": {
                "type": "array",
                "items": {"type": "integer", "minimum": 0, "maximum": 999},
                "minItems": 2,
                "maxItems": 2,
            },
            "pixels": {"type": "integer", "minimum": -10000, "maximum": 10000},
            "time": {"type": "number", "minimum": 0, "maximum": 30},
            "status": {"type": "string", "enum": ["success", "failure"]},
        },
    },
}


def qwen_call(call_id: str | None, args: Body, size: tuple[int, int] | None) -> Call:
    name = args.get("action") if isinstance(args, dict) else None
    if not isinstance(name, str) or name not in _FIELDS or args.keys() - {"action"} - _FIELDS[name]:
        raise AgentError("unsupported Qwen-CUA action or field")
    if name == "terminate":
        status = args.get("status", "success")
        if status not in ("success", "failure"):
            raise AgentError("invalid termination status")
        return Call("computer_use", call_id, [], args, terminal=status)
    if name == "key":
        keys = args.get("keys")
        if not isinstance(keys, list) or len(keys) > 8:
            raise AgentError("expected up to eight Qwen-CUA keys")
        action = chord(keys)
    elif name == "type":
        text = args.get("text")
        if not isinstance(text, str) or len(text) > 10000:
            raise AgentError("invalid Qwen-CUA text")
        action = DesktopAction(type="type", text=text)
    elif name == "screenshot":
        action = DesktopAction(type="screenshot")
    elif name == "wait":
        seconds = args.get("time", 1)
        action = wait(seconds)
        if seconds > 30:
            raise AgentError("Qwen-CUA waits cannot exceed 30 seconds")
    elif name in {"scroll", "hscroll"}:
        pixels = args.get("pixels")
        if type(pixels) is not int or not 0 < abs(pixels) <= 10000:
            raise AgentError("invalid Qwen-CUA wheel distance")
        if name == "scroll":
            direction = "up" if pixels > 0 else "down"
        else:
            direction = "right" if pixels > 0 else "left"
        action = DesktopAction(
            type="scroll",
            direction=direction,
            amount=min(50, max(1, round(abs(pixels) / PIXELS_PER_CLICK))),
        )
    else:
        coord = args.get("coordinate")
        target = None
        if coord is not None:
            if (
                not size
                or not isinstance(coord, list)
                or len(coord) != 2
                or any(type(v) is not int or not 0 <= v <= 999 for v in coord)
            ):
                raise AgentError("expected a Qwen-CUA coordinate in 0..999")
            x, y = (round(v / 999 * (n - 1)) for v, n in zip(coord, size, strict=True))
            target = point(x, y, size)
        if name in ("mouse_move", "left_click_drag") and target is None:
            raise AgentError("missing Qwen-CUA coordinate")
        if name == "left_click_drag":
            action = DesktopAction(type="drag", to=target)
        elif name == "mouse_move":
            action = DesktopAction(type="move", coordinate=target)
        else:
            action = DesktopAction(
                type="click",
                coordinate=target,
                button={"right_click": "right", "middle_click": "middle"}.get(name, "left"),
                clicks={"double_click": 2, "triple_click": 3}.get(name, 1),
            )
    return Call("computer_use", call_id, [action], args)
