"""What Providers share in holding a Sandbox to its ``storage_mb``: the room a Host keeps
free beside the Sandboxes' disks, and when a Provider that holds a Sandbox to its
``storage_mb`` by measuring what it wrote measures it next.

A measurement walks what the Sandbox wrote, which costs more the more files it holds, and
between two measurements the Sandbox can write past its limit as fast as the disk takes it.
So the next one comes when the Sandbox could first reach its limit at that speed: often
where little is left, rarely where much is, within bounds. A Sandbox of a small limit, or
near a large one, is measured every :data:`MIN_SEC`.
"""

from __future__ import annotations

import fcntl
import shutil
import struct
import tempfile
from pathlib import Path

from orbit.core.errors import ProviderStartError
from orbit.run.guestd.protocol import RESERVE_MB

__all__ = [
    "HOST_RESERVE_MB",
    "MARGIN_MB",
    "MAX_SEC",
    "METADATA_SHARE",
    "MIN_SEC",
    "WRITE_RATE",
    "check_block_map",
    "check_host_room",
    "disk_mb",
    "host_full",
    "interval",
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

#: The fastest a Sandbox writes to a disk, in bytes a second: measured, one writing with
#: ``dd`` reached bursts of 2 GiB a second on an NVMe disk (Providers README).
WRITE_RATE = 2 << 30
#: The bounds: at most one walk every 5 s, and nothing it holds unseen for over 5 minutes.
MIN_SEC = 5.0
MAX_SEC = 300.0


def interval(headroom: int) -> float:
    """Seconds until the next measurement of a Sandbox ``headroom`` bytes below its limit."""
    return min(max(headroom / WRITE_RATE, MIN_SEC), MAX_SEC)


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
