"""What Providers share in sizing a Sandbox's disk and in keeping a Host's disk free."""

from __future__ import annotations

import shutil
from collections import namedtuple
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from orbit.core.errors import ProviderStartError
from orbit.run.guestd.protocol import READY_MARGIN_MB, RESERVE_MB
from orbit.run.providers import storage

pytestmark = pytest.mark.unit

_Usage = namedtuple("_Usage", "total used free")


def test_a_host_short_of_its_reserve_refuses_a_new_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    free = [storage.HOST_RESERVE_MB << 20]
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: _Usage(0, 0, free[0]))
    storage.check_host_room(tmp_path)
    free[0] -= 1 << 20
    with pytest.raises(ProviderStartError, match=f"has {storage.HOST_RESERVE_MB - 1} MB free"):
        storage.check_host_room(tmp_path)


def test_a_disk_holds_its_image_its_room_the_reserve_and_their_metadata() -> None:
    assert storage.disk_mb(0, 0) == RESERVE_MB + RESERVE_MB // 32 + storage.MARGIN_MB
    written = 16384 + RESERVE_MB
    assert storage.disk_mb(6611, 16384) == 6611 + written + written // 32 + storage.MARGIN_MB


def test_snapshot_must_fit_the_requested_disk() -> None:
    assert storage.room_mb(1024, 512) == 512
    assert storage.room_mb(1024, 1024) == 0
    assert storage.room_mb(1024, 1025) + READY_MARGIN_MB == READY_MARGIN_MB - 1
    assert storage.room_mb(1024, 1024 + READY_MARGIN_MB) + READY_MARGIN_MB == 0
    with pytest.raises(ProviderStartError, match=r"node 1 requires 1200 MiB.*storage_mb is 1024"):
        storage.room_mb(1024, 1200, rank=1)
    with pytest.raises(ProviderStartError, match="invalid snapshot storage"):
        storage.room_mb(1024, -1)


def test_a_disk_without_a_block_map_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tmpfs answers no FIEMAP: ptq on it could lose what gVisor reserved."""
    import errno
    import fcntl

    calls: list[int] = []

    def answering(_fd: int, request: int, _arg: object) -> int:
        calls.append(request)
        return 0

    monkeypatch.setattr(fcntl, "ioctl", answering)
    storage.check_block_map(tmp_path, "node_local_dir")
    assert calls

    def refusing(_fd: int, _request: int, _arg: object) -> int:
        raise OSError(errno.EOPNOTSUPP, "Operation not supported")

    monkeypatch.setattr(fcntl, "ioctl", refusing)
    with pytest.raises(
        ProviderStartError, match=r"without a block map .*move it with node_local_dir"
    ):
        storage.check_block_map(tmp_path, "node_local_dir")


@pytest.mark.asyncio
async def test_overlay_space_tracks_live_bytes_across_restores() -> None:
    disk = AsyncMock()
    disk.reserve.side_effect = lambda room: room
    baseline = 20 << 20
    disk.disk_usage.side_effect = [
        (0, baseline + written, 2048 << 20)
        for written in (0, 500 << 20, 500 << 20, 100 << 20, 0, -1, (1100 << 20) + 1)
    ]
    original, free = await storage.reserve_overlay(disk, 1024, None)
    assert (original, free) == (baseline, 1024)
    for remaining in (524, 524, 924, 1024, 1024):
        assert await storage.reserve_overlay(disk, 1024, original) == (baseline, remaining)
    # Extra boot writes may consume the last of the margin on a full disk.
    assert await storage.reserve_overlay(disk, 1024, original) == (baseline, -READY_MARGIN_MB)


def test_a_full_disk_can_reopen_at_its_original_size_without_another_margin() -> None:
    written = storage.charge_mb(256, 256 + READY_MARGIN_MB + 10)
    assert storage.room_mb(256, written) + READY_MARGIN_MB == 0
    with pytest.raises(ProviderStartError, match="requires"):
        storage.room_mb(255, written)


@pytest.mark.asyncio
async def test_overlay_must_leave_the_guest_reserve_available() -> None:
    disk = AsyncMock()
    disk.disk_usage.return_value = (0, 0, (1024 + RESERVE_MB - 1) << 20)
    with pytest.raises(ProviderStartError, match=r"node 0's disk.*short of"):
        await storage.reserve_overlay(disk, 1024, None, rank=0)
    disk.reserve.assert_not_called()
