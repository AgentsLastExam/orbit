"""A guest operation that finds the Sandbox's disk full says so, rather than that the guest
stopped answering."""

from __future__ import annotations

import errno
import os
import shutil
from collections import namedtuple
from pathlib import Path

import pytest
from tests.unit.test_guest_uploads import client

from orbit.core.errors import GuestUnreachableError, ProviderStartError, StorageExhaustedError
from orbit.run.guestd.main import _os_failure
from orbit.run.guestd.protocol import ERR_INTERNAL, ERR_NO_SPACE, ERR_PERMISSION

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def reserve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Where guestd keeps Orbit's reserve in these tests."""
    path = tmp_path / "reserve"
    monkeypatch.setattr(
        "orbit.run.guestd.main.RESERVE", dict.fromkeys(("linux", "macos"), str(path))
    )
    return path


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["pipe", "tcp"])
async def test_a_write_to_a_full_disk_is_storage_exhausted(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every file it writes is ``/dev/full``, which fails a write with ENOSPC as a full disk
    does; with no reserve of Orbit's left to free, the write is the disk's."""
    monkeypatch.setattr(
        "orbit.run.guestd.main._open_for_write",
        lambda _path, *, append: os.open("/dev/full", os.O_WRONLY),
    )
    async with client(kind) as guest:
        with pytest.raises(StorageExhaustedError, match=r"disk is full.*\[no_space\]"):
            await guest.write_file(str(tmp_path / "file"), b"more than fits")
        # The session goes on.
        assert (await guest.exec(["true"]))[0] == 0


@pytest.mark.asyncio
async def test_another_failure_is_still_the_guests(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("a file, not a directory")
    async with client("pipe") as guest:
        with pytest.raises(GuestUnreachableError) as failed:
            await guest.write_file(str(tmp_path / "file" / "below-a-file"), b"x")
        assert not isinstance(failed.value, StorageExhaustedError)


def test_errors_of_a_full_disk_have_their_own_code() -> None:
    assert _os_failure(OSError(errno.ENOSPC, "No space left on device")).code == ERR_NO_SPACE
    assert _os_failure(OSError(errno.EDQUOT, "Disk quota exceeded")).code == ERR_NO_SPACE
    assert _os_failure(PermissionError(errno.EACCES, "denied")).code == ERR_PERMISSION
    assert _os_failure(OSError(errno.EIO, "Input/output error")).code == ERR_INTERNAL


@pytest.mark.asyncio
async def test_orbits_write_to_a_disk_the_agent_filled_goes_into_its_reserve(
    tmp_path: Path, reserve: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The disk is full while Orbit's reserve holds its room: freed, the write goes on."""
    reserve.write_bytes(bytes(1 << 20))
    real = os.open
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: _Usage(40 << 20, 40 << 20, 0))

    def opened(path: Path, *, append: bool) -> int:
        if reserve.exists():
            return real("/dev/full", os.O_WRONLY)
        return real(path, os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else os.O_TRUNC))

    monkeypatch.setattr("orbit.run.guestd.main._open_for_write", opened)
    async with client("pipe") as guest:
        await guest.write_file(str(tmp_path / "prompt.md"), b"the instruction")
        assert not reserve.exists()
        assert (tmp_path / "prompt.md").read_bytes() == b"the instruction"


_Usage = namedtuple("_Usage", "total used free")


@pytest.mark.asyncio
async def test_a_failed_reservation_cannot_grant_extra_space(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: _Usage(500 << 20, 0, 500 << 20))
    monkeypatch.setattr("orbit.run.guestd.main._fit_reserve", lambda _path, _size: None)
    async with client("pipe") as guest:
        with pytest.raises(ProviderStartError, match="guest reserve: 500 MiB free"):
            await guest.reserve(0)


@pytest.mark.asyncio
async def test_the_reserve_leaves_the_agent_the_room_asked_and_is_freed(
    reserve: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A filesystem of 40 MiB with 10 MiB of the image's: the reserve takes what the agent's
    room leaves, grows and shrinks to it, and is freed, all of it or only what the disk lacks."""

    def usage(_path: object) -> _Usage:
        held = reserve.stat().st_size if reserve.exists() else 0
        return _Usage(40 << 20, (10 << 20) + held, (30 << 20) - held)

    monkeypatch.setattr(shutil, "disk_usage", usage)
    monkeypatch.setattr("orbit.run.transport.READY_MARGIN_MB", 0)
    async with client("pipe") as guest:
        assert await guest.reserve(20) == 20
        # Half a MiB short of 10, so that the agent has its 20 MiB and less than a MiB more.
        assert reserve.stat().st_size == (10 << 20) - (1 << 19)
        assert await guest.reserve(26) == 26
        assert reserve.stat().st_size == (4 << 20) - (1 << 19)
        assert await guest.release_reserve(until_free=1 << 20) == 0
        assert await guest.release_reserve(until_free=27 << 20) == 1 << 19
        assert reserve.stat().st_size == 3 << 20
        assert await guest.release_reserve() == 3 << 20
        assert not reserve.exists()
