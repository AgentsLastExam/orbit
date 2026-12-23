"""Guest-only input worker for holds that span Cua Driver tool calls.

One pipe belongs to one desktop client. Closing the pipe releases its remaining
buttons and keys, including when the client dies. No engine or third-party imports.
"""

from __future__ import annotations

import ctypes as c
import json
import sys
import time
from typing import Any

_ALIASES = {
    "control": "ctrl",
    "control_l": "ctrl",
    "shift_l": "shift",
    "alt_l": "alt",
    "option": "alt",
    "win": "cmd",
    "super": "cmd",
    "meta": "cmd",
    "command": "cmd",
    "return": "enter",
    "escape": "esc",
    "pageup": "page_up",
    "pagedown": "page_down",
    "capslock": "caps_lock",
    " ": "space",
}
_BUTTONS = ("left", "middle", "right", "back", "forward")
# Logical names in X11, Windows virtual keys and macOS ANSI key codes.
_SPECIAL = {
    "ctrl": ("Control_L", 0xA2, 59),
    "alt": ("Alt_L", 0xA4, 58),
    "shift": ("Shift_L", 0xA0, 56),
    "cmd": ("Super_L", 0x5B, 55),
    "backspace": ("BackSpace", 8, 51),
    "tab": ("Tab", 9, 48),
    "enter": ("Return", 13, 36),
    "caps_lock": ("Caps_Lock", 20, 57),
    "esc": ("Escape", 27, 53),
    "space": ("space", 32, 49),
    "page_up": ("Page_Up", 33, 116),
    "page_down": ("Page_Down", 34, 121),
    "end": ("End", 35, 119),
    "home": ("Home", 36, 115),
    "left": ("Left", 37, 123),
    "up": ("Up", 38, 126),
    "right": ("Right", 39, 124),
    "down": ("Down", 40, 125),
    "delete": ("Delete", 46, 117),
    **{
        f"f{i}": (f"F{i}", 111 + i, code)
        for i, code in enumerate((122, 120, 99, 118, 96, 97, 98, 100, 101, 109, 103, 111), 1)
    },
}
_ANSI = "asdfhgzxcv\0bqwerty123465=97-80]ou[ip\0lj'k;\\,/nm.\0\0`"
_OEM = dict(
    zip(";-=/`[\\]',.", (186, 189, 187, 191, 192, 219, 220, 221, 222, 188, 190), strict=True)
)


class X11:
    def __init__(self) -> None:
        self.x = c.CDLL("libX11.so.6")
        self.test = c.CDLL("libXtst.so.6")
        self.x.XOpenDisplay.restype = c.c_void_p
        self.display = c.c_void_p(self.x.XOpenDisplay(None))
        if not self.display:
            raise RuntimeError("held input requires the task account's X11 display")
        self.x.XStringToKeysym.restype = c.c_ulong

    def keycode(self, key: str) -> int:
        sym = self.x.XStringToKeysym(_SPECIAL[key][0].encode()) if key in _SPECIAL else ord(key)
        return int(self.x.XKeysymToKeycode(self.display, c.c_ulong(sym)))

    def send(self, kind: str, code: int, down: bool) -> None:
        emit = self.test.XTestFakeKeyEvent if kind == "key" else self.test.XTestFakeButtonEvent
        if kind == "mouse" and code in (4, 5):
            code += 4  # X11 buttons 4-7 are reserved for wheel events.
        if not emit(self.display, code, int(down), c.c_ulong(0)):
            raise RuntimeError("XTest rejected input")
        self.x.XSync(self.display, False)

    def move(self, x: int, y: int, button: int) -> None:
        if not self.test.XTestFakeMotionEvent(self.display, -1, x, y, c.c_ulong(0)):
            raise RuntimeError("XTest rejected pointer motion")
        self.x.XSync(self.display, False)


class Windows:
    def __init__(self) -> None:
        self.user = c.WinDLL("user32", use_last_error=True)
        self.user.SetProcessDPIAware()

    def keycode(self, key: str) -> int:
        if key in _SPECIAL:
            return _SPECIAL[key][1]
        return _OEM[key] if key in _OEM else ord(key.upper())

    def send(self, kind: str, code: int, down: bool) -> None:
        # INPUT's union is the size of MOUSEINPUT, aligned to ULONG_PTR.
        class Mouse(c.Structure):
            _fields_ = [
                ("x", c.c_long),
                ("y", c.c_long),
                ("data", c.c_ulong),
                ("flags", c.c_ulong),
                ("time", c.c_ulong),
                ("extra", c.c_size_t),
            ]

        class Key(c.Structure):
            _fields_ = [
                ("vk", c.c_ushort),
                ("scan", c.c_ushort),
                ("flags", c.c_ulong),
                ("time", c.c_ulong),
                ("extra", c.c_size_t),
            ]

        class Payload(c.Union):
            _fields_ = (("mouse", Mouse), ("key", Key))

        class Input(c.Structure):
            _fields_ = [("kind", c.c_ulong), ("data", Payload)]

        if kind == "key":
            extended = code in {33, 34, 35, 36, 37, 38, 39, 40, 46, 91}
            flags = int(extended) | (0 if down else 2)
            event = Input(1, Payload(key=Key(vk=code, flags=flags)))
        else:
            flag = {1: 2, 2: 32, 3: 8, 4: 128, 5: 128}[code]
            mouse = Mouse(data=max(0, code - 3), flags=flag if down else flag * 2)
            event = Input(0, Payload(mouse=mouse))
        if self.user.SendInput(1, c.byref(event), c.sizeof(event)) != 1:
            raise RuntimeError("Windows rejected SendInput")

    def move(self, x: int, y: int, button: int) -> None:
        if not self.user.SetCursorPos(x, y):
            raise RuntimeError("Windows rejected pointer motion")


class Point(c.Structure):
    _fields_ = [("x", c.c_double), ("y", c.c_double)]


class Mac:
    def __init__(self) -> None:
        self.cg = c.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        if not self.cg.CGPreflightPostEventAccess():
            raise RuntimeError("macOS does not permit this desktop session to post held input")
        for name in ("CGEventCreate", "CGEventCreateMouseEvent", "CGEventCreateKeyboardEvent"):
            getattr(self.cg, name).restype = c.c_void_p
        self.cg.CGEventGetLocation.restype = Point
        self.flags = 0

    def keycode(self, key: str) -> int:
        return _SPECIAL[key][2] if key in _SPECIAL else _ANSI.index(key)

    def post(self, event: int) -> None:
        if not event:
            raise RuntimeError("CoreGraphics could not create input event")
        ptr = c.c_void_p(event)
        self.cg.CGEventSetFlags(ptr, c.c_uint64(self.flags))
        self.cg.CGEventPost(0, ptr)
        self.cg.CFRelease(ptr)

    def send(self, kind: str, code: int, down: bool) -> None:
        if kind == "key":
            mask = {56: 1 << 17, 59: 1 << 18, 58: 1 << 19, 55: 1 << 20}.get(code, 0)
            self.flags = self.flags | mask if down else self.flags & ~mask
            self.post(self.cg.CGEventCreateKeyboardEvent(None, code, down))
        else:
            current = c.c_void_p(self.cg.CGEventCreate(None))
            if not current:
                raise RuntimeError("CoreGraphics could not query the pointer")
            pos = self.cg.CGEventGetLocation(current)
            self.cg.CFRelease(current)
            event, button = {1: (1, 0), 2: (25, 2), 3: (3, 1), 4: (25, 3), 5: (25, 4)}[code]
            self.post(self.cg.CGEventCreateMouseEvent(None, event + int(not down), pos, button))

    def move(self, x: int, y: int, button: int) -> None:
        event, index = {1: (6, 0), 2: (27, 2), 3: (7, 1)}[button]
        self.post(self.cg.CGEventCreateMouseEvent(None, event, Point(x, y), index))


class HeldInput:
    def __init__(self, device: Any) -> None:
        self.device = device
        self.held: list[tuple[str, int]] = []
        self.temporary: list[tuple[str, int]] = []

    def key(self, name: str) -> tuple[str, int]:
        key = _ALIASES.get(name.lower(), name.lower())
        if key not in _SPECIAL and not (
            len(key) == 1 and (key in _OEM or (key.isascii() and key.isalnum()))
        ):
            raise ValueError(f"unsupported physical key {name!r}")
        code = self.device.keycode(key)
        if not code and sys.platform.startswith("linux"):
            raise ValueError(f"unmapped key {name!r}")
        return "key", code

    def release(self, items: list[tuple[str, int]]) -> None:
        errors = []
        for item in reversed(items):
            if item in self.held:
                try:
                    self.device.send(*item, False)
                    self.held.remove(item)
                except Exception as exc:
                    errors.append(str(exc))
        if errors:
            raise RuntimeError(", ".join(errors))

    def apply(self, action: dict[str, Any]) -> None:
        kind = action["type"]
        if kind == "release_modifiers":
            self.release(self.temporary)
            self.temporary = []
            return
        if kind == "move":
            button = next(code for t, code in reversed(self.held) if t == "mouse")
            self.device.move(*action["point"], button)
            return
        if kind in ("mouse_down", "mouse_up"):
            items = [("mouse", _BUTTONS.index(action.get("button") or "left") + 1)]
        elif kind in ("key_down", "key_up", "hold_key", "key", "modifiers"):
            keys = action.get("keys")
            if not isinstance(keys, list) or not keys:
                raise ValueError("expected a non-empty list of keys")
            items = [self.key(name) for name in keys]
        else:
            raise ValueError("unsupported held input")
        if kind.endswith("_up"):
            self.release(items)
            return
        duration = action.get("duration_ms") if kind == "hold_key" else 0
        if type(duration) is not int or not 0 <= duration <= 300000:
            raise ValueError("hold duration must be between 0 and 300000 ms")
        start = len(self.held)
        for item in items:
            if item not in self.held:
                self.device.send(*item, True)
                self.held.append(item)
        if kind == "modifiers":
            self.temporary = self.held[start:]
        if kind in ("hold_key", "key"):
            try:
                if duration:
                    time.sleep(duration / 1000)
            finally:
                self.release(self.held[start:])


def main() -> None:
    try:
        device = (
            Windows() if sys.platform == "win32" else Mac() if sys.platform == "darwin" else X11()
        )
    except Exception as exc:
        print(json.dumps({"error": str(exc)}), flush=True)
        return
    state = HeldInput(device)
    try:
        for line in sys.stdin:
            try:
                state.apply(json.loads(line))
                print(json.dumps({"held": state.held}), flush=True)
            except Exception as exc:
                print(json.dumps({"error": str(exc)}), flush=True)
                return
    finally:
        state.release(state.held[:])


if __name__ == "__main__":
    main()
