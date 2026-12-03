"""A Mac account's own login session, seen and driven through Screen Sharing.

Several accounts of one Mac each have a login session of their own when Screen Sharing opens
one for them: RFB 3.889 adds a session selection to the standard protocol, by which a client
signed in as an account other than the console's asks for a separate session with its own
virtual display. After the selection the connection is plain RFB, which reads that session's
screen and sends keys and pointer events to that session alone, with no privacy grant, as
the server delivers them. The handshake follows rocuronium's ``AgentRFBProtocol`` (MIT):
security type 30, a Diffie-Hellman exchange whose shared secret's MD5 is an AES-128 key for
the account's name and password, ClientInit ``0xC1`` and the selection with command 2.

This file runs as root on the Mac, on the framework's Python, and is standard library only:

* ``up`` signs the account in (opening its session, or attaching to the one it has),
  clicks through the first login's Setup Assistant, then becomes the account's **screen
  relay**: it keeps that one connection and serves the account's processes and root over a
  Unix socket only they may open, so that the account's password stays root's and nothing
  can ask Screen Sharing for another session, the console's included.
* ``gui.py`` talks to the relay with JSON lines: ``capture``, ``size``, ``cursor`` and
  ``input``, whose actions are those of ``gui.dispatch_actions`` in the screen's pixels.

Where Screen Sharing draws the session at a whole multiple of the size asked for, as macOS 27.2
draws a session's 1920x1080 display at twice that each way, the relay serves it at the size
asked for: a capture keeps every ``scale``-th pixel each way, and a point is ``scale`` times
farther from the corner on the server's screen.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import ctypes
import fcntl
import hashlib
import json
import os
import secrets
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import zlib
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gui import peer_uid

#: Where Screen Sharing listens on the Mac itself.
SERVER = ("127.0.0.1", 5900)
_VERSION = b"RFB 003.889\n"
_APPLE_AUTH = 30
_CLIENT_FLAGS = 0xC1  # shared; extended ServerInit; session selection
_VIRTUAL_SESSION = 2
_ENCODINGS = (6, 0, -223)  # zlib, raw, DesktopSize
#: The X keysyms the relay sends, by the key names ``gui.dispatch_actions`` takes; Command
#: is ``Super``, as Screen Sharing maps it.
KEYSYMS = {
    "cmd": 0xFFEB, "command": 0xFFEB, "super": 0xFFEB, "meta": 0xFFEB, "win": 0xFFEB,
    "ctrl": 0xFFE3, "control": 0xFFE3,
    "alt": 0xFFE9, "option": 0xFFE9,
    "shift": 0xFFE1,
    "enter": 0xFF0D, "return": 0xFF0D,
    "esc": 0xFF1B, "escape": 0xFF1B,
    "tab": 0xFF09,
    "space": 0x20,
    "backspace": 0xFF08,
    "delete": 0xFFFF,
    "home": 0xFF50, "end": 0xFF57,
    "page_up": 0xFF55, "pageup": 0xFF55, "page_down": 0xFF56, "pagedown": 0xFF56,
    "left": 0xFF51, "up": 0xFF52, "right": 0xFF53, "down": 0xFF54,
    "insert": 0xFF63, "print_screen": 0xFF61, "caps_lock": 0xFFE5,
    **{f"f{n}": 0xFFBD + n for n in range(1, 13)},
}  # fmt: skip
_SHIFTED = frozenset('~!@#$%^&*()_+{}|:"<>?ABCDEFGHIJKLMNOPQRSTUVWXYZ')
_BUTTONS = {"left": 1, "middle": 2, "right": 4}
_WHEEL = {"up": 8, "down": 16, "left": 32, "right": 64}
#: Where Setup Assistant's buttons are at an account's first login, from the screen's
#: centre, as macOS 27 draws it on Screen Sharing's virtual display: "Other Sign-In
#: Options", "Sign in Later in Settings", "Skip", and "Continue", which ends each later page.
_SETUP_STEPS = ((-290, 262), (-293, 316), (58, 103))
_SETUP_CONTINUE = (315, 262)
#: How long after a connection selected its session Screen Sharing may drop input: on macOS
#: 27.2 it dropped the keys and pointer events of 0.25 to 2.0 s after it connected.
INPUT_DELAY_SEC = 3.0
#: How long Screen Sharing's server may take to send its version, which it sends at once, and
#: how many connections are tried: one made as the server exits, ten seconds after its last
#: viewer left, was never answered, and a new one is.
GREETING_SEC, CONNECT_TRIES = 15.0, 4


class ScreenError(RuntimeError):
    """Screen Sharing refused the account, or the connection failed."""


# --- the connection ------------------------------------------------------------------------


class Connection:
    """One Screen Sharing connection that selected an account's own session, served at
    ``size`` where Screen Sharing draws it at a whole multiple of that (``scale``); its
    ``width``, ``height`` and every point it takes are the served screen's."""

    def __init__(
        self,
        user: str,
        password: str,
        *,
        size: tuple[int, int] | None = None,
        timeout: float = 180,
    ) -> None:
        self.size = size
        for attempt in range(CONNECT_TRIES):
            self.socket = socket.create_connection(SERVER, timeout=GREETING_SEC)
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            try:
                greeting = self.read(12)
                break
            except TimeoutError:
                self.close()
                if attempt == CONNECT_TRIES - 1:
                    raise ScreenError("Screen Sharing's server did not answer") from None
                time.sleep(2)
        self.socket.settimeout(timeout)
        self._framed(*_handshake(self, greeting, user, password))
        self.ready_at = time.monotonic() + INPUT_DELAY_SEC
        self.socket.settimeout(60)
        self._inflate = zlib.decompressobj()
        self.buttons = 0
        self.position = (self.width // 2, self.height // 2)
        self.send(
            b"\x00\x00\x00\x00"
            + struct.pack(">BBBBHHHBBB3x", 32, 24, 0, 1, 255, 255, 255, 16, 8, 0)
        )
        self.send(
            struct.pack(">BxH", 2, len(_ENCODINGS))
            + b"".join(struct.pack(">i", each) for each in _ENCODINGS)
        )

    def _framed(self, frame_width: int, frame_height: int) -> None:
        """The server's screen, in its own pixels, and the scale it is served at."""
        self.frame_width, self.frame_height = frame_width, frame_height
        self.scale = scale_of((frame_width, frame_height), self.size)
        self.width, self.height = frame_width // self.scale, frame_height // self.scale
        self.pixels = bytearray(frame_width * frame_height * 4)

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.socket.close()

    def send(self, data: bytes) -> None:
        self.socket.sendall(data)

    def read(self, size: int) -> bytes:
        data = bytearray()
        while len(data) < size:
            chunk = self.socket.recv(size - len(data))
            if not chunk:
                raise ScreenError("Screen Sharing closed the connection")
            data += chunk
        return bytes(data)

    def capture(self) -> bytearray:
        """The server's whole screen now, four bytes a pixel: blue, green, red, unused."""
        self.send(struct.pack(">BBHHHH", 3, 0, 0, 0, self.frame_width, self.frame_height))
        while not self._message():
            pass
        return self.pixels

    def _message(self) -> bool:
        kind = self.read(1)[0]
        if kind == 2:  # bell
            return False
        if kind == 3:  # the session's clipboard
            (length,) = struct.unpack(">3xI", self.read(7))
            self.read(length)
            return False
        if kind != 0:
            raise ScreenError(f"Screen Sharing sent an unknown message {kind}")
        (count,) = struct.unpack(">xH", self.read(3))
        drawn = False
        for _ in range(count):
            x, y, width, height, encoding = struct.unpack(">HHHHi", self.read(12))
            if encoding == -223:
                self._framed(width, height)
                continue
            if encoding == 0:
                data = self.read(width * height * 4)
            elif encoding == 6:
                (length,) = struct.unpack(">I", self.read(4))
                data = self._inflate.decompress(self.read(length))
            else:
                raise ScreenError(
                    f"Screen Sharing sent an encoding it was not asked for: {encoding}"
                )
            stride = width * 4
            for row in range(height):
                start = ((y + row) * self.frame_width + x) * 4
                self.pixels[start : start + stride] = data[row * stride : (row + 1) * stride]
            drawn = True
        return drawn

    def black(self) -> bool:
        """Whether the screen as last captured is black throughout, as the first connection
        after Screen Sharing starts shows it until it reconnects."""
        return not any(self.pixels[:: 4 * 997])

    # --- input --------------------------------------------------------------------------

    def _ready(self) -> None:
        """Wait out the moment after connecting in which Screen Sharing drops input."""
        wait = self.ready_at - time.monotonic()
        if wait > 0:
            time.sleep(wait)

    def pointer(self, x: int, y: int, buttons: int | None = None) -> None:
        if buttons is not None:
            self.buttons = buttons
        x = max(0, min(self.width - 1, int(x)))
        y = max(0, min(self.height - 1, int(y)))
        self.position = (x, y)
        self._ready()
        self.send(struct.pack(">BBHH", 5, self.buttons, x * self.scale, y * self.scale))
        time.sleep(0.02)

    def key(self, keysym: int, down: bool) -> None:
        self._ready()
        self.send(struct.pack(">BBxxI", 4, 1 if down else 0, keysym))
        time.sleep(0.02)

    def tap(self, keysym: int) -> None:
        self.key(keysym, True)
        self.key(keysym, False)

    def type(self, text: str) -> None:
        for character in text:
            if character == "\n":
                self.tap(KEYSYMS["return"])
            elif character == "\t":
                self.tap(KEYSYMS["tab"])
            elif character in _SHIFTED:
                self.key(KEYSYMS["shift"], True)
                self.tap(ord(character))
                self.key(KEYSYMS["shift"], False)
            else:
                self.tap(keysym(character))

    def click(self, x: int, y: int, button: str = "left", count: int = 1) -> None:
        mask = _BUTTONS.get(button, 1)
        self.pointer(x, y)
        for _ in range(max(1, count)):
            self.pointer(x, y, self.buttons | mask)
            time.sleep(0.04)
            self.pointer(x, y, self.buttons & ~mask)
            time.sleep(0.04)


def scale_of(frame: tuple[int, int], size: tuple[int, int] | None) -> int:
    """How many of the server's pixels each way one served pixel is: the whole multiple of
    ``size`` the server's screen is, else 1."""
    if not size or not size[0] or not size[1] or frame[0] % size[0] or frame[1] % size[1]:
        return 1
    scale = frame[0] // size[0]
    return scale if scale >= 1 and frame[1] // size[1] == scale else 1


def keysym(name: str) -> int:
    """The keysym of a key name or a character: Latin-1 as it is, any other character as
    its Unicode keysym, which Screen Sharing types as that character."""
    if name.lower() in KEYSYMS:
        return KEYSYMS[name.lower()]
    if len(name) != 1:
        raise ScreenError(f"no key is named {name!r}")
    code = ord(name)
    return code if code < 0x100 else 0x01000000 | code


def _handshake(
    connection: Connection, greeting: bytes, user: str, password: str
) -> tuple[int, int]:
    read, send = connection.read, connection.send
    if not greeting.startswith(b"RFB 003."):
        raise ScreenError("no Screen Sharing server answered")
    send(_VERSION)
    (count,) = read(1)
    if count == 0:
        (length,) = struct.unpack(">I", read(4))
        raise ScreenError(
            f"Screen Sharing refused the connection: {read(length).decode(errors='replace')}"
        )
    if _APPLE_AUTH not in read(count):
        raise ScreenError("Screen Sharing does not offer account authentication")
    send(bytes([_APPLE_AUTH]))
    generator, size = struct.unpack(">HH", read(4))
    prime = int.from_bytes(read(size), "big")
    theirs = int.from_bytes(read(size), "big")
    mine = secrets.randbelow(prime - 3) + 2
    key = hashlib.md5(
        pow(theirs, mine, prime).to_bytes(size, "big"), usedforsecurity=False
    ).digest()
    credentials = _encrypt(key, _credentials(user, password))
    send(credentials + pow(generator, mine, prime).to_bytes(size, "big"))
    if struct.unpack(">I", read(4))[0] != 0:
        raise ScreenError(f"Screen Sharing refused {user}'s name or password")
    send(bytes([_CLIENT_FLAGS]))
    width, height = struct.unpack(">HH", read(4))
    read(16)  # the server's pixel format, which the client replaces
    (length,) = struct.unpack(">I", read(4))
    name = read(length)
    if len(name) < 6 or not struct.unpack(">I", name[2:6])[0] & 0x04:
        raise ScreenError("Screen Sharing offers no session selection on this Mac")
    (length,) = struct.unpack(">H", read(2))
    read(length)  # the sessions there are
    selection = bytearray(74)
    selection[0:2] = struct.pack(">H", 72 + len(credentials))
    selection[2:4] = struct.pack(">H", 2)
    selection[8] = _VIRTUAL_SESSION
    selection[10:23] = b"Orbit station"
    send(bytes(selection) + credentials)
    (length,) = struct.unpack(">H", read(2))
    answer = read(length)
    if len(answer) < 3 or answer[2] != 0:
        raise ScreenError(f"Screen Sharing refused {user} a session of its own")
    return width, height


def _credentials(user: str, password: str) -> bytes:
    """The name at 0 and the password at 64 of 128 bytes, each ended with a zero, the rest
    random."""
    name, secret = user.encode(), password.encode()
    if not 0 < len(name) < 64 or not 0 < len(secret) < 64:
        raise ScreenError("an account name and password each take 1 to 63 bytes")
    block = bytearray(os.urandom(128))
    block[: len(name) + 1] = name + b"\0"
    block[64 : 64 + len(secret) + 1] = secret + b"\0"
    return bytes(block)


def _encrypt(key: bytes, data: bytes) -> bytes:
    """AES-128 in ECB mode, by CommonCrypto (``CCCrypt``)."""
    system = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    system.CCCrypt.restype = ctypes.c_int32
    system.CCCrypt.argtypes = [
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_size_t,
        ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_size_t),
    ]  # fmt: skip
    out = ctypes.create_string_buffer(len(data))
    moved = ctypes.c_size_t(0)
    # kCCEncrypt, kCCAlgorithmAES128, kCCOptionECBMode
    status = system.CCCrypt(0, 0, 2, key, 16, None, data, len(data), out, len(data), moved)
    if status != 0 or moved.value != len(data):
        raise ScreenError(f"CommonCrypto could not encrypt the credentials ({status})")
    return out.raw


# --- PNG ----------------------------------------------------------------------------------


def png(
    pixels: bytes | bytearray,
    width: int,
    height: int,
    max_dimension: int | None = None,
    scale: int = 1,
) -> bytes:
    """A PNG of a BGRX screen, every ``step``-th pixel each way: at least every ``scale``-th,
    more where ``max_dimension`` caps the served screen's longest side, so it never exceeds
    the cap."""
    step = scale
    if max_dimension and max(width, height) > max_dimension * scale:
        step = -(-max(width, height) // max_dimension)
    out_width, out_height = -(-width // step), -(-height // step)
    rows = bytearray()
    stride = width * 4
    for row in range(0, height, step):
        line = pixels[row * stride : (row + 1) * stride]
        rgb = bytearray(out_width * 3)
        rgb[0::3] = line[2 :: 4 * step][:out_width]
        rgb[1::3] = line[1 :: 4 * step][:out_width]
        rgb[2::3] = line[0 :: 4 * step][:out_width]
        rows += b"\0" + rgb

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    header = struct.pack(">IIBBBBB", out_width, out_height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(bytes(rows), 6))
        + chunk(b"IEND", b"")
    )


# --- signing in ----------------------------------------------------------------------------


def _processes(uid: int) -> set[str]:
    """The names of the account's processes."""
    listed = subprocess.run(
        ["/bin/ps", "-axo", "uid=,comm="], capture_output=True, text=True, check=False
    ).stdout
    names = set()
    for line in listed.splitlines():
        owner, _, command = line.strip().partition(" ")
        if owner == str(uid):
            names.add(command.strip().rsplit("/", 1)[-1])
    return names


def _visible(connection: Connection, user: str, password: str) -> Connection:
    """The connection, or a new one to the same session where it shows only black, as the
    first connection after Screen Sharing starts does until it reconnects."""
    for _ in range(3):
        connection.capture()
        if not connection.black():
            break
        connection.close()
        time.sleep(2)
        connection = Connection(user, password, size=connection.size)
    return connection


def _settled(connection: Connection, user: str, password: str) -> Connection:
    """The connection once its screen shows something and has stopped changing, as a page
    of Setup Assistant does a moment after it appears; within half a minute."""
    connection = _visible(connection, user, password)
    previous = bytes(connection.pixels[:: 4 * 499])
    for _ in range(15):
        time.sleep(2)
        connection.capture()
        sample = bytes(connection.pixels[:: 4 * 499])
        if sample == previous and not connection.black():
            break
        previous = sample
    return connection


def sign_in(
    user: str,
    uid: int,
    password: str,
    *,
    size: tuple[int, int] | None = None,
    frames: str | None = None,
    timeout: float = 360,
) -> tuple[Connection, dict[str, Any]]:
    """Open the account's session, or attach to it, and click through Setup Assistant at its
    first login; the connection, served at ``size`` where it can be, once the session shows
    its Dock and Finder. Each round of clicks starts once Setup Assistant's page has settled;
    a round that missed, as one begun on a page still drawing does, is begun again. Where it
    fails, the last screen is saved in ``frames``."""
    started = time.monotonic()
    connection = Connection(user, password, size=size)
    report: dict[str, Any] = {
        "width": connection.width,
        "height": connection.height,
        "scale": connection.scale,
    }
    centre = (connection.width // 2, connection.height // 2)
    deadline = started + timeout
    rounds = clicks = 0
    while time.monotonic() < deadline:
        running = _processes(uid)
        if "Setup Assistant" in running:
            if rounds == 3:
                break
            rounds += 1
            connection = _settled(connection, user, password)
            for dx, dy in _SETUP_STEPS:
                connection.click(centre[0] + dx, centre[1] + dy)
                clicks += 1
                time.sleep(2)
            for _ in range(10):
                if "Setup Assistant" not in _processes(uid):
                    break
                connection.click(centre[0] + _SETUP_CONTINUE[0], centre[1] + _SETUP_CONTINUE[1])
                clicks += 1
                time.sleep(3)
            continue
        if {"Dock", "Finder"} <= running:
            report.update(
                setup_assistant=rounds,
                clicks=clicks,
                seconds=round(time.monotonic() - started, 1),
            )
            return _visible(connection, user, password), report
        time.sleep(1)
    if frames:
        with contextlib.suppress(OSError):
            connection.capture()
            with open(os.path.join(frames, "sign-in.png"), "wb") as saved:
                saved.write(
                    png(
                        connection.pixels,
                        connection.frame_width,
                        connection.frame_height,
                        scale=connection.scale,
                    )
                )
    connection.close()
    if rounds == 3:
        raise ScreenError(f"Setup Assistant did not end after {clicks} clicks in {rounds} rounds")
    raise ScreenError(f"{user}'s session did not show its desktop within {timeout:g}s")


# --- the relay -----------------------------------------------------------------------------


class Relay:
    """The account's screen, served to the account's processes and root: one connection,
    every request in turn."""

    def __init__(self, user: str, uid: int, password: str, connection: Connection) -> None:
        self.user, self.uid, self.password = user, uid, password
        self.connection = connection
        self.lock = threading.Lock()

    def handle(self, request: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            try:
                return self._handle(request)
            except (OSError, ScreenError):
                # A dropped connection: once again, on a new one to the same session.
                self.connection.close()
                self.connection = _visible(
                    Connection(self.user, self.password, size=self.connection.size),
                    self.user,
                    self.password,
                )
                return self._handle(request)

    def _handle(self, request: dict[str, Any]) -> dict[str, Any]:
        op, connection = request.get("op"), self.connection
        if op == "size":
            return {"width": connection.width, "height": connection.height}
        if op == "cursor":
            return {"x": connection.position[0], "y": connection.position[1]}
        if op == "capture":
            pixels = connection.capture()
            data = png(
                pixels,
                connection.frame_width,
                connection.frame_height,
                request.get("max_dimension"),
                connection.scale,
            )
            return {"png": base64.b64encode(data).decode("ascii")}
        if op == "input":
            for action in request.get("actions") or []:
                _act(connection, action)
            return {"applied": len(request.get("actions") or [])}
        raise ScreenError(f"unknown request {op!r}")


def _act(connection: Connection, action: dict[str, Any]) -> None:
    """One action of ``gui.dispatch_actions``, its points in the screen's pixels."""
    kind = action.get("type")
    x, y = action.get("x", connection.position[0]), action.get("y", connection.position[1])
    button = str(action.get("button") or "left")
    if kind in {"click", "double_click", "right_click"}:
        count = 2 if kind == "double_click" else int(action.get("clicks") or 1)
        connection.click(x, y, "right" if kind == "right_click" else button, count)
    elif kind == "move":
        connection.pointer(x, y)
    elif kind == "drag":
        mask = _BUTTONS.get(button, 1)
        to_x, to_y = action["to_x"], action["to_y"]
        connection.pointer(x, y)
        connection.pointer(x, y, connection.buttons | mask)
        for step in range(1, 11):
            connection.pointer(x + (to_x - x) * step / 10, y + (to_y - y) * step / 10)
            time.sleep(0.03)
        connection.pointer(to_x, to_y, connection.buttons & ~mask)
    elif kind == "scroll":
        wheel = _WHEEL.get(str(action.get("direction") or "down"), 16)
        connection.pointer(x, y)
        for _ in range(max(1, min(50, int(action.get("amount") or 3)))):
            connection.pointer(x, y, connection.buttons | wheel)
            connection.pointer(x, y, connection.buttons & ~wheel)
    elif kind in {"mouse_down", "mouse_up"}:
        mask = _BUTTONS.get(button, 1)
        held = connection.buttons | mask if kind == "mouse_down" else connection.buttons & ~mask
        connection.pointer(x, y, held)
    elif kind == "type":
        connection.type(str(action.get("text") or ""))
    elif kind in {"key", "key_down", "key_up"}:
        keys = [keysym(str(key)) for key in action.get("keys") or []]
        if kind != "key_up":
            for each in keys:
                connection.key(each, True)
        if kind != "key_down":
            for each in reversed(keys):
                connection.key(each, False)
    elif kind == "wait":
        duration = action.get("duration_ms")
        time.sleep((500 if duration is None else duration) / 1000)
    else:
        raise ScreenError(f"no such desktop action {kind!r}")


def serve(relay: Relay, path: str, gid: int) -> None:
    """Answer the account's processes and root at ``path`` until the account goes."""
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    previous = os.umask(0o177)
    try:
        listener.bind(path)
    finally:
        os.umask(previous)
    os.chown(path, relay.uid, gid)
    listener.listen(16)

    def answer(client: socket.socket) -> None:
        with client:
            if peer_uid(client) not in (0, relay.uid):
                return
            stream = client.makefile("rwb")
            for line in stream:
                try:
                    reply: dict[str, Any] = {"ok": True, **relay.handle(json.loads(line))}
                except Exception as error:  # every failure is the client's to report
                    reply = {"ok": False, "error": f"{type(error).__name__}: {error}"}
                stream.write(json.dumps(reply).encode() + b"\n")
                stream.flush()

    while True:
        client, _ = listener.accept()
        threading.Thread(target=answer, args=(client,), daemon=True).start()


# --- the command ---------------------------------------------------------------------------


def _alive(pid_file: str) -> bool:
    try:
        with open(pid_file) as handle:
            pid = int(handle.read().strip())
        os.kill(pid, 0)
    except (OSError, ValueError):
        return False
    return True


def up(args: argparse.Namespace) -> int:
    """Sign the account in and serve its screen, unless a relay already does; one JSON line."""
    if _alive(args.pid_file):
        print(json.dumps({"serving": True}), flush=True)
        return 0
    with open(args.password_file) as handle:
        password = handle.readline().strip()
    with open(args.lock, "a") as lock:
        # One sign-in at a time: an account's first login loads the Mac heavily.
        fcntl.flock(lock, fcntl.LOCK_EX)
        connection, report = sign_in(
            args.user,
            args.uid,
            password,
            size=tuple(args.expect) if args.expect else None,
            frames=os.path.dirname(args.password_file),
        )
    if args.expect and (connection.width, connection.height) != tuple(args.expect):
        connection.close()
        print(json.dumps({**report, "refused": "size"}), flush=True)
        return 3
    reader, writer = os.pipe()
    if os.fork():
        os.close(writer)
        said = os.read(reader, 64)
        print(json.dumps({**report, "serving": said == b"ready"}), flush=True)
        return 0 if said == b"ready" else 1
    os.close(reader)
    os.setsid()
    if os.fork():
        os._exit(0)
    devnull = os.open(os.devnull, os.O_RDWR)
    for descriptor in (0, 1, 2):
        os.dup2(devnull, descriptor)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    relay = Relay(args.user, args.uid, password, connection)
    with open(args.pid_file, "w") as handle:
        handle.write(f"{os.getpid()}\n")
    threading.Thread(target=serve, args=(relay, args.socket, args.gid), daemon=True).start()
    for _ in range(100):
        if os.path.exists(args.socket):
            break
        time.sleep(0.05)
    os.write(writer, b"ready")
    os.close(writer)
    while True:
        time.sleep(3600)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="screen", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    starting = commands.add_parser("up")
    starting.add_argument("--user", required=True)
    starting.add_argument("--uid", type=int, required=True)
    starting.add_argument("--gid", type=int, required=True)
    starting.add_argument("--password-file", required=True)
    starting.add_argument("--socket", required=True)
    starting.add_argument("--pid-file", required=True)
    starting.add_argument("--lock", required=True)
    starting.add_argument("--expect", type=int, nargs=2)
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        print(json.dumps({"refused": "screen runs as root"}), flush=True)
        return 2
    try:
        return up(args)
    except (OSError, ScreenError) as error:
        print(json.dumps({"refused": f"{type(error).__name__}: {error}"}), flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
