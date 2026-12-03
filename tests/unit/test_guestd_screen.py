"""guestd's way to a Mac account's own login session: the screen relay's RFB input and
captures (``screen.py``), and ``gui.py`` routing every desktop call to the relay of an
account that has one. Screen Sharing and CommonCrypto themselves are checked live by the
station conformance suite on a Mac."""

from __future__ import annotations

import struct
import sys
import zlib
from pathlib import Path
from typing import Any

import pytest

from orbit.run.guestd import gui, screen

pytestmark = pytest.mark.unit


class _Connection:
    """A stand-in for a Screen Sharing connection, recording what it sends."""

    def __init__(self) -> None:
        self.width, self.height = 1920, 1080
        self.buttons = 0
        self.position = (960, 540)
        self.events: list[tuple[str, int, int, int]] = []

    def pointer(self, x: float, y: float, buttons: int | None = None) -> None:
        if buttons is not None:
            self.buttons = buttons
        self.position = (int(x), int(y))
        self.events.append(("pointer", int(x), int(y), self.buttons))

    def key(self, keysym: int, down: bool) -> None:
        self.events.append(("key", keysym, int(down), 0))

    tap = screen.Connection.tap
    type = screen.Connection.type
    click = screen.Connection.click


def test_actions_become_the_rfb_events_a_keyboard_and_mouse_would_make(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(screen.time, "sleep", lambda _: None)
    connection = _Connection()
    screen._act(connection, {"type": "double_click", "x": 10, "y": 20})  # type: ignore[arg-type]
    downs = [event for event in connection.events if event[3] & 1]
    assert len(downs) == 2 and all(event[1:3] == (10, 20) for event in downs)
    connection.events.clear()
    screen._act(connection, {"type": "key", "keys": ["cmd", "s"]})  # type: ignore[arg-type]
    assert connection.events == [
        ("key", 0xFFEB, 1, 0),
        ("key", ord("s"), 1, 0),
        ("key", ord("s"), 0, 0),
        ("key", 0xFFEB, 0, 0),
    ]
    connection.events.clear()
    screen._act(connection, {"type": "type", "text": "Aé中\n"})  # type: ignore[arg-type]
    typed = [event[1] for event in connection.events if event[2] == 1]
    assert typed == [0xFFE1, ord("A"), 0xE9, 0x01004E2D, 0xFF0D]
    connection.events.clear()
    screen._act(connection, {"type": "scroll", "x": 5, "y": 6, "direction": "up", "amount": 2})  # type: ignore[arg-type]
    wheel = [event for event in connection.events if event[3] & 8]
    assert len(wheel) == 2
    connection.events.clear()
    screen._act(connection, {"type": "mouse_down", "button": "right"})  # type: ignore[arg-type]
    assert connection.buttons == 4
    screen._act(connection, {"type": "mouse_up", "button": "right"})  # type: ignore[arg-type]
    assert connection.buttons == 0
    screen._act(connection, {"type": "drag", "x": 0, "y": 0, "to_x": 100, "to_y": 50})  # type: ignore[arg-type]
    assert connection.events[-1] == ("pointer", 100, 50, 0)
    with pytest.raises(screen.ScreenError):
        screen._act(connection, {"type": "teleport"})  # type: ignore[arg-type]


def test_a_capture_is_a_png_of_the_screen_never_larger_than_asked() -> None:
    width, height = 40, 20
    pixels = bytearray()
    for y in range(height):
        for x in range(width):
            pixels += bytes((x, y, 200, 0))  # blue, green, red
    image = screen.png(pixels, width, height)
    assert image.startswith(b"\x89PNG\r\n\x1a\n")
    assert struct.unpack(">II", image[16:24]) == (40, 20)
    smaller = screen.png(pixels, width, height, 15)
    assert struct.unpack(">II", smaller[16:24]) == (14, 7)
    start = smaller.index(b"IDAT") + 4
    length = struct.unpack(">I", smaller[start - 8 : start - 4])[0]
    raw = zlib.decompress(smaller[start : start + length])
    assert raw[1:4] == bytes((200, 0, 0))  # red, green, blue of the first pixel


def test_a_screen_drawn_at_twice_its_size_is_served_at_the_size_asked_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As macOS 27.2 draws a session's 1920x1080 display at 3840x2160: captures keep every
    other pixel each way, points are twice as far from the corner, and no input goes before
    Screen Sharing takes it."""
    assert screen.scale_of((3840, 2160), (1920, 1080)) == 2
    assert screen.scale_of((1920, 1080), (1920, 1080)) == 1
    assert screen.scale_of((2560, 1440), (1920, 1080)) == 1
    assert screen.scale_of((3840, 1080), (1920, 1080)) == 1
    assert screen.scale_of((3840, 2160), None) == 1
    slept: list[float] = []
    monkeypatch.setattr(screen.time, "sleep", slept.append)
    connection = screen.Connection.__new__(screen.Connection)
    connection.size, connection.buttons = (4, 2), 0
    connection._framed(8, 4)
    connection.ready_at = screen.time.monotonic() + 60
    sent: list[bytes] = []
    connection.send = sent.append  # type: ignore[method-assign]
    assert (connection.width, connection.height, connection.scale) == (4, 2, 2)
    connection.pointer(3, 1, 1)
    assert struct.unpack(">BBHH", sent[0]) == (5, 1, 6, 2)
    assert connection.position == (3, 1)
    assert slept[0] > 50  # waited for Screen Sharing to take input
    connection.pointer(9, 9)
    assert struct.unpack(">BBHH", sent[1])[2:] == (6, 2)  # the served screen's last point
    pixels = bytearray()
    for y in range(4):
        for x in range(8):
            pixels += bytes((x, y, 200, 0))
    image = screen.png(pixels, 8, 4, scale=2)
    assert struct.unpack(">II", image[16:24]) == (4, 2)
    assert struct.unpack(">II", screen.png(pixels, 8, 4, 4, scale=2)[16:24]) == (4, 2)
    assert struct.unpack(">II", screen.png(pixels, 8, 4, 2, scale=2)[16:24]) == (2, 1)


def test_the_credentials_block_carries_the_name_and_password_alone() -> None:
    block = screen._credentials("orbit_0a1b2c3d", "secret")
    assert len(block) == 128
    assert block[:15] == b"orbit_0a1b2c3d\0"
    assert block[64:71] == b"secret\0"
    with pytest.raises(screen.ScreenError):
        screen._credentials("x" * 64, "secret")


def test_keys_are_named_or_typed_as_characters() -> None:
    assert screen.keysym("cmd") == screen.keysym("Command") == 0xFFEB
    assert screen.keysym("enter") == 0xFF0D
    assert screen.keysym("f5") == 0xFFC2
    assert screen.keysym("é") == 0xE9
    assert screen.keysym("中") == 0x01004E2D
    with pytest.raises(screen.ScreenError):
        screen.keysym("hyper")


def test_the_relay_answers_on_a_new_connection_to_the_same_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dropped connection is replaced by one to the same session, and the request done
    once again on it."""

    class Dropped(_Connection):
        def pointer(self, *_: Any, **__: Any) -> None:
            raise OSError("closed")

        def close(self) -> None:
            pass

    fresh = _Connection()
    made: list[tuple[str, str]] = []

    def connection(user: str, password: str, **_: Any) -> _Connection:
        made.append((user, password))
        return fresh

    monkeypatch.setattr(screen, "Connection", connection)
    monkeypatch.setattr(screen, "_visible", lambda c, *_: c)
    monkeypatch.setattr(screen.time, "sleep", lambda _: None)
    dropped = Dropped()
    dropped.size = None  # type: ignore[attr-defined]
    relay = screen.Relay("orbit_0a1b2c3d", 600, "pw", dropped)  # type: ignore[arg-type]
    reply = relay.handle({"op": "input", "actions": [{"type": "move", "x": 1, "y": 2}]})
    assert reply == {"applied": 1}
    assert made == [("orbit_0a1b2c3d", "pw")]
    assert fresh.position == (1, 2)
    assert relay.handle({"op": "size"}) == {"width": 1920, "height": 1080}


def test_a_server_that_never_greets_a_connection_is_left_for_a_new_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connection Screen Sharing accepts as it exits is never answered: another is made,
    which is."""
    import socket
    import threading

    listener = socket.create_server(("127.0.0.1", 0))
    accepted: list[socket.socket] = []

    def serve() -> None:
        silent, _ = listener.accept()  # never answered, as by a server that exits
        accepted.append(silent)
        answered, _ = listener.accept()
        accepted.append(answered)
        answered.sendall(b"RFB 003.889\n")

    threading.Thread(target=serve, daemon=True).start()
    monkeypatch.setattr(screen, "SERVER", listener.getsockname())
    monkeypatch.setattr(screen, "GREETING_SEC", 0.3)
    monkeypatch.setattr(screen.time, "sleep", lambda _: None)
    greetings: list[bytes] = []

    def handshake(connection: Any, greeting: bytes, user: str, password: str) -> Any:
        greetings.append(greeting)
        raise screen.ScreenError("stop here")

    monkeypatch.setattr(screen, "_handshake", handshake)
    with pytest.raises(screen.ScreenError, match="stop here"):
        screen.Connection("orbit_0a1b2c3d", "pw")
    assert greetings == [b"RFB 003.889\n"] and len(accepted) == 2
    for each in (*accepted, listener):
        each.close()


# --- gui.py on a Mac Lane -----------------------------------------------------------------


def test_a_mac_account_with_a_screen_relay_is_driven_through_it_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Every action reaches the relay in the screen's pixels, Cua Driver is never asked,
    and the relay is the account's own, in its home, or the one guestd is told."""
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("ORBIT_SCREEN_SOCKET", "/Users/x/.orbit/run/screen.sock")
    sent: list[dict[str, Any]] = []

    def relay(payload: dict[str, Any]) -> dict[str, Any]:
        sent.append(payload)
        return {"ok": True, "width": 1920, "height": 1080}

    def driver(*_: Any, **__: Any) -> dict[str, Any]:
        raise AssertionError("Cua Driver was asked")

    monkeypatch.setattr(gui, "_screen", relay)
    monkeypatch.setattr(gui, "_invoke", driver)
    assert gui.has_desktop()
    applied = gui.dispatch_actions(
        [
            {"type": "click", "coordinate": [500, 500]},
            {"type": "drag", "coordinate": [0, 0], "to": [1000, 1000]},
            {"type": "key_down", "keys": ["shift"]},
            {"type": "unknown"},
        ]
    )
    assert applied == 3
    actions = sent[-1]["actions"]
    assert actions[0] == {"type": "click", "x": 960, "y": 540}
    assert actions[1] == {"type": "drag", "x": 0, "y": 0, "to_x": 1920, "to_y": 1080}
    assert gui.screen_size() == (1920, 1080)
    # The agent's own tools find the relay in its home.
    monkeypatch.delenv("ORBIT_SCREEN_SOCKET")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(gui.os, "geteuid", lambda: 600)
    assert gui._screen_socket() is None
    (tmp_path / ".orbit" / "run").mkdir(parents=True)
    (tmp_path / "relay.sock").write_text("")
    # Only the link the Station makes counts, never a file of the account's own.
    (tmp_path / gui.SCREEN_SOCKET).write_text("")
    assert gui._screen_socket() is None
    (tmp_path / gui.SCREEN_SOCKET).unlink()
    (tmp_path / gui.SCREEN_SOCKET).symlink_to(tmp_path / "relay.sock")
    assert gui._screen_socket() == str(tmp_path / gui.SCREEN_SOCKET)
    # Linux never has one.
    monkeypatch.setattr(sys, "platform", "linux")
    assert gui._screen_socket() is None
