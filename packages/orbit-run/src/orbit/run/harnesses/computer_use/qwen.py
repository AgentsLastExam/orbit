"""Qwen3-VL desktop tool messages adapted from CUA-Lite."""

import json

from orbit.core.errors import AgentError
from orbit.core.trace import DesktopAction

from .common import PIXELS_PER_CLICK, Decision, chord, grid, wait

PROMPT = """Use one desktop action per response, enclosed in <tool_call>...</tool_call>.
Example: <tool_call>{"name":"computer_use",
"arguments":{"action":"left_click","coordinate":[500,500]}}</tool_call>
The screen uses a normalized 0-1000 grid. Use coordinate [x,y] for left_click,
right_click, middle_click, double_click, triple_click, mouse_move and left_click_drag
(from the current pointer). Use keys (an array) for key, text for type, duration
in seconds for wait, and pixels for scroll or hscroll (positive up or right).
When done, use answer with text, or terminate with status success or failure."""


def parse(text: str, response_id: str | None) -> Decision:
    if text.count("<tool_call>") != 1 or text.count("</tool_call>") != 1:
        raise AgentError("expected one Qwen desktop call")
    content, _, tail = text.partition("<tool_call>")[2].partition("</tool_call>")
    call = json.loads(content)
    if tail.strip() or call["name"] != "computer_use":
        raise AgentError("invalid Qwen desktop call")
    args = call["arguments"]
    name = args["action"]
    if name == "answer":
        return Decision([], args["text"], response_id)
    if name == "terminate" and args.get("status") in ("success", "failure"):
        return Decision([], args["status"], response_id)
    if name == "key":
        action = chord(args["keys"])
    elif name == "type":
        action = DesktopAction(type="type", text=args["text"])
    elif name == "wait":
        action = wait(args.get("duration", 3))
    elif name in ("scroll", "hscroll"):
        pixels = float(args["pixels"])
        if not pixels:
            raise AgentError("empty scroll")
        positive, negative = ("up", "down") if name == "scroll" else ("right", "left")
        action = DesktopAction(
            type="scroll",
            coordinate=grid(args["coordinate"]) if "coordinate" in args else None,
            direction=positive if pixels > 0 else negative,
            amount=min(50, max(1, round(abs(pixels) / PIXELS_PER_CLICK))),
        )
    elif name == "left_click_drag":
        action = DesktopAction(type="drag", to=grid(args["coordinate"]))
    elif name == "mouse_move":
        action = DesktopAction(type="move", coordinate=grid(args["coordinate"]))
    elif name in ("left_click", "right_click", "middle_click", "double_click", "triple_click"):
        action = DesktopAction(
            type="click",
            button={"right_click": "right", "middle_click": "middle"}.get(name, "left"),
            clicks={"double_click": 2, "triple_click": 3}.get(name, 1),
            coordinate=grid(args["coordinate"]),
        )
    else:
        raise AgentError("unsupported Qwen desktop action")
    return Decision([action], "", response_id)
