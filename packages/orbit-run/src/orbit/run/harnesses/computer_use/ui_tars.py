"""UI-TARS desktop actions and UI-TARS 1.5 v1 image geometry from CUA-Lite."""

import ast
import math
import re

from orbit.core.errors import AgentError
from orbit.core.trace import DesktopAction

from .common import Decision, chord, grid, point, wait

PROMPT = r"""You are a GUI agent. Perform the next action to complete the task.
Return exactly one Action: line using one of these calls.
click(start_box='<|box_start|>(x,y)<|box_end|>')
left_double(start_box='(x,y)')
right_single(start_box='(x,y)')
drag(start_box='(x,y)', end_box='(x,y)')
hotkey(key='ctrl s')
type(content='text')  # Use a trailing \n to submit.
scroll(start_box='(x,y)', direction='down')  # up, down, left or right
wait()
finished(content='your final answer')
"""


def resized(width: int, height: int) -> tuple[int, int]:
    """Match the 28-pixel patches of the 1.5 v1 vision processor."""
    if min(width, height) < 2 or max(width, height) > 200 * min(width, height):
        raise AgentError("invalid UI-TARS image dimensions")
    if max(width, height) > 8192:
        ratio = max(width, height) / 8192
        width, height = int(width / ratio), int(height / ratio)
    w, h = round(width / 28), round(height / 28)
    if w * h > 16384:
        scale = math.sqrt(16384 / (width * height))
        w, h = math.floor(width * scale), math.floor(height * scale)
    elif w * h < 4:
        scale = math.sqrt(4 / (width * height))
        w, h = math.ceil(width * scale), math.ceil(height * scale)
    return w * 28, h * 28


def box(value: str, size: tuple[int, int] | None) -> tuple[float, float]:
    value = value.removeprefix("<|box_start|>").removesuffix("<|box_end|>")
    match = re.fullmatch(r"\(\s*(\d+)\s*,\s*(\d+)\s*\)", value)
    if not match:
        raise AgentError("invalid UI-TARS point")
    x, y = map(int, match.groups())
    return point(x, y, size) if size else grid([x, y])


def parse(text: str, response_id: str | None, size: tuple[int, int] | None) -> Decision:
    # Read the function name and string literals only. Model output is never executed.
    if text.count("Action:") != 1:
        raise AgentError("expected one UI-TARS action")
    expression = text.partition("Action:")[2].strip()
    try:
        node = ast.parse(expression, mode="eval").body
    except SyntaxError as exc:
        raise AgentError("invalid UI-TARS action") from exc
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name) or node.args:
        raise AgentError("expected a UI-TARS call with named arguments")
    args: dict[str, str] = {}
    for item in node.keywords:
        if (
            not item.arg
            or item.arg in args
            or not isinstance(item.value, ast.Constant)
            or not isinstance(item.value.value, str)
        ):
            raise AgentError("expected literal UI-TARS arguments")
        args[item.arg] = item.value.value
    name = node.func.id
    if name == "finished" and args.keys() <= {"content"}:
        return Decision([], args.get("content") or "finished", response_id)
    if name == "type" and args.keys() == {"content"}:
        content = args["content"]
        actions = [DesktopAction(type="type", text=content.removesuffix("\n"))]
        if content.endswith("\n"):
            actions.append(chord(["Return"]))
    elif name == "hotkey" and args.keys() == {"key"}:
        actions = [chord(args["key"].replace("+", " ").split())]
    elif name == "wait" and not args:
        actions = [wait(5)]
    elif name == "scroll" and args.keys() == {"start_box", "direction"}:
        actions = [
            DesktopAction(
                type="scroll",
                coordinate=box(args["start_box"], size),
                direction=args["direction"],
                amount=3,
            )
        ]
    elif name == "drag" and args.keys() == {"start_box", "end_box"}:
        actions = [
            DesktopAction(
                type="drag", coordinate=box(args["start_box"], size), to=box(args["end_box"], size)
            )
        ]
    elif name in ("click", "left_double", "right_single") and args.keys() == {"start_box"}:
        actions = [
            DesktopAction(
                type="click",
                coordinate=box(args["start_box"], size),
                clicks=2 if name == "left_double" else 1,
                button="right" if name == "right_single" else "left",
            )
        ]
    else:
        raise AgentError("unsupported UI-TARS action or arguments")
    return Decision(actions, "", response_id)
