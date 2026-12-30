"""Writable restores and independent views of Docker snapshot volumes."""

from __future__ import annotations

import itertools
import json

import pytest

from orbit.run.providers.docker import disk, volumes

pytestmark = pytest.mark.unit

HELPER = "helper"


class _FakeDocker:
    """The Docker CLI calls the volumes module makes, answered from what it was told."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.volumes: dict[str, dict[str, object]] = {}
        self.images: dict[str, dict[str, str]] = {}
        self.vanished: set[str] = set()
        #: Volumes a container mounts, which Docker will not remove.
        self.in_use: set[str] = set()
        self.directories: list[str] = []

    async def __call__(self, *argv: str, timeout: float = 0) -> tuple[int, str, str]:
        assert argv[0] == "docker"
        args = argv[1:]
        self.calls.append(args)
        match args[:2]:
            case ("volume", "create"):
                labels, options = (
                    dict(value.split("=", 1) for f, value in itertools.pairwise(args) if f == flag)
                    for flag in ("--label", "--opt")
                )
                self.volumes[args[-1]] = {"Labels": labels, "Options": options}
                return 0, args[-1], ""
            case ("volume", "inspect") if args[2] == "--format":
                options = self.volumes.get(args[-1], {}).get("Options") or {}
                return 0, options.get("device", f"/var/lib/docker/volumes/{args[-1]}/_data"), ""
            case ("volume", "inspect"):
                found = [self.volumes[name] for name in args[2:] if name in self.volumes]
                missing = [name for name in args[2:] if name not in self.volumes]
                errors = "".join(f"Error: No such volume: {name}\n" for name in missing)
                return (1 if missing else 0), json.dumps(found), errors
            case ("volume", "ls"):
                wanted = args[-1].removeprefix("label=")
                listed = [n for n, v in self.volumes.items() if wanted in v["Labels"]]  # type: ignore[operator]
                return 0, "\n".join(listed), ""
            case ("volume", "rm"):
                if args[2] in self.in_use:
                    return 1, "", f"Error: remove {args[2]}: volume is in use - [c1]"
                if self.volumes.pop(args[2], None) is None:
                    return 1, "", "no such volume"
                return 0, "", ""
            case ("image", "ls"):
                return 0, "\n".join([*self.images, *self.vanished]), ""
            case ("image", "inspect"):
                found = [
                    {"Config": {"Labels": self.images[i]}} for i in args[2:] if i in self.images
                ]
                errors = "".join(
                    f"Error: No such image: {i}\n" for i in args[2:] if i not in self.images
                )
                return (1 if errors else 0), json.dumps(found), errors
            case ("run", "--rm") if "-I" in args:
                asked = list(args[args.index("-c") + 2 :])
                return 0, json.dumps([p for p in asked if p in self.directories]), ""
            case ("run", _):
                return 0, "", ""
        raise AssertionError(args)


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch) -> _FakeDocker:
    fake = _FakeDocker()
    monkeypatch.setattr(volumes, "run", fake)
    return fake


ROOT = volumes.Root(1000, 1000, 0o755)


@pytest.mark.asyncio
async def test_only_a_candidate_that_is_a_directory_in_the_image_is_a_volume(docker) -> None:
    docker.directories = ["/work"]
    found = await volumes.directories("image", "/opt/orbit-python/bin/python3", ["/work", "/x.txt"])
    assert found == ("/work",)


@pytest.mark.asyncio
async def test_a_restored_solver_volume_is_a_new_private_layer_without_ancestors(docker) -> None:
    first, second = _disk("first"), _disk("second")
    (mounted,) = await volumes.mount("first", fresh=["/work"], disk=first)
    stacks = volumes.decode(volumes.freeze([mounted], {"/work": ROOT}))
    (copy,) = await volumes.mount("second", stacks=stacks, disk=second, restore=True)
    assert second._held == [(copy.volume, first.directory(mounted.volume), "/work")]
    assert not copy.lowers and not copy.copied and copy.restored
    label = volumes.freeze([copy], {"/work": ROOT})
    assert volumes.decode(label)["/work"].layers == (copy.volume,)
    docker.images = {"second": {volumes.LAYERS_LABEL: label}}
    assert await volumes.remove([mounted]) == {"first"}
    assert set(docker.volumes) == {copy.volume}


@pytest.mark.asyncio
async def test_an_engines_storage_is_copied_never_viewed(docker) -> None:
    """The disk of a Sandbox booted from the snapshot holds a copy of the engine's layer,
    which its helper makes as the disk is laid."""
    own = _disk("s1")
    (engine,) = await volumes.mount("s1", engines=["/var/lib/docker"], disk=own)
    assert engine.copied and engine.restored
    label = volumes.freeze([engine], {"/var/lib/docker": ROOT})
    stacks = volumes.decode(label)
    assert stacks["/var/lib/docker"].copied and stacks["/var/lib/docker"].layers == (engine.volume,)
    other = _disk("s2")
    (copy,) = await volumes.mount("s2", engines=["/var/lib/docker"], stacks=stacks, disk=other)
    assert copy.copied and copy.restored and not copy.lowers
    assert copy.argument.endswith(",volume-nocopy")
    assert other._held == [(copy.volume, own.directory(engine.volume), "/var/lib/docker")]
    # A Sandbox that runs no engine takes none of the snapshot's.
    assert await volumes.mount("s3", stacks=stacks, disk=_disk("s3")) == ()


@pytest.mark.asyncio
async def test_a_snapshot_keeps_a_disks_layer_where_it_is_until_nothing_stacks_it(docker) -> None:
    """A rootful Sandbox's volume is a directory of its disk: the snapshot keeps it there, a
    view reads it there with its upper and work directories on its own disk, a snapshot of the
    view stacks its upper on top, and the layers go once nothing stacks them, naming the
    disks that held them."""
    own = _disk("s1")
    (fresh,) = await volumes.mount("s1", fresh=["/work"], disk=own)
    assert fresh.argument.endswith(",volume-nocopy") and not fresh.scratch
    label = volumes.freeze([fresh], {"/work": ROOT})
    assert volumes.decode(label) == {"/work": volumes.Stack((fresh.volume,), ROOT)}
    docker.images = {"first": {volumes.LAYERS_LABEL: label}}
    assert await volumes.remove([fresh]) == set() and fresh.volume in docker.volumes
    other = _disk("s2")
    (view,) = await volumes.mount("s2", stacks=volumes.decode(label), disk=other)
    assert view.argument.endswith(",volume-nocopy") and view.root == ROOT
    overlay = next(call for call in docker.calls if "type=overlay" in call)
    options = next(value for value in overlay if value.startswith("o="))
    assert options == (
        f"o=lowerdir={own.directory(fresh.volume)},upperdir={other.directory(view.upper)},"
        f"workdir={other.directory(view.upper + '.work')}"
    )
    assert other._read == {own.root}
    second = volumes.freeze([view], {"/work": ROOT})
    assert volumes.decode(second)["/work"].layers == (view.upper, fresh.volume)
    # Its Sandbox goes, and with it what only it used, but the layers the snapshot keeps.
    docker.images = {"second": {volumes.LAYERS_LABEL: second}}
    assert await volumes.remove([view]) == set()
    assert set(docker.volumes) == {fresh.volume, view.upper}
    # The first snapshot goes while the second, listed but gone by the time it is inspected
    # along with another's, still stacks its layer.
    docker.vanished = {"gone"}
    await volumes.collect([fresh.volume])
    assert fresh.volume in docker.volumes
    docker.images = {}
    assert await volumes.collect([view.upper, fresh.volume]) == {"s1", "s2"}
    assert docker.volumes == {}


def _disk(owner: str) -> disk.Disk:
    found = disk.Disk(owner, disk.Store(root="/var/lib/docker"), HELPER)
    found._root = f"/var/lib/docker/volumes/orbit-disk-{owner}/_data"
    return found


def _fuse(owner: str) -> disk.FuseDisk:
    found = disk.FuseDisk(owner, disk.Store(root="/home/u/docker"), ("ptq",), 1)
    found._root = f"/home/u/docker/volumes/orbit-disk-{owner}/_data"
    return found


@pytest.mark.asyncio
async def test_gvisor_overlays_a_rootless_sandboxs_volumes_over_their_layers(docker) -> None:
    """Fresh, a volume Docker fills from the image; booted, a view that only reads its stack,
    a read-only overlay of its layers; a snapshot stacks the layer exported of what gVisor's
    overlay held, and a held Sandbox's layer stays while it mounts it."""
    (fresh,) = await volumes.mount("s1", fresh=["/work"], disk=_fuse("s1"))
    assert fresh.overlaid and fresh.argument == f"type=volume,src={fresh.volume},dst=/work"
    top, _ = await volumes.layer("s1")
    label = volumes.freeze([fresh], {"/work": ROOT}, {"/work": top})
    stacks = volumes.decode(label)
    assert stacks["/work"].layers == (top, fresh.volume)
    (view,) = await volumes.mount("s2", stacks=stacks, disk=_fuse("s2"))
    assert docker.volumes[view.volume]["Options"] == {
        "type": "overlay",
        "device": "overlay",
        "o": f"ro,userxattr,lowerdir=/var/lib/docker/volumes/{top}/_data:"
        f"/var/lib/docker/volumes/{fresh.volume}/_data",
    }
    assert view.overlaid and view.argument.endswith(",volume-nocopy") and view.root == ROOT
    assert view.stack == (top, fresh.volume) and view.scratch == (view.volume,)
    docker.images = {"first": {volumes.LAYERS_LABEL: label}}
    assert await volumes.remove([view]) == set()
    assert {top, fresh.volume} <= set(docker.volumes) and view.volume not in docker.volumes
    # A held Sandbox mounts the snapshot's layer: it stays until that Sandbox goes.
    docker.images, docker.in_use = {}, {top}
    await volumes.remove([fresh])
    assert top in docker.volumes and fresh.volume not in docker.volumes
    docker.in_use = set()
    await volumes.collect([top])
    assert top not in docker.volumes


@pytest.mark.asyncio
async def test_rootless_restores_reuse_only_the_untouched_volume_under_the_checkpoint(
    docker,
) -> None:
    (fresh,) = await volumes.mount("s1", fresh=["/work"], disk=_fuse("s1"))
    top, _ = await volumes.layer("s1")
    label = volumes.freeze([fresh], {"/work": ROOT}, {"/work": top})
    (copy,) = await volumes.mount(
        "s2", stacks=volumes.decode(label), disk=_fuse("s2"), restore=True
    )
    assert copy.volume == fresh.volume and copy.argument.endswith(",volume-nocopy")
    assert copy.overlaid and copy.stack == (fresh.volume,)
    new, _ = await volumes.layer("s2")
    second = volumes.freeze([copy], {"/work": ROOT}, {"/work": new})
    assert volumes.decode(second)["/work"].layers == (new, fresh.volume)
    docker.images = {"second": {volumes.LAYERS_LABEL: second}}
    await volumes.collect([fresh.volume, top])
    assert set(docker.volumes) == {fresh.volume, new}
