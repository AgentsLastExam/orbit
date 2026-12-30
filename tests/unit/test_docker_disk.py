"""A Sandbox's own disk under a rootful Docker daemon, against a scripted daemon: what it
refuses, and what it leaves behind."""

from __future__ import annotations

import asyncio
import csv
import json
import os
import subprocess
import sys
from itertools import pairwise
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from orbit.core.config import DockerProviderConfig
from orbit.core.errors import ProviderCapabilityError, ProviderStartError
from orbit.run.providers import storage
from orbit.run.providers.docker import disk

pytestmark = pytest.mark.unit

linux_shell = pytest.mark.skipif(sys.platform != "linux", reason="Linux disk helper")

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
        self.images: dict[str, str] = {}
        self.allocations: dict[str, str] = {}

    async def __call__(self, *args: str, timeout: float = 120) -> tuple[int, str, str]:
        self.calls.append(args)
        if args[:2] == ("info", "--format"):
            return 0, json.dumps(self.info), ""
        if args[:2] == ("volume", "create"):
            self.allocations.setdefault(
                args[-1],
                next(a.split("=", 1)[1] for a in args if a.startswith("orbit.disk-allocation=")),
            )
            self.images.setdefault(
                args[-1],
                next(
                    (a.split("=", 1)[1] for a in args if a.startswith(f"{disk.IMAGE_LABEL}=")), ""
                ),
            )
        if args[:2] == ("volume", "inspect"):
            rows = (
                f"/var/lib/docker/volumes/{v}/_data\t{self.images.get(v, '')}"
                f"\t{self.allocations.get(v, '')}\t{v.removeprefix(disk.DISK_PREFIX)}\n"
                for v in args[4:]
            )
            return 0, "".join(rows), ""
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
async def test_an_uninspected_rootful_disk_is_preserved(daemon: Daemon) -> None:
    """Docker can return an existing volume from create, including one a previous
    process left mounted. Removing it requires proof from the daemon-side helper."""
    daemon.stderr = "Unable to find image 'helper:1' locally"
    held = disk.Disk("e1-abc", CLASSIC, HELPER)
    await held.create()
    with pytest.raises(ProviderStartError, match="Unable to find image"):
        await held.remove()
    assert not any(call[:2] == ("volume", "rm") for call in daemon.calls)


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
    assert daemon.calls[-1][-4:] == (held.root, "loop", held.image, "orbit-v-1")
    assert not any(call[:2] == ("volume", "rm") for call in daemon.calls)


@linux_shell
@pytest.mark.parametrize(
    ("filesystem", "allowed"),
    [
        ("ext4", True),
        ("xfs", True),
        ("btrfs", True),
        ("nfs4", True),
        ("zfs", False),
        ("", False),
    ],
)
def test_a_disk_image_on_zfs_is_refused(tmp_path: Path, filesystem: str, allowed: bool) -> None:
    """The mount the image's file is on, as findmnt reads it in the daemon's namespace, where
    the daemon may bind the image from another filesystem; one findmnt cannot read is
    refused too."""
    image = tmp_path / "backing image"
    image.touch()
    alias = tmp_path / "disk.img"
    alias.symlink_to(image)
    result = subprocess.run(
        [
            "sh",
            "-c",
            """
resolved=$2 filesystem=$3
findmnt() { [ "$5" = "$resolved" ] && [ -n "$filesystem" ] && echo "$filesystem pool/docker"; }
"""
            + disk._CHECK_BACKING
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
        assert str(alias) in result.stderr and "disk_dir" in result.stderr
        assert (filesystem or "unknown") in result.stderr
    if filesystem == "zfs":
        assert "pool/docker" in result.stderr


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


@pytest.mark.asyncio
async def test_external_disks_and_retained_layers_use_their_original_daemon_paths(
    daemon: Daemon,
) -> None:
    # A new client can use another directory. The source snapshot and its eventual
    # cleanup must still find the first client's disk, even with a remote daemon.
    old_dir = '/data,1/"orbit" images'
    first = disk.Disk("e-old", CLASSIC, HELPER, disk_dir=old_dir)
    await first.create()
    assert PurePosixPath(first.image).parent == PurePosixPath(old_dir)
    legacy = disk.Disk("e-legacy", CLASSIC, HELPER)
    await legacy.create()
    assert legacy.image == f"{legacy.root}/disk.img"

    next_disk = disk.Disk("e-next", CLASSIC, HELPER, disk_dir="/data2")
    await next_disk.create()
    next_disk.reads(first.directory("old"), legacy.directory("legacy"))
    await next_disk.lay("orbit-e-next", 1024)
    call = daemon.calls[-1]
    binds = [next(csv.reader([value])) for flag, value in pairwise(call) if flag == "--mount"]
    assert {bind[1] for bind in binds} == {f"src={old_dir}", "src=/data2"}
    for held in [first, next_disk]:
        bind = next(b for b in binds if b[1] == f"src={PurePosixPath(held.image).parent}")
        file = PurePosixPath(held.image).name
        assert f"{bind[2].removeprefix('dst=')}/{file}" in call
    assert legacy.image in call

    reopened = disk.Disk("e-old", CLASSIC, HELPER, disk_dir="/another")
    assert await reopened.found() and reopened.image == first.image
    await reopened.remove()
    cleanup = next(call for call in reversed(daemon.calls) if call[0] == "run")
    assert f"src={old_dir}" in next(csv.reader([cleanup[cleanup.index("--mount") + 1]]))
    assert "/another" not in str(cleanup)


@pytest.mark.asyncio
async def test_a_reused_disk_name_cannot_claim_or_remove_another_external_image(
    daemon: Daemon,
) -> None:
    original = disk.Disk("e1", CLASSIC, HELPER, disk_dir="/one")
    await original.create()
    with pytest.raises(ProviderStartError, match="reused the name of disk volume"):
        await disk.Disk("e1", CLASSIC, HELPER, disk_dir="/two").create()
    daemon.images[original.volume] = f"/two/{PurePosixPath(original.image).name}"
    with pytest.raises(ProviderStartError, match="replaced the disk volume"):
        await original.remove()
    assert all(call[:2] != ("volume", "rm") for call in daemon.calls)


@pytest.mark.asyncio
async def test_external_image_capacity_is_reported_on_its_own_filesystem(daemon: Daemon) -> None:
    held = disk.Disk("e1", CLASSIC, HELPER, disk_dir="/local/images")
    await held.create()
    daemon.stderr, daemon.code = "8000\n", 28
    with pytest.raises(ProviderStartError) as raised:
        await held.lay("orbit-e1", 1024)
    assert str(raised.value) == str(storage.host_full("/local/images", 8000))


@pytest.mark.parametrize("value", ["relative", "~/images", "/local/../etc", "/local\nimages"])
def test_docker_disk_dir_is_an_absolute_path_on_the_daemon(value: str) -> None:
    with pytest.raises(ValueError, match="absolute directory on the Docker daemon"):
        DockerProviderConfig(disk_dir=value)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ProviderStartError("timed out"), asyncio.CancelledError()])
async def test_interrupted_disk_helper_is_stopped_by_its_own_name(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    async def interrupted(*args: str, timeout: float = 120) -> tuple[int, str, str]:
        if args[0] == "run":
            daemon.calls.append(args)
            raise error
        return await daemon(*args, timeout=timeout)

    monkeypatch.setattr(disk, "_docker", interrupted)
    with pytest.raises(type(error)):
        await disk.Disk("e1", CLASSIC, HELPER).remove()
    helper = next(call for call in daemon.calls if call[0] == "run")
    assert daemon.calls[-1] == ("rm", "-f", helper[helper.index("--name") + 1])
    assert not any(call[:2] == ("volume", "rm") for call in daemon.calls)


def _cleanup(root: Path, commands: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", "-c", commands + disk._UNMOUNT, "sh", str(root), "loop", str(root / "disk.img")],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=5,
    )


@linux_shell
@pytest.mark.parametrize(
    "state",
    ["busy", "delayed", "unmount_failed", "recycled", "orphaned", "wrong_mount", "io_error"],
)
def test_cleanup_checks_the_backing_file_after_unmount_and_on_retry(
    tmp_path: Path, state: str
) -> None:
    # Shell-level substitutes for mountinfo and loop ioctls. Nothing is mounted.
    (tmp_path / "disk.img").touch()
    (tmp_path / "loop").touch()
    commands = r"""
sleep() {
  # Simulate another process releasing the last reference after a second.
  echo "$1" >> delays
  if awk '{elapsed += $1} END {exit (elapsed < 1)}' delays; then touch expired; fi
}
findmnt() {
  for last do :; done
  if [ "$last" = / ]; then return 0; fi
  case "$last:$state" in */mnt:unmount_failed|*/mnt:wrong_mount) ;; *) return 1;; esac
  case "$*" in *FSROOT*) echo '7:4 / ext4';; esac
}
umount() { echo "umount $*" >> calls; return 1; }
losetup() {
  echo "losetup $*" >> calls
  if [ "$1" = "--detach" ]; then
    [ /proc/self/fd/7 -ef "$PWD/loop" ] && touch released
    return
  fi
  case "$state:$5" in
    unmount_failed:MAJ:MIN) echo '7:4';;
    wrong_mount:MAJ:MIN) echo '7:14';;
    orphaned:NAME) if [ ! -e released ]; then echo "$PWD/loop"; fi;;
    orphaned:NAME,AUTOCLEAR) echo "$PWD/loop 0";;
    busy:NAME) echo "$PWD/loop";;
    delayed:NAME) if [ ! -e expired ]; then echo "$PWD/loop"; fi;;
    busy:NAME,AUTOCLEAR|delayed:NAME,AUTOCLEAR) echo "$PWD/loop 1";;
    recycled:NAME)
      if [ ! -e checked ]; then touch checked; echo "$PWD/loop"; fi;;
    io_error:*) return 1;;
  esac
}
"""
    result = _cleanup(tmp_path, f"state={state}\n" + commands)
    assert (tmp_path / "retiring").exists()
    released = state in {"recycled", "orphaned", "delayed"}
    assert (tmp_path / "detached").exists() == released
    assert (result.returncode == 0) == released, result.stderr
    calls = (tmp_path / "calls").read_text()
    assert ("--detach" in calls) == (state == "orphaned")
    assert "umount -l" not in calls
    if state == "wrong_mount":
        assert "umount " not in calls
    assert (tmp_path / "disk.img").exists()
    if not released:
        assert (
            _cleanup(
                tmp_path, 'findmnt() { for path do :; done; [ "$path" = / ]; }; losetup() { :; }; '
            ).returncode
            == 0
        )
        assert (tmp_path / "detached").exists()


@linux_shell
@pytest.mark.parametrize("second", ["7:4", "7:8"])
def test_cleanup_accepts_only_identical_views_of_the_exported_layer(
    tmp_path: Path, second: str
) -> None:
    (tmp_path / "disk.img").touch()
    (tmp_path / "layer").write_text("/layer")
    commands = r"""
findmnt() {
  for target do :; done
  case "$target" in
    /) return 0 ;;
    /layer/merged) [ ! -e merged-gone ] ;;
    /layer)
      [ ! -e layer-gone ] || return 1
      printf '%s\n' '7:4 /layer ext4' "$second /layer ext4" ;;
    *) return 1 ;;
  esac
}
losetup() { if [ "$5" = MAJ:MIN ]; then echo 7:4; fi; }
umount() {
  case "$1" in
    /layer/merged) touch merged-gone ;;
    /layer) test -e merged-gone && touch layer-gone ;;
  esac
}
"""
    result = _cleanup(tmp_path, f"second={second}\n" + commands)
    assert (result.returncode == 0) == (second == "7:4"), result.stderr
    assert (tmp_path / "merged-gone").exists() == (second == "7:4")
    assert (tmp_path / "layer-gone").exists() == (second == "7:4")


@linux_shell
def test_unreadable_mount_table_preserves_the_disk(tmp_path: Path) -> None:
    (tmp_path / "disk.img").touch()
    result = _cleanup(tmp_path, "findmnt() { return 1; }; losetup() { touch inspected; }; ")
    assert result.returncode != 0 and "cannot read" in result.stderr
    assert not (tmp_path / "inspected").exists()
    assert not (tmp_path / "detached").exists()


@linux_shell
def test_cleanup_waits_for_an_active_helper(tmp_path: Path) -> None:
    """A helper that reopens or remounts the disk holds its lock for seconds: cleanup waits
    for it rather than failing the episode's teardown, and past its bound keeps the disk."""
    import fcntl
    import threading

    (tmp_path / "disk.img").touch()
    fd = os.open(tmp_path, os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_EX)
    threading.Timer(0.5, os.close, (fd,)).start()
    stubs = 'findmnt() { for path do :; done; [ "$path" = / ]; }; losetup() { :; }; '
    released = _cleanup(tmp_path, stubs)
    assert released.returncode == 0, released.stderr
    assert (tmp_path / "detached").exists()

    held = tmp_path / "held"
    held.mkdir()
    (held / "disk.img").touch()
    result = _cleanup(held, 'flock() { echo "$*" > waited; return 1; }; ')
    assert (held / "waited").read_text().split() == ["-w", "30", "9"]
    assert result.returncode != 0 and "active disk helper" in result.stderr
    assert not (held / "retiring").exists()


@linux_shell
@pytest.mark.parametrize("direct", [True, False])
def test_loop_is_configured_before_mount_and_armed_to_autoclear(
    tmp_path: Path, direct: bool
) -> None:
    # The two real open file descriptors point at ordinary test files.
    (tmp_path / "control").touch()
    (tmp_path / "loop").touch()
    commands = r"""
mountpoint() { return 32; }
losetup() {
  echo "$*" >> calls
  case "$1" in
    --find) echo "$PWD/loop";;
    --detach) [ /proc/self/fd/7 -ef "$PWD/loop" ];;
    --list) case "$5" in NAME) echo "$PWD/loop";; *) echo "$PWD/loop $dio 1 0 0 0";; esac;;
  esac
}
mount() { echo "mount $*" >> calls; }
"""
    result = subprocess.run(
        [
            "sh",
            "-c",
            f"set -eu\ndio={int(direct)}\n"
            + commands
            + disk._LOOP_DISK.replace("/dev/loop-control", "control")
            + "mount_disk image mnt",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert (result.returncode == 0) == direct, result.stderr
    calls = (tmp_path / "calls").read_text().splitlines()
    assert calls[0] == "--find --show --nooverlap --direct-io=on image"
    assert f"--detach {tmp_path}/loop" in calls
    assert any(line.startswith("mount ") for line in calls) == direct
    if direct:
        assert calls[-1] == f"mount -t ext4 -o discard {tmp_path}/loop mnt"


@pytest.mark.asyncio
async def test_a_default_volume_name_collision_preserves_the_old_unlabeled_allocation(
    daemon: Daemon,
) -> None:
    volume = disk.Disk("legacy", CLASSIC, HELPER)
    # Volumes predating allocation IDs have the owner label only.
    daemon.allocations[volume.volume] = ""
    with pytest.raises(ProviderStartError, match="reused the name of disk volume"):
        await volume.create()
    assert not daemon.helpers()
    assert all(call[:2] != ("volume", "rm") for call in daemon.calls)


@pytest.mark.asyncio
async def test_external_disk_keeps_the_reserve_for_docker_itself(daemon: Daemon) -> None:
    held = disk.Disk("e1", CLASSIC, HELPER, disk_dir="/local/images")
    await held.create()
    daemon.stderr, daemon.code = "99\n", 27
    with pytest.raises(ProviderStartError) as raised:
        await held.lay("orbit-e1", 1024)
    assert str(raised.value) == str(storage.host_full(CLASSIC.root, 99))


@linux_shell
def test_a_private_restore_must_leave_the_host_reserve(tmp_path: Path) -> None:
    script = "df() { echo 12000; }\n" + disk._LAY
    image = tmp_path / "disk.img"
    result = subprocess.run(
        [
            "sh",
            "-c",
            script,
            "sh",
            str(tmp_path),
            "4096",
            "32",
            "10240",
            "",
            "",
            "",
            "",
            "",
            "0",
            "ptq",
            "",
            str(image),
            "2048",
        ],
        text=True,
        capture_output=True,
    )
    assert result.returncode == 1
    assert "cannot restore 2048 MiB" in result.stderr
    assert "only 12000 MiB free including the 10240 MiB reserve" in result.stderr
    assert not image.exists()


@linux_shell
@pytest.mark.parametrize(
    ("restoring", "headroom", "allowed"),
    [(False, 4, False), (True, 2, False), (True, 4, True)],
)
def test_host_space_counts_the_blocks_of_copied_files_once(
    tmp_path: Path, restoring: bool, headroom: int, allowed: bool
) -> None:
    """The seed takes six MiB. After replacing it, the volume and root together
    take a little over three MiB, including a hard link and a large sparse file.
    """
    layer = tmp_path / "layer"
    layer.mkdir()
    (layer / "lower").write_text("base")
    seed = tmp_path / "image" / "srv"
    seed.mkdir(parents=True)
    (seed / "seed").write_bytes(os.urandom(6 << 20))
    held = ["volume", "", "/srv"]
    if restoring:
        for name in ("upper", "saved volume"):
            directory = tmp_path / name
            directory.mkdir()
            (directory / "data").write_bytes(os.urandom(1664 << 10))
        volume = tmp_path / "saved volume"
        (volume / "link").hardlink_to(volume / "data")
        with (volume / "sparse").open("wb") as sparse:
            sparse.truncate(1 << 30)
        held = ["", str(tmp_path / "upper"), "", "volume", str(volume), "/srv"]

    # Stop just before allocating a disk. Both the image and the copy sources
    # above are real directories, so the helper measures their actual blocks.
    script = (
        """
df() { echo "$available_mb"; }
mount() { :; }
ptq() { echo admitted; exit 0; }
"""
        + disk._LAY
    )
    result = subprocess.run(
        [
            "sh", "-c", script, "sh", str(tmp_path), "4096", "32", "10240",
            str(layer), "", "", "", "", "0", "ptq", "", str(tmp_path / "disk.img"),
            "2" if restoring else "0", *held,
        ],
        env={**os.environ, "available_mb": str(10240 + headroom)},
        capture_output=True,
        text=True,
        timeout=5,
    )  # fmt: skip
    if allowed:
        assert result.returncode == 0 and result.stdout.strip() == "admitted", result.stderr
    else:
        assert result.returncode == 1 and "cannot restore" in result.stderr
        assert not (tmp_path / "mnt").exists()


@linux_shell
@pytest.mark.parametrize("problem", ["filesystem", "replaced_external"])
def test_checks_all_snapshot_sources_before_mounting_any(tmp_path: Path, problem: str) -> None:
    own = tmp_path / "new sandbox"
    own.mkdir()
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / "disk.img").touch()
    control = tmp_path / "control"
    control.mkdir()
    external = tmp_path / "external.img"
    external.touch()
    (control / "image-id").write_text(f"previous-filesystem {external.stat().st_ino}\n")
    # Neither probe has a mount command available to it. Reaching mount_disk would report
    # a different error. The first source is a legitimate old, in-volume disk.
    script = (
        """
findmnt() {
  case "$2" in UUID) echo current-filesystem; return;; esac
  if [ "$5" = "$external" ] && [ "$problem" = filesystem ]; then
    echo 'zfs pool/subvolume'; else echo 'ext4 /dev/physical'; fi
}
mount() { echo 'unexpected mount' >&2; exit 1; }
losetup() { echo 'unexpected loop' >&2; exit 1; }
"""
        + disk._LAY
    )
    result = subprocess.run(
        [
            "sh",
            "-c",
            script,
            "sh",
            str(own),
            "64",
            "4",
            "1",
            "",
            "",
            "",
            "",
            "",
            "2",
            "loop",
            "",
            str(own / "disk.img"),
            "0",
            str(legacy),
            str(legacy / "disk.img"),
            str(control),
            str(external),
        ],
        env={**os.environ, "external": str(external), "problem": problem},
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode != 0
    assert ("pool/subvolume" if problem == "filesystem" else "unowned external") in result.stderr
    assert str(external) in result.stderr
    assert not list(own.iterdir())


@pytest.mark.asyncio
async def test_retained_disk_diagnostic_names_its_original_external_image(
    daemon: Daemon,
) -> None:
    first = disk.Disk("e1", CLASSIC, HELPER, disk_dir="/old disks")
    await first.create()
    retained = disk.Disk("e1", CLASSIC, HELPER, disk_dir="/new disks")
    assert await retained.found()
    filename = Path(first.image).name
    daemon.code, daemon.stderr = 65, f"Unsafe backing: /orbit-disk-images/{filename}/{filename}"
    with pytest.raises(ProviderCapabilityError, match="/old disks") as error:
        await retained.reopen()
    assert str(error.value) == f"Unsafe backing: {first.image}"
    assert "/new disks" not in str(daemon.calls[-1])


@linux_shell
@pytest.mark.parametrize("missing", [True, False])
def test_cleanup_keeps_the_control_volume_if_the_external_image_disappears_or_is_replaced(
    tmp_path: Path, missing: bool
) -> None:
    root = tmp_path / "control"
    root.mkdir()
    external = tmp_path / "external.img"
    if not missing:
        external.touch()
    (root / "image-id").write_text("old-filesystem 1\n")
    commands = """
findmnt() {
  if [ "$2" = UUID ]; then echo replacement-filesystem; return; fi
  for path do :; done
  [ "$path" = / ]
}
losetup() { touch touched-loop; return 1; }
"""
    checked = subprocess.run(
        ["sh", "-c", commands + disk._UNMOUNT, "sh", str(root), "loop", str(external)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert checked.returncode != 0 and str(external) in checked.stderr
    assert not (root / "detached").exists() and not (tmp_path / "touched-loop").exists()
    assert external.exists() != missing


@linux_shell
def test_an_external_image_a_killed_helper_left_unrecorded_is_removed(tmp_path: Path) -> None:
    """A helper killed between creating an external image and recording its identity leaves
    the file empty and no record: cleanup removes it rather than refusing it for ever."""
    root = tmp_path / "control"
    root.mkdir()
    external = tmp_path / "external.img"
    external.touch()
    commands = """
findmnt() { for path do :; done; [ "$path" = / ]; }
losetup() { :; }
"""
    result = subprocess.run(
        ["sh", "-c", commands + disk._UNMOUNT, "sh", str(root), "loop", str(external)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0, result.stderr
    assert (root / "detached").exists() and not external.exists()
    # One that holds data was laid, and so recorded: without its record it is not Orbit's.
    external.write_text("data")
    (root / "detached").unlink()
    refused = subprocess.run(
        ["sh", "-c", commands + disk._UNMOUNT, "sh", str(root), "loop", str(external)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert refused.returncode != 0 and external.exists()
