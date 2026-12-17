"""The desktop resolution a Run sets for every Sandbox, and the check that it holds.

The resolution is not part of any image: each Provider applies the request's as the Sandbox
starts, or refuses one it cannot give, then asks the desktop what it got, so a desktop that
ignored it fails the Sandbox rather than leaving an agent a screen its RunLock does not
describe.
"""

from __future__ import annotations

import asyncio
import struct
import zlib

from orbit.core.errors import ProviderCapabilityError, ProviderStartError
from orbit.core.sandbox import DesktopResolution
from orbit.run.transport import GuestClient

__all__ = ["CONTAINER_VARIABLE", "await_drawn", "drawn", "require_resolution"]

#: Where a container desktop takes its size from. The name is the one VNC desktop images
#: share, the Orbit container base among them, but any X server can start at it.
CONTAINER_VARIABLE = "VNC_RESOLUTION"


async def require_resolution(
    client: GuestClient, requested: DesktopResolution, *, container: bool = False
) -> DesktopResolution:
    """The desktop's resolution, once it has shown that it is the one requested.

    A container's desktop is its image's own X server, so only the image can fix one of
    another size, and the refusal says how.
    """
    width, height = await client.screen_size()
    if (width, height) != (requested.width, requested.height):
        fix = (
            f"the image's X server must start at the size {CONTAINER_VARIABLE} names, "
            f"as in Xvfb :1 -screen 0 ${{{CONTAINER_VARIABLE}}}x24; "
            if container
            else ""
        )
        raise ProviderCapabilityError(
            f"the desktop is {width}x{height}, not the requested {requested}; {fix}"
            "see the Providers README on desktop resolution"
        )
    return requested


def drawn(png: bytes) -> bool:
    """Whether a capture shows something drawn: more than one colour.

    An X server answers captures as soon as it starts, with one colour over the whole
    screen, and a desktop session's window manager runs well before it has drawn the panel
    and the background; a capture of one colour is an empty screen. A PNG the check cannot
    read counts as drawn, since only Orbit's own captures, Cua Driver's or a Mac Lane's
    screen relay's, are checked.
    """
    if png[:8] != b"\x89PNG\r\n\x1a\n":
        return False
    width = height = depth = kind = 0
    data = bytearray()
    offset = 8
    while offset + 8 <= len(png):
        length, name = struct.unpack(">I4s", png[offset : offset + 8])
        body = png[offset + 8 : offset + 8 + length]
        if name == b"IHDR":
            width, height, depth, kind = struct.unpack(">IIBB", body[:10])
        elif name == b"IDAT":
            data += body
        offset += 12 + length
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(kind)
    if not width or channels is None or depth != 8:
        return True
    try:
        raw = zlib.decompress(bytes(data))
    except zlib.error:
        return True
    stride = width * channels
    previous = bytearray(stride)
    first: bytes | None = None
    for row in range(height):
        start = row * (stride + 1)
        line = _unfiltered(
            raw[start], bytearray(raw[start + 1 : start + 1 + stride]), previous, channels
        )
        if first is None:
            first = bytes(line[:channels])
        if line != bytearray(first * width):
            return True
        previous = line
    return False


def _unfiltered(kind: int, line: bytearray, previous: bytearray, step: int) -> bytearray:
    """One row of a PNG's pixels from its filtered bytes (PNG's five filters)."""
    for index in range(len(line)):
        left = line[index - step] if index >= step else 0
        up = previous[index]
        corner = previous[index - step] if index >= step else 0
        if kind == 1:
            line[index] = (line[index] + left) & 0xFF
        elif kind == 2:
            line[index] = (line[index] + up) & 0xFF
        elif kind == 3:
            line[index] = (line[index] + (left + up) // 2) & 0xFF
        elif kind == 4:
            estimate = left + up - corner
            distances = (abs(estimate - left), abs(estimate - up), abs(estimate - corner))
            nearest = (left, up, corner)[distances.index(min(distances))]
            line[index] = (line[index] + nearest) & 0xFF
    return line


async def await_drawn(client: GuestClient, timeout_sec: float = 180) -> None:
    """Wait until the desktop's capture shows something drawn, not until its session's
    window manager runs: the agent's first look must be at its desktop, not a blank one."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_sec
    last = "no capture yet"
    while loop.time() < deadline:
        try:
            # Read off the event loop: a blank capture is decoded whole.
            if await asyncio.to_thread(drawn, await client.screenshot()):
                return
            last = "every capture was of one colour"
        except Exception as error:
            last = f"{type(error).__name__}: {error}"
        await asyncio.sleep(1.0)
    raise ProviderStartError(f"the desktop showed nothing drawn within {timeout_sec:g}s: {last}")
