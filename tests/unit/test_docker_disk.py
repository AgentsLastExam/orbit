"""A Sandbox's own disk under a rootful Docker daemon, against a scripted daemon: what it
refuses, and what it leaves behind."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from orbit.core.errors import ProviderCapabilityError, ProviderStartError
from orbit.run.providers import storage
from orbit.run.providers.docker import disk

pytestmark = pytest.mark.unit

HELPER = "helper:1"
CLASSIC = disk.Store(root="/var/lib/docker", layers="/var/lib/docker")


class Daemon:
    """Records each ``docker`` call and answers it as a rootful daemon would; each helper
    fails with ``stderr`` and ``code`` once they are set."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.info: dict[str, Any] = {}
        self.stderr = ""
        self.code = 1

    async def __call__(self, *args: str, timeout: float = 120) -> tuple[int, str, str]:
        self.calls.append(args)
        if args[:2] == ("info", "--format"):
            return 0, json.dumps(self.info), ""
        if args[:2] == ("volume", "inspect"):
            return 0, f"/var/lib/docker/volumes/{args[-1]}/_data\n", ""
        if args[:2] == ("container", "inspect"):
            return 0, json.dumps({"UpperDir": "/var/lib/docker/overlay2/l1/diff"}), ""
        if args[0] == "run" and self.stderr:
            return self.code, "", self.stderr
        if args[0] == "run":
            return 0, "17000 16500 cgroup=/\n", ""
        return 0, "", ""

    def helpers(self) -> list[str]:
        """The script of each helper run, in order."""
        return [call[call.index("-c") + 1] for call in self.calls if call[0] == "run"]


@pytest.fixture
def daemon(monkeypatch: pytest.MonkeyPatch) -> Daemon:
    scripted = Daemon()
    monkeypatch.setattr(disk, "_docker", scripted)
    return scripted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("driver", "status"),
    [
        ("zfs", []),
        ("btrfs", []),
        ("vfs", []),
        ("fuse-overlayfs", []),
        ("native", [["driver-type", "io.containerd.snapshotter.v1"]]),
    ],
)
async def test_a_daemon_whose_containers_have_no_layer_to_lay_a_disk_over_is_refused(
    daemon: Daemon, driver: str, status: list[list[str]]
) -> None:
    daemon.info = {"DockerRootDir": "/var/lib/docker", "Driver": driver, "DriverStatus": status}
    with pytest.raises(ProviderCapabilityError, match=f"with {driver}, which gives"):
        await disk.store(HELPER)


@pytest.mark.asyncio
async def test_a_rootless_daemon_with_its_containerd_store_gives_no_disk(daemon: Daemon) -> None:
    """Its snapshotter is reachable only in rootlesskit's namespaces."""
    daemon.info = {
        "DockerRootDir": "/home/u/.local/share/docker",
        "Driver": "overlayfs",
        "DriverStatus": [["driver-type", "io.containerd.snapshotter.v1"]],
    }
    with pytest.raises(ProviderCapabilityError, match="only with the overlay2 driver"):
        await disk.store(HELPER, rootless=True)


@pytest.mark.asyncio
async def test_a_host_short_of_the_room_it_keeps_refuses_the_sandbox(daemon: Daemon) -> None:
    """The helper finds the Host's filesystem below what Orbit keeps free there: the Sandbox
    does not start, and says so as every Provider does."""
    daemon.stderr, daemon.code = "9000\n", 28
    held = disk.Disk("e1-abc", CLASSIC, HELPER)
    await held.create()
    with pytest.raises(ProviderStartError) as raised:
        await held.lay("orbit-e1-abc", 1024)
    assert str(raised.value) == str(storage.host_full("/var/lib/docker", "9000"))


@pytest.mark.asyncio
async def test_a_disk_already_gone_is_left_alone(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def gone(*args: str, timeout: float = 120) -> tuple[int, str, str]:
        daemon.calls.append(args)
        return 1, "", "Error response from daemon: get orbit-disk-e1-abc: no such volume"

    monkeypatch.setattr(disk, "_docker", gone)
    await disk.Disk("e1-abc", CLASSIC, HELPER).remove()
    assert [call[:2] for call in daemon.calls] == [("volume", "inspect")]


@pytest.mark.asyncio
async def test_a_disk_never_laid_is_removed_without_its_helper(daemon: Daemon) -> None:
    """A Sandbox that failed before its disk was laid leaves no volume, even where the helper
    cannot run, as when its image is missing: nothing of it can be mounted."""
    daemon.stderr = "Unable to find image 'helper:1' locally"
    held = disk.Disk("e1-abc", CLASSIC, HELPER)
    await held.create()
    await held.remove()
    assert not daemon.helpers()
    assert daemon.calls[-1][:2] == ("volume", "rm")


@pytest.mark.asyncio
async def test_a_disk_that_may_be_mounted_is_unmounted_before_its_volume_goes(
    daemon: Daemon,
) -> None:
    """One laid here, or found by another run: the helper unmounts it, from its layer too,
    before Docker removes its volume, which would otherwise delete the files of the filesystem
    mounted in it; where the helper fails, the volume stays."""
    held = disk.Disk("e1-abc", CLASSIC, HELPER)
    await held.create()
    await held.lay("orbit-e1-abc", 1024)
    await held.remove()
    assert "umount" in daemon.helpers()[-1]
    assert daemon.calls[-1][:2] == ("volume", "rm")
    found = disk.Disk("e1-abc", CLASSIC, HELPER)
    assert await found.found()
    daemon.stderr = "the helper failed"
    with pytest.raises(ProviderStartError, match="the helper failed"):
        await found.remove()
    assert daemon.calls[-1][0] == "run"


@pytest.mark.asyncio
async def test_a_disk_a_snapshot_keeps_a_layer_of_stays_holding_that_alone(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While a volume of it is a snapshot's layer, its helper deletes all else it holds and
    its volume stays."""
    replied = daemon.__call__

    async def kept(*args: str, timeout: float = 120) -> tuple[int, str, str]:
        if args[:2] == ("volume", "ls"):
            daemon.calls.append(args)
            return 0, "orbit-v-1\norbit-v-2\n", ""
        if args[:2] == ("volume", "inspect") and "device" in args[3]:
            # The first binds a directory of the disk; the second is on the Host's own.
            daemon.calls.append(args)
            root = "/var/lib/docker/volumes/orbit-disk-e1-abc/_data"
            return 0, f"orbit-v-1 {root}/mnt/volumes/orbit-v-1\norbit-v-2 \n", ""
        return await replied(*args, timeout=timeout)

    monkeypatch.setattr(disk, "_docker", kept)
    held = disk.Disk("e1-abc", CLASSIC, HELPER)
    assert await held.found()
    await held.remove()
    assert daemon.calls[-1][-3:] == (held.root, "loop", "orbit-v-1")
    assert not any(call[:2] == ("volume", "rm") for call in daemon.calls)


@pytest.mark.parametrize(
    ("filesystem", "topology", "allowed"),
    [
        ("ext4", "physical", True),
        ("xfs", "partition", True),
        ("xfs", "dm-md", True),
        ("ext4", "loop", False),
        ("ext4", "dm-loop-partition", False),
        ("ext4", "unknown-virtual", False),
        ("xfs", "unknown-device", False),
        ("xfs", "empty-md", False),
        ("zfs", "physical", False),
        ("btrfs", "physical", False),
        ("nfs4", "physical", False),
        ("overlay", "physical", False),
        ("tmpfs", "physical", False),
    ],
)
def test_actual_filesystem_and_every_backing_device_must_qualify(
    tmp_path: Path, filesystem: str, topology: str, allowed: bool
) -> None:
    """Synthetic sysfs and mount information: a real disk partition, MD over two leaves
    behind LVM, or a virtual device. The daemon may bind the image from another filesystem."""
    sys = tmp_path / "sys"
    disks = sys / "dev/block"
    disks.mkdir(parents=True)
    drive = sys / "devices/pci/nvme0n1"
    (drive / "device").mkdir(parents=True)
    partition = drive / "p1"
    partition.mkdir()
    (partition / "partition").touch()
    virtual = sys / "devices/virtual/block"
    loop = virtual / "loop0"
    (loop / "loop").mkdir(parents=True)
    loop_part = loop / "loop0p1"
    loop_part.mkdir()
    (loop_part / "partition").touch()
    raid = virtual / "md0"
    (raid / "md").mkdir(parents=True)
    (raid / "slaves").mkdir()
    if topology != "empty-md":
        (raid / "slaves/sda1").symlink_to(partition)
        (raid / "slaves/sdb").symlink_to(loop_part if topology == "dm-loop-partition" else drive)
    dm = virtual / "dm-0"
    (dm / "dm").mkdir(parents=True)
    (dm / "slaves").mkdir()
    (dm / "slaves/md0").symlink_to(raid)
    unknown = virtual / "zd0"
    unknown.mkdir()
    devices = {
        "physical": drive,
        "partition": partition,
        "loop": loop,
        "empty-md": raid,
        "dm-md": dm,
        "dm-loop-partition": dm,
        "unknown-virtual": unknown,
        "unknown-device": disks / "absent",
    }
    (disks / "8:1").symlink_to(devices[topology])
    image = tmp_path / "backing image"
    image.touch()
    alias = tmp_path / "disk.img"
    alias.symlink_to(image)
    probe = disk._CHECK_BACKING.replace("/sys/dev/block", str(disks))
    result = subprocess.run(
        [
            "sh",
            "-c",
            """
resolved=$2 filesystem=$3
findmnt() { [ "$5" = "$resolved" ] && echo "$filesystem 8:1"; }
"""
            + probe
            + 'check_disk_image "$1"',
            "sh",
            str(alias),
            str(image),
            filesystem,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == (0 if allowed else 65), result.stderr
    if not allowed:
        assert (
            str(alias) in result.stderr
            and filesystem in result.stderr
            and "disk_dir" in result.stderr
        )


@pytest.mark.asyncio
async def test_preflight_probes_the_daemon_before_allocating_anything(daemon: Daemon) -> None:
    daemon.code, daemon.stderr = (
        65,
        "Unsafe Docker loop disk backing at /remote/volumes (filesystem zfs)",
    )
    store = disk.Store(root="/remote", layers="/remote")
    with pytest.raises(ProviderCapabilityError, match=r"/remote/volumes .*zfs"):
        await disk.Disk("preflight", store, HELPER).preflight()
    (probe,) = daemon.calls
    assert probe[:2] == ("run", "--rm")
    assert (
        probe[probe.index("--mount") + 1]
        == "type=bind,src=/remote/volumes,dst=/orbit-backing,readonly"
    )
    assert "--privileged" not in probe
