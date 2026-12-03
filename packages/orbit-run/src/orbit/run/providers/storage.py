"""What Providers share in giving a Sandbox its ``storage_mb``: the size of a disk Orbit makes
for it, the room a Host keeps free beside the Sandboxes' disks, and what a disk of ptq's needs
of the filesystem its files are on."""

from __future__ import annotations

import asyncio
import fcntl
import shutil
import struct
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from orbit.core.errors import ProviderStartError
from orbit.run.guestd.protocol import RESERVE_MB

if TYPE_CHECKING:
    from orbit.run.transport import GuestClient

__all__ = [
    "HOST_RESERVE_MB",
    "MARGIN_MB",
    "METADATA_SHARE",
    "check_block_map",
    "check_host_room",
    "disk_mb",
    "host_full",
    "settled",
]

#: What a Host's filesystem keeps free, in MiB. A Sandbox's disk there is sparse and takes the
#: Host's blocks only as it is written, so a Host whose filesystem has less refuses a new
#: Sandbox at once rather than let the Sandboxes' writes fail as it fills.
HOST_RESERVE_MB = 10240

#: What a disk Orbit makes holds beyond what is written to it, for its filesystem's own
#: metadata: a 32nd of what is written, and a margin. Sparse, it costs a Host nothing until
#: written, and Orbit's reserve holds whatever the agent may not use of it.
METADATA_SHARE = 32
MARGIN_MB = 1024


def check_host_room(path: Path) -> None:
    """Refuse a new Sandbox whose disk would be on ``path`` where the Host's filesystem has
    less than ``HOST_RESERVE_MB`` free."""
    free = shutil.disk_usage(path).free >> 20
    if free < HOST_RESERVE_MB:
        raise host_full(path, free)


def host_full(path: object, free_mb: object) -> ProviderStartError:
    """What refuses a Sandbox where the Host's filesystem holding ``path`` has ``free_mb``,
    less than ``HOST_RESERVE_MB``."""
    return ProviderStartError(
        f"the Host's filesystem holding {path} has {free_mb} MB free, less than the "
        f"{HOST_RESERVE_MB} MB Orbit keeps free there: free some before starting a Sandbox"
    )


def disk_mb(image_mb: int, room_mb: int) -> int:
    """The size, in MiB, of a disk Orbit makes for a Sandbox: ``image_mb`` of a filesystem it
    holds whole, as a VM's image, and ``room_mb`` to be written there, the Sandbox's room
    and what is copied on with it, besides Orbit's reserve and the filesystem's metadata."""
    written = room_mb + RESERVE_MB
    return image_mb + written + written // METADATA_SHARE + MARGIN_MB


#: ``FS_IOC_FIEMAP``, and its ``struct fiemap`` header asking for no extents.
_FIEMAP = 0xC020660B
_FIEMAP_HEADER = struct.pack("=QQIIII", 0, 2**64 - 1, 0, 0, 0, 0)


def check_block_map(path: Path, setting: str) -> None:
    """Refuse a disk of ``ptq``'s whose files would be in ``path`` where that filesystem has no
    block map (``FIEMAP``), as tmpfs has none: ptq tells the blocks gVisor reserved from holes by
    it, and without it would refuse to write them back on a full disk, losing them. ``setting``
    names what moves the directory."""
    try:
        with tempfile.TemporaryFile(dir=path) as probe:
            fcntl.ioctl(probe.fileno(), _FIEMAP, bytearray(_FIEMAP_HEADER))
    except OSError as error:
        raise ProviderStartError(
            f"{path} is on a filesystem without a block map (FIEMAP: {error.strerror}), such "
            f"as tmpfs, where a Sandbox's disk could lose what it wrote: move it with {setting}"
        ) from error


async def settled(client: GuestClient) -> int:
    """What a Sandbox's disk of ptq's holds, in bytes, once gVisor has given it back what was
    just removed, which it does within seconds (measured: 385 of 1025 MiB still held right
    after, none 10 s later): at the first of readings a second apart that holds no less than
    the one before, at most 30."""
    _, used, _ = await client.disk_usage("/")
    for _ in range(30):
        await asyncio.sleep(1)
        _, now, _ = await client.disk_usage("/")
        if now >= used:
            return now
        used = now
    return used
