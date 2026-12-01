"""How a Docker leaf stacks the layers of volumes, views, copies and flattens them, measures
what is written to them, and removes them."""

from __future__ import annotations

import itertools
import json

import pytest

from orbit.run.providers.docker import disk, storage, volumes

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
        #: What the meter's helper reports: its baseline, the volumes now and the layer.
        self.measured: tuple[object, object, object] = (0, 0, 0)
        #: What Docker counts of a container's layer, SizeRw.
        self.counted = 0

    def copies(self) -> list[tuple[str, str]]:
        """Each copy's source and target volume, in order."""
        found = []
        for call in self.calls:
            if call[:2] == ("run", "--rm") and "sh" in call:
                source, target = (
                    call[i + 1].split(":")[0] for i, a in enumerate(call) if a == "-v"
                )
                found.append((source, target))
        return found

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
            case ("container", "inspect"):
                return 0, f"{self.counted}\n", ""
            case ("exec", _):
                return 0, "".join(f"{count}\n" for count in self.measured), ""
            case ("rm", "-f"):
                return 0, "", ""
        raise AssertionError(args)


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch) -> _FakeDocker:
    fake = _FakeDocker()
    monkeypatch.setattr(volumes, "run", fake)
    monkeypatch.setattr(storage, "run", fake)
    return fake


ROOT = volumes.Root(1000, 1000, 0o755)


@pytest.mark.asyncio
async def test_only_a_candidate_that_is_a_directory_in_the_image_is_a_volume(docker) -> None:
    docker.directories = ["/work"]
    found = await volumes.directories("image", "/opt/orbit-python/bin/python3", ["/work", "/x.txt"])
    assert found == ("/work",)


@pytest.mark.asyncio
async def test_a_snapshot_stacks_views_that_go_once_nothing_stacks_them(docker) -> None:
    (fresh,) = await volumes.mount("s1", fresh=["/work"], helper=HELPER)
    assert fresh.argument == f"type=volume,src={fresh.volume},dst=/work" and not fresh.scratch
    first = volumes.decode(await volumes.freeze("s1", [fresh], {"/work": ROOT}, HELPER))
    assert first == {"/work": volumes.Stack((fresh.volume,), ROOT)}
    (view,) = await volumes.mount("s2", stacks=first, helper=HELPER)
    assert view.argument.endswith(",volume-nocopy") and view.root == ROOT
    overlay = next(call for call in docker.calls if "type=overlay" in call)
    options = next(value for value in overlay if value.startswith("o="))
    assert options == (
        f"o=lowerdir=/var/lib/docker/volumes/{fresh.volume}/_data,"
        f"upperdir=/var/lib/docker/volumes/{view.upper}/_data,"
        f"workdir=/var/lib/docker/volumes/{view.work}/_data"
    )
    label = await volumes.freeze("s2", [view], {"/work": ROOT}, HELPER)
    assert volumes.decode(label)["/work"].layers == (view.upper, fresh.volume)
    # Its Sandbox goes, and with it what only it used, but the layers the snapshot keeps.
    docker.images = {"second": {volumes.LAYERS_LABEL: label}}
    assert await volumes.remove([view]) == set()
    assert set(docker.volumes) == {fresh.volume, view.upper}
    # The first snapshot goes while the second, listed but gone by the time it is inspected
    # along with another's, still stacks its layer.
    docker.vanished = {"gone"}
    await volumes.collect([fresh.volume])
    assert fresh.volume in docker.volumes
    docker.images = {}
    await volumes.collect([view.upper, fresh.volume])
    assert docker.volumes == {}


@pytest.mark.asyncio
async def test_a_stack_that_would_pass_the_limit_is_copied_into_one_layer(docker) -> None:
    lowers = tuple(f"layer-{index}" for index in range(volumes.MAX_LAYERS - 1))
    stacks = {"/work": volumes.Stack(lowers, ROOT)}
    (view,) = await volumes.mount("deep", stacks=stacks, helper=HELPER)
    label = await volumes.freeze("deep", [view], {"/work": ROOT}, HELPER)
    (merged,) = volumes.decode(label)["/work"].layers
    assert merged not in lowers
    # What the view holds, merged, is copied into the new layer.
    assert docker.copies() == [(view.volume, merged)]


@pytest.mark.asyncio
async def test_an_engines_storage_is_copied_never_viewed(docker) -> None:
    (engine,) = await volumes.mount("s1", engines=["/var/lib/docker"], helper=HELPER)
    assert engine.copied and not engine.restored
    label = await volumes.freeze("s1", [engine], {"/var/lib/docker": ROOT}, HELPER)
    stacks = volumes.decode(label)
    assert stacks["/var/lib/docker"].copied and stacks["/var/lib/docker"].layers == (engine.volume,)
    (copy,) = await volumes.mount("s2", engines=["/var/lib/docker"], stacks=stacks, helper=HELPER)
    assert copy.copied and copy.restored and not copy.lowers
    assert copy.argument.endswith(",volume-nocopy")
    assert docker.copies() == [(engine.volume, copy.volume)]
    # A Sandbox that runs no engine takes none of the snapshot's.
    assert await volumes.mount("s3", stacks=stacks, helper=HELPER) == ()


@pytest.mark.asyncio
async def test_a_snapshot_keeps_a_disks_layer_where_it_is_until_nothing_stacks_it(docker) -> None:
    """A rootful Sandbox's volume is a directory of its disk: the snapshot keeps it there, a
    view reads it there, and removing it names the disk that held it."""
    own = disk.Disk("s1", disk.Store(root="/var/lib/docker"), HELPER)
    own._root = "/var/lib/docker/volumes/orbit-disk-s1/_data"
    (fresh,) = await volumes.mount("s1", fresh=["/work"], helper=HELPER, disk=own)
    label = await volumes.freeze("s1", [fresh], {"/work": ROOT}, HELPER)
    docker.images = {"first": {volumes.LAYERS_LABEL: label}}
    assert await volumes.remove([fresh]) == set() and fresh.volume in docker.volumes
    assert not docker.copies()
    other = disk.Disk("s2", disk.Store(root="/var/lib/docker"), HELPER)
    other._root = "/var/lib/docker/volumes/orbit-disk-s2/_data"
    (view,) = await volumes.mount("s2", stacks=volumes.decode(label), helper=HELPER, disk=other)
    overlay = next(call for call in docker.calls if "type=overlay" in call)
    assert any(value.startswith(f"o=lowerdir={own.directory(fresh.volume)},") for value in overlay)
    assert other._read == {own.root}
    docker.images = {}
    assert await volumes.remove([view]) == {"s1", "s2"}
    assert docker.volumes == {}


def _fuse(owner: str) -> disk.FuseDisk:
    found = disk.FuseDisk(owner, disk.Store(root="/home/u/docker"), ("ptq",), 1)
    found._root = f"/home/u/docker/volumes/orbit-disk-{owner}/_data"
    return found


@pytest.mark.asyncio
async def test_gvisor_overlays_a_rootless_sandboxs_volumes_over_their_layers(docker) -> None:
    """Fresh, a volume Docker fills from the image; booted, a view that only reads its stack,
    a read-only overlay of its layers; a snapshot stacks the layer exported of what gVisor's
    overlay held, and a held Sandbox's layer stays while it mounts it."""
    (fresh,) = await volumes.mount("s1", fresh=["/work"], helper=HELPER, disk=_fuse("s1"))
    assert fresh.overlaid and fresh.argument == f"type=volume,src={fresh.volume},dst=/work"
    top, _ = await volumes.layer("s1")
    label = await volumes.freeze("s1", [fresh], {"/work": ROOT}, HELPER, {"/work": top})
    stacks = volumes.decode(label)
    assert stacks["/work"].layers == (top, fresh.volume)
    (view,) = await volumes.mount("s2", stacks=stacks, helper=HELPER, disk=_fuse("s2"))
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
async def test_a_rootless_stack_past_the_limit_is_a_copy_of_its_view_bound_as_it_is(docker) -> None:
    """The exported layer on a stack of the most a view takes: what a view of them all holds,
    copied into one layer, which the next Sandbox's view binds; the view copied goes."""
    lowers = tuple(f"layer-{index}" for index in range(volumes.MAX_LAYERS - 1))
    (view,) = await volumes.mount(
        "deep", stacks={"/work": volumes.Stack(lowers, ROOT)}, helper=HELPER, disk=_fuse("deep")
    )
    label = await volumes.freeze("deep", [view], {"/work": ROOT}, HELPER, {"/work": "top"})
    (merged,) = volumes.decode(label)["/work"].layers
    ((copied, target),) = docker.copies()
    assert target == merged and copied not in docker.volumes and view.volume in docker.volumes
    made = next(call for call in docker.calls if call[-1] == copied)
    assert next(arg for arg in made if arg.startswith("o=")).count(":") == volumes.MAX_LAYERS - 1
    (bound,) = await volumes.mount(
        "next", stacks=volumes.decode(label), helper=HELPER, disk=_fuse("next")
    )
    assert docker.volumes[bound.volume]["Options"] == {
        "type": "none",
        "o": "bind,ro",
        "device": f"/var/lib/docker/volumes/{merged}/_data",
    }


@pytest.mark.asyncio
async def test_a_meter_counts_what_was_written_since_the_sandbox_started(docker) -> None:
    """All of its writable layer, which holds nothing over the image at first, and what its
    volumes gained."""
    (fresh,) = await volumes.mount("s1", fresh=["/work"], helper=HELPER)
    meter = await storage.Meter.start(
        "s1", "orbit-s1", "/var/lib/docker/overlay2/c1/diff", [fresh], HELPER
    )
    started = next(call for call in docker.calls if call[:2] == ("run", "-d"))
    assert "-v=/var/lib/docker/overlay2/c1/diff:/layer:ro" in started
    assert f"-v={fresh.volume}:/m/0:ro" in started
    docker.measured = (4096, 4096 + (5 << 20), 3 << 20)
    assert await meter.written() == (5 << 20) + (3 << 20)
    docker.measured = (4096, 0, 0)
    assert await meter.written() == 0
    await meter.stop()
    assert docker.calls[-1] == ("rm", "-f", "orbit-meter-s1")


@pytest.mark.asyncio
async def test_a_meter_on_a_daemon_that_keeps_no_upper_directory_takes_its_count(docker) -> None:
    """Under zfs, btrfs, vfs or the native snapshotter the layer's count is Docker's own,
    SizeRw, and the volumes' still the meter's."""
    (fresh,) = await volumes.mount("s1", fresh=["/work"], helper=HELPER)
    meter = await storage.Meter.start("s1", "orbit-s1", None, [fresh], HELPER)
    started = next(call for call in docker.calls if call[:2] == ("run", "-d"))
    assert not any(":/layer:" in flag for flag in started)
    docker.measured = (4096, 4096 + (5 << 20), "daemon")
    docker.counted = 3 << 20
    assert await meter.written() == (5 << 20) + (3 << 20)
    assert ("container", "inspect", "--size", "--format", "{{json .SizeRw}}", "orbit-s1") in (
        docker.calls
    )
