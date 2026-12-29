"""What Providers share in sizing a Sandbox's disk and in keeping a Host's disk free."""

from __future__ import annotations

import shutil
from collections import namedtuple
from pathlib import Path

import pytest

from orbit.core.errors import ProviderStartError
from orbit.run.guestd.protocol import RESERVE_MB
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
    with pytest.raises(ProviderStartError, match=r"node 1 requires 1025 MiB.*storage_mb is 1024"):
        storage.room_mb(1024, 1025, rank=1)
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
