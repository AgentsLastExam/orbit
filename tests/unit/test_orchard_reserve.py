"""guestd holds Orbit's reserve in a macOS guest without writing it, and keeps it open: APFS
gives a closed file's preallocated blocks back after some minutes, and a Tart disk image on
the Mac would take every byte of a reserve written out."""

from __future__ import annotations

import fcntl
import os
import shutil
import struct
import sys
from collections import namedtuple
from collections.abc import Iterator
from pathlib import Path

import pytest

from orbit.run.guestd import main as guestd

pytestmark = pytest.mark.unit

_Usage = namedtuple("_Usage", "total used free")
_MIB = 1 << 20


class _Fcntl:
    """``fcntl.fcntl`` for ``F_PREALLOCATE``: the lengths asked, each call allocating at most
    half of it in whole 4 KiB blocks, as APFS allocates part of what is free."""

    def __init__(self) -> None:
        self.asked: list[int] = []
        self.allocated = 0

    def __call__(self, fd: int, command: int, store: bytes) -> bytes:
        flags, mode, offset, length, _ = struct.unpack("IiqqQ", store)
        assert (command, flags, mode, offset) == (42, 0, 3, 0)  # from the physical end
        self.asked.append(length)
        allocated = min(length, -(-length // 2 // 4096) * 4096)
        self.allocated += allocated
        return struct.pack("IiqqQ", flags, mode, offset, length, allocated)


@pytest.fixture
def macos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Path, _Fcntl]]:
    """A 40 MiB APFS volume the image holds 10 MiB of, with guestd's reserve on it and none
    held yet."""
    path = tmp_path / "reserve"
    preallocate = _Fcntl()

    def usage(_path: object) -> _Usage:
        held = path.stat().st_size if path.exists() else 0
        return _Usage(40 * _MIB, 10 * _MIB + held, 30 * _MIB - held)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(shutil, "disk_usage", usage)
    monkeypatch.setattr(fcntl, "fcntl", preallocate)
    monkeypatch.setattr(guestd, "_held_reserve", None)
    yield path, preallocate
    if guestd._held_reserve is not None:
        guestd._held_reserve.close()


def _held(path: Path) -> bool:
    """Whether guestd holds ``path`` open."""
    handle = guestd._held_reserve
    return (
        handle is not None
        and not handle.closed
        and os.fstat(handle.fileno()).st_ino == path.stat().st_ino
    )


def test_the_reserve_is_a_hole_allocated_a_part_at_each_call_and_held_open(
    macos: tuple[Path, _Fcntl],
) -> None:
    """Its end is set first, so nothing is written, and its blocks are asked for again until
    all are allocated; guestd keeps it open."""
    path, preallocate = macos
    guestd._fit_reserve(path, 20 * _MIB)
    target = 10 * _MIB - _MIB // 2  # half a MiB short of the 10 MiB the agent's 20 leave
    assert path.stat().st_size == target and path.stat().st_blocks == 0
    assert preallocate.asked[0] == target and len(preallocate.asked) > 1
    assert preallocate.allocated == target and _held(path)


def test_guestd_allocates_a_reserve_apfs_gave_back_again_as_it_starts(
    macos: tuple[Path, _Fcntl],
) -> None:
    """At a boot, or once no guestd held it for some minutes, the reserve keeps its size but
    none of its blocks."""
    path, preallocate = macos
    with path.open("wb") as hole:
        hole.truncate(4 * _MIB)
    guestd._keep_reserve(path)
    assert preallocate.allocated == 4 * _MIB and _held(path)
