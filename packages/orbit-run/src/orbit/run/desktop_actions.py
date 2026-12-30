"""ATIF semantics shared by desktop policies and the built-in desktop MCP server."""

from collections.abc import Sequence
from typing import Any

import atif
from atif.v2 import Action, CanonicalAction, CanonicalExtension, CanonicalMultiAction

from orbit.core.env import PolicyAction
from orbit.core.trace import DesktopAction
from orbit.run.tools.cua_desktop_mcp import normalize_key, validate_arguments

DESKTOP = "orbit:desktop"
_BUILTIN = atif.BuiltinActionNormalizer()


def _desktop(data: dict[str, Any]) -> CanonicalAction:
    if data["type"] == "right_click":
        data.update(type="click", button="right")
    elif data["type"] == "double_click":
        data.update(type="click", clicks=2)
    return CanonicalAction(
        type="extension", extension=CanonicalExtension(namespace=DESKTOP, data=data)
    )


def _canonical(action: PolicyAction) -> CanonicalAction | None:
    if isinstance(action, DesktopAction):
        return _desktop(action.model_dump(mode="json", exclude_none=True))
    # Only the built-ins have known semantics. A configured guest command may do anything.
    if action.name not in {"shell", "read_file", "write_file", "edit_file", "glob", "grep"}:
        return None
    args = dict(action.arguments)
    if action.name == "edit_file":
        args.update(old_string=args.pop("old", None), new_string=args.pop("new", None))
    return _BUILTIN.normalize(Action(action_id="command", name=action.name, arguments=args))


def policy_action(
    actions: Sequence[PolicyAction], terminal: str | None = None
) -> CanonicalAction | None:
    """Describe a single model call, keeping any expansion ordered and atomic."""
    if terminal:
        return _desktop({"type": "terminate", "status": terminal})
    parts = []
    for action in actions:
        canonical = _canonical(action)
        if canonical is None:
            return None
        parts.append(canonical)
    if len(parts) > 1:
        return CanonicalAction(type="multi", multi=CanonicalMultiAction(actions=parts))
    return parts[0] if parts else None


def desktop_mcp(tool: str, arguments: dict[str, Any]) -> CanonicalAction | None:
    """Use the server's schema and key names. Unknown calls retain only MCP provenance."""
    try:
        args = dict(validate_arguments(tool, arguments))
        if tool == "get_screen_size":
            return _desktop({"type": tool})
        if tool == "screenshot":
            args.pop("save_path", None)
        if tool == "drag":
            args["to"] = args.pop("coordinate")
            args["coordinate"] = args.pop("start_coordinate", None)
        if "keys" in args:
            args["keys"] = [normalize_key(key) for key in args["keys"]]
        if "duration" in args:
            args["duration_ms"] = round(args.pop("duration") * 1000)
        name = "move" if tool == "mouse_move" else tool
        action = DesktopAction.model_validate({"type": name, **args})
        return _canonical(action)
    except (ValueError, OverflowError):
        return None
