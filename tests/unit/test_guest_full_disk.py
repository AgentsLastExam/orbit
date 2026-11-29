"""A guest operation that finds the Sandbox's disk full says so, rather than that the guest
stopped answering."""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest
from tests.unit.test_guest_uploads import client

from orbit.core.errors import GuestUnreachableError, StorageExhaustedError
from orbit.run.guestd.main import _os_failure
from orbit.run.guestd.protocol import ERR_INTERNAL, ERR_NO_SPACE, ERR_PERMISSION

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["pipe", "tcp"])
async def test_a_write_to_a_full_disk_is_storage_exhausted(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every file it writes is ``/dev/full``, which fails a write with ENOSPC as a full disk
    does."""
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
