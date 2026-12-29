"""A Docker Sandbox on a disk of its own, as ``DockerProvider.create`` makes it under a rootful
daemon, against scripted daemons: the disk goes on every failure, with its Sandbox and by its
handle whatever became of its container; and a Sandbox booted from a snapshot."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tests.unit.test_docker_gpu import DIGEST, Daemon, _nothing, _ran, _request, _starts

from orbit.core.errors import ProviderCapabilityError, ProviderStartError
from orbit.core.sandbox import ResolvedImage, ResourceAllocation
from orbit.core.taskspec import NetworkMode, Resources
from orbit.run.providers import storage
from orbit.run.providers.docker import disk, rootless
from orbit.run.providers.docker.provider import (
    PREPARED_LABEL,
    WRITTEN_LABEL,
    DockerProvider,
    _Session,
)

pytestmark = pytest.mark.unit

#: The Provider's own ``_store`` and ``_disk``, which the suite's fixture stands in for.
_STORE = DockerProvider._store
_DISK = DockerProvider._disk

STORE = disk.Store(root="/var/lib/docker", layers="/var/lib/docker")
LAYER = "/var/lib/docker/overlay2/l1"


class Disks:
    """A rootful daemon's disks, as disk.py's helper makes them: a filesystem of ``size`` MiB
    with ``avail`` free once laid; laying one fails with ``failure`` once it is set."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.volumes: set[str] = set()
        self.allocations: dict[str, str] = {}
        self.size = self.avail = 0
        self.failure = ""

    def helpers(self) -> list[str]:
        """The script of each helper run, in order."""
        return [call[call.index("-c") + 1] for call in self.calls if call[0] == "run"]

    async def __call__(self, *args: str, timeout: float = 120) -> tuple[int, str, str]:
        self.calls.append(args)
        if args[:2] == ("volume", "create"):
            self.volumes.add(args[-1])
            self.allocations[args[-1]] = next(
                a.split("=", 1)[1] for a in args if a.startswith("orbit.disk-allocation=")
            )
            return 0, args[-1] + "\n", ""
        if args[:2] == ("volume", "inspect"):
            if args[-1] not in self.volumes:
                return 1, "", f"Error response from daemon: get {args[-1]}: no such volume"
            name = args[-1]
            owner = name.removeprefix(disk.DISK_PREFIX)
            allocation = self.allocations.get(name, "")
            location = f"/var/lib/docker/volumes/{name}/_data\t\t{allocation}\t{owner}\n"
            return 0, location, ""
        if args[:2] == ("volume", "rm"):
            self.volumes.discard(args[-1])
            return 0, "", ""
        if args[:2] == ("container", "inspect"):
            return 0, json.dumps({"UpperDir": f"{LAYER}/diff"}), ""
        if args[0] == "run" and "mount --bind" in args[args.index("-c") + 1]:
            if self.failure:
                return 1, "", self.failure
            base = int(args[args.index("-c") + 4])
            self.size, self.avail = base, base - 100
            return 0, f"{self.size} {self.avail} cgroup=/\n", ""
        return 0, "", ""


@pytest.fixture
def disks(monkeypatch: pytest.MonkeyPatch) -> Disks:
    """A rootful daemon with the classic overlay2 driver, whose Sandboxes get disks."""
    scripted = Disks()

    async def store(_provider: DockerProvider) -> disk.Store:
        return STORE

    async def rootful(_provider: DockerProvider) -> bool:
        return False

    async def no_volumes(_image: str) -> tuple[str, ...]:
        return ()

    monkeypatch.setattr(disk, "_docker", scripted)
    monkeypatch.setattr(DockerProvider, "_store", store)
    monkeypatch.setattr(DockerProvider, "_disk", _DISK)
    monkeypatch.setattr(DockerProvider, "_rootless", rootful)
    monkeypatch.setattr("orbit.run.providers.docker.provider._declared_volumes", no_volumes)
    return scripted


def _guest(monkeypatch: pytest.MonkeyPatch, disks: Disks, *, short_mb: int = 0, shown: int = 0):
    """Sandboxes whose guestd sees their root as the disk, ``short_mb`` less free than it
    has, or, given ``shown``, a root of that many MiB."""
    _starts(monkeypatch, "runc")

    async def usage(_path: str) -> tuple[int, int, int]:
        free = max(disks.avail - short_mb, 0)
        return (shown or disks.size) << 20, (disks.size - free) << 20, free << 20

    async def reserve(free_mb: int) -> int:
        return free_mb

    async def release_reserve(**_: object) -> int:
        return 0

    async def connect(_provider: DockerProvider, container: str, *_: object) -> _Session:
        session = _Session([], container, 1024)
        session.client = SimpleNamespace(  # type: ignore[assignment]
            close=_nothing, exec=_ran, disk_usage=usage, reserve=reserve,
            release_reserve=release_reserve,
        )  # fmt: skip
        return session

    monkeypatch.setattr(DockerProvider, "_connect", connect)


@pytest.mark.asyncio
async def test_destroying_a_sandbox_unmounts_and_removes_its_disk(
    monkeypatch: pytest.MonkeyPatch, disks: Disks
) -> None:
    Daemon(monkeypatch, starts=True)
    _guest(monkeypatch, disks)
    sandbox = await DockerProvider().create(_request(Resources(storage_mb=4096)))
    assert sandbox.allocation.storage_mb == 4096
    assert sandbox.disk is not None and sandbox.disk.volume in disks.volumes
    # The helper that lays the disk checks its backing: no probe of its own per Sandbox.
    assert not any("--read-only" in call for call in disks.calls)
    await sandbox.destroy()
    assert not disks.volumes
    assert "umount" in disks.helpers()[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fails", "raised"),
    [
        ("lay", "the helper failed"),
        ("start", "OCI runtime create failed"),
        ("shown", "not its disk's"),
        ("short", "short of"),
    ],
)
async def test_a_sandbox_that_does_not_start_leaves_no_disk(
    monkeypatch: pytest.MonkeyPatch, disks: Disks, fails: str, raised: str
) -> None:
    """Where the disk cannot be laid, the container does not start, the Sandbox's root is not
    its disk (the daemon did not see the disk) or the disk has less free than its room at
    ready: the container and the disk go."""
    daemon = Daemon(monkeypatch, starts=True)
    _guest(
        monkeypatch,
        disks,
        short_mb=2000 if fails == "short" else 0,
        shown=100_000 if fails == "shown" else 0,
    )
    if fails == "lay":
        disks.failure = "the helper failed"
    replied = daemon.docker

    async def refused(*argv: str, **kwargs: Any) -> tuple[int, str, str]:
        if argv[0] == "start" and fails == "start":
            daemon.calls.append(argv)
            return 1, "", "OCI runtime create failed"
        return await replied(*argv, **kwargs)

    monkeypatch.setattr("orbit.run.providers.docker.provider._docker", refused)
    with pytest.raises(ProviderStartError, match=raised):
        await DockerProvider().create(_request(Resources(storage_mb=4096)))
    assert any(call[:2] == ("rm", "-f") for call in daemon.calls)
    assert not disks.volumes
    assert "umount" in disks.helpers()[-1]


@pytest.mark.asyncio
async def test_a_disk_whose_container_is_gone_is_removed_by_its_handle(
    monkeypatch: pytest.MonkeyPatch, disks: Disks
) -> None:
    """A container removed without Orbit leaves its disk mounted and its network: destroying
    the Sandbox by its handle removes both, kept or not."""
    disks.volumes.add("orbit-disk-e7-abc123")
    calls: list[tuple[str, ...]] = []

    async def gone(*argv: str, **_: object) -> tuple[int, str, str]:
        calls.append(argv)
        if argv[0] == "inspect":
            return 1, "", "Error: No such object: orbit-e7-abc123"
        return 0, "", ""

    monkeypatch.setattr("orbit.run.providers.docker.provider._docker", gone)
    provider = DockerProvider()
    await provider.destroy_retained("docker:orbit-e7-abc123")
    assert not disks.volumes
    assert "umount" in disks.helpers()[-1]
    assert ("network", "rm", "orbit-net-e7-abc123") in calls
    with pytest.raises(ProviderStartError, match="does not exist"):
        await provider.destroy_retained("docker:orbit-e7-abc123")
    await provider.discard("docker:orbit-e7-abc123")  # gone: nothing to do


@pytest.mark.asyncio
async def test_any_leaf_of_a_rootless_daemon_removes_a_gvisor_sandboxs_disk_by_its_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``orbit sandbox destroy`` names a runc leaf, which a rootless daemon refuses to start a
    Sandbox: it still removes the disk a held gVisor Sandbox's container left."""
    scripted = Disks()
    scripted.volumes.add("orbit-disk-e7-abc123")
    removed: list[str] = []

    async def unprivileged(_provider: DockerProvider) -> bool:
        return True

    async def gone(*argv: str, **_: object) -> tuple[int, str, str]:
        if argv[0] == "inspect":
            return 1, "", "Error: No such object: orbit-e7-abc123"
        if argv[:2] == ("volume", "inspect"):
            return 0, argv[-1] + "\n", ""
        if argv[:2] == ("info", "--format"):
            return 0, json.dumps({"runsc": {"path": "/opt/gvisor/runsc"}}), ""
        return 0, "unix:///run/user/1000/docker.sock\n", ""  # docker context inspect

    async def found(_helper: str, *, rootless: bool = False) -> disk.Store:
        assert rootless
        return disk.Store(root="/home/u/docker")

    async def remove(self: disk.FuseDisk) -> None:
        removed.append(self.volume)

    monkeypatch.setattr("orbit.run.providers.docker.provider._docker", gone)
    monkeypatch.setattr(disk, "_docker", scripted)
    monkeypatch.setattr(disk, "store", found)
    monkeypatch.setattr(rootless, "answering", lambda _endpoint: 4242)
    monkeypatch.setattr(disk.FuseDisk, "remove", remove)
    monkeypatch.setattr(DockerProvider, "_rootless", unprivileged)
    monkeypatch.setattr(DockerProvider, "_store", _STORE)
    monkeypatch.setattr(DockerProvider, "_disk", _DISK)
    monkeypatch.setattr("orbit.run.providers.docker.provider.check_block_map", lambda *_: None)
    await DockerProvider().destroy_retained("docker:orbit-e7-abc123")
    assert removed == ["orbit-disk-e7-abc123"]


@pytest.mark.asyncio
async def test_a_sandbox_from_a_snapshot_has_its_tasks_storage_less_what_the_snapshot_holds(
    monkeypatch: pytest.MonkeyPatch, disks: Disks
) -> None:
    """Charge the restored blocks even if the old disk held a different amount."""
    Daemon(monkeypatch, starts=True)
    _guest(monkeypatch, disks)

    async def record(_handle: str) -> tuple[dict[str, str], str]:
        return {
            PREPARED_LABEL: DIGEST,
            WRITTEN_LABEL: str(300 << 20),
            "orbit.base": DIGEST,
            "orbit.baseline": str(25 << 20),
            "orbit.root": "orbit-v-c0ffeedeadbe",
        }, DIGEST

    async def restore(_disk: disk.Disk, name: str) -> None:
        assert name == "orbit-v-c0ffeedeadbe"

    monkeypatch.setattr("orbit.run.providers.docker.volumes.restore_root", restore)
    monkeypatch.setattr("orbit.run.providers.docker.provider._snapshot_record", record)
    asked = _request(Resources(storage_mb=1024)).model_copy(
        update={"snapshot": "docker:snapshot:e0-abcdef"}
    )
    with pytest.raises(ProviderStartError, match="requires 300 MiB"):
        await DockerProvider().create(
            asked.model_copy(update={"resources": Resources(storage_mb=200)})
        )
    assert not disks.volumes
    sandbox = await DockerProvider().create(asked)
    try:
        assert sandbox.allocation.storage_mb == 1024 - 75
        assert sandbox.base_image == DIGEST
        assert disks.size == storage.disk_mb(0, 1024)
    finally:
        await sandbox.destroy()


@pytest.mark.asyncio
async def test_a_rootless_gvisor_leaf_refuses_volumes_on_a_filesystem_without_a_block_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once, as it finds where the daemon keeps its layers: ptq serves the disks' files from
    the daemon's volumes, which must map their blocks."""
    probed: list[tuple[Path, str]] = []

    async def found(_helper: str, *, rootless: bool = False) -> disk.Store:
        assert rootless
        return disk.Store(root="/run/user/1000/docker")

    async def unprivileged(_provider: DockerProvider) -> bool:
        return True

    def probe(path: Path, setting: str) -> None:
        probed.append((path, setting))
        raise ProviderStartError("no block map")

    monkeypatch.setattr(disk, "store", found)
    monkeypatch.setattr(DockerProvider, "_rootless", unprivileged)
    monkeypatch.setattr("orbit.run.providers.docker.provider.check_block_map", probe)
    monkeypatch.setattr(DockerProvider, "_store", _STORE)
    provider = DockerProvider(runtime="gvisor")
    with pytest.raises(ProviderStartError, match="no block map"):
        await provider._store()
    assert probed == [(Path("/run/user/1000/docker/volumes"), "the rootless daemon's data-root")]


@pytest.mark.asyncio
async def test_unsafe_backing_refuses_the_leaf_in_its_preflight(
    monkeypatch: pytest.MonkeyPatch, disks: Disks
) -> None:
    daemon = Daemon(monkeypatch, starts=True)
    refusal = "Unsafe Docker loop disk backing at /var/lib/docker/volumes (filesystem zfs)"

    async def helper(*args: str, timeout: float = 120) -> tuple[int, str, str]:
        assert args[:2] == ("run", "--rm") and "--read-only" in args
        return 65, "", refusal

    monkeypatch.setattr(disk, "_docker", helper)
    provider = DockerProvider()
    with pytest.raises(ProviderCapabilityError, match="Unsafe Docker loop disk backing"):
        await provider.preflight()
    assert not disks.volumes and not any(call[0] == "create" for call in daemon.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("retained", [True, False])
async def test_running_rootful_sandbox_without_its_disk_cannot_reconnect(
    monkeypatch: pytest.MonkeyPatch, disks: Disks, retained: bool
) -> None:
    record = {
        "Image": DIGEST,
        "State": {"Running": True},
        "HostConfig": {"Runtime": "runc"},
        "Config": {
            "Labels": {
                "orbit.managed": "true",
                "orbit.role": "solver",
                "orbit.network": "open",
                "orbit.retention": "keep",
            }
        },
    }

    async def inspect(*args: str, **_: object) -> tuple[int, str, str]:
        assert args == ("inspect", "orbit-e1")
        return 0, json.dumps([record]), ""

    monkeypatch.setattr("orbit.run.providers.docker.provider._docker", inspect)
    provider = DockerProvider()
    attach = provider.attach_retained if retained else provider.reattach
    allocation = ResourceAllocation(
        cpus=1,
        memory_mb=1024,
        storage_mb=16384,
        sudo=False,
        network_mode=NetworkMode.OPEN,
        provider="docker:runc",
        leaf="docker:runc",
    )
    image = ResolvedImage(
        kind="container", prepared_identity=DIGEST, observed_identity=DIGEST, observed_ref=DIGEST
    )
    with pytest.raises(ProviderStartError, match=r"disk volume orbit-disk-e1 is missing"):
        await attach("docker:orbit-e1", _request(Resources()), allocation, image)
    assert [call[:2] for call in disks.calls] == [("volume", "inspect")]
