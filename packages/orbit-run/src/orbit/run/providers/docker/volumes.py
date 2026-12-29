"""Docker volumes in a Sandbox and its snapshots.

A full restore gives each volume its own writable copy on the Sandbox's disk. The
rootless runtime restores the writable overlay from a filesystem checkpoint, so
only its original, untouched Docker volume is reused. An engine needs a plain
directory to manage its own whiteouts.

A separate verifier sees the solver volumes through private overlays. Each such
view pins the snapshot's volume layers while it reads them. Copying, mounting and
removing the underlying disks belongs to disk.py.
"""

from __future__ import annotations

import base64
import csv
import io
import json
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from orbit.core.errors import ProviderStartError
from orbit.run import HELPER_RUNTIME
from orbit.run.process import run

if TYPE_CHECKING:
    from orbit.run.providers.docker.disk import Disk

__all__ = [
    "Mount",
    "Root",
    "Stack",
    "bind_mount",
    "collect",
    "decode",
    "directories",
    "freeze",
    "freeze_root",
    "layer",
    "mount",
    "remove",
    "restore_root",
]

#: On every volume made for a Sandbox: the Sandbox it was made for.
VOLUME_LABEL = "orbit.volume"
#: On a view: the layers it stacks, which stay while it does.
LOWERS_LABEL = "orbit.volume-lowers"
#: On a snapshot: each path's stack, topmost layer first, and its root's owner and mode.
LAYERS_LABEL = "orbit.volumes"
#: The private upper of a snapshot, or the gVisor filesystem checkpoint on rootless Docker.
ROOT_LABEL = "orbit.root"
#: On a container: its mounts, by which its volumes go with it.
MOUNTS_LABEL = "orbit.volume-mounts"
#: Prints which of the directories it is given are directories, no link on their way.
_DIRECTORIES = (
    "import json,os,sys; print(json.dumps([p for p in sys.argv[1:] "
    "if os.path.realpath(p) == p and os.path.isdir(p)]))"
)
#: Where a layer's files are: the directory of a disk that a volume binds, or its own.
_LOCATION = '{{or (index .Options "device") .Mountpoint}}'


def bind_mount(source: str, target: str) -> str:
    """``docker run --mount`` of the Host's ``source`` at ``target``, read-only, in Docker's
    CSV form, so that a path holding a comma or a quote stays one field."""
    line = io.StringIO()
    csv.writer(line).writerow(["type=bind", f"src={source}", f"dst={target}", "readonly"])
    return line.getvalue().rstrip("\r\n")


@dataclass(frozen=True)
class Root:
    """The owner and mode of a volume's root, which an overlay takes from its own empty layer
    rather than from the stack below it."""

    uid: int
    gid: int
    mode: int


@dataclass(frozen=True)
class Stack:
    """What a snapshot holds at one path."""

    layers: tuple[str, ...]
    root: Root
    copied: bool = False
    """An engine's storage, which a Sandbox the snapshot serves gets a copy of."""


@dataclass(frozen=True)
class Mount:
    """One volume of a Sandbox: a volume of its own, a copy of a snapshot's, or a view of a
    snapshot's stack."""

    path: str
    volume: str
    lowers: tuple[str, ...] = ()
    upper: str = ""
    work: str = ""
    root: Root | None = None
    """For a view, what its root must be."""
    copied: bool = False
    """An engine's storage, which a snapshot keeps whole for a copy."""
    restored: bool = False
    """It holds what it holds already, a snapshot's layer or what a disk's helper copied in:
    Docker must not fill it from the image."""
    overlaid: bool = False
    """gVisor overlays it: what it writes is in gVisor's file store, its layers read-only."""

    @property
    def top(self) -> str:
        """The volume that holds what it writes."""
        return self.upper or self.volume

    @property
    def stack(self) -> tuple[str, ...]:
        """The layers a snapshot of it keeps, topmost first."""
        if self.overlaid:
            return self.lowers or (self.volume,)
        return (self.top, *self.lowers)

    @property
    def argument(self) -> str:
        """Its ``docker run --mount``: a view or a copy holds what the snapshot does, never
        what another image has at its path."""
        spec = f"type=volume,src={self.volume},dst={self.path}"
        return f"{spec},volume-nocopy" if self.lowers or self.restored else spec

    @property
    def scratch(self) -> tuple[str, ...]:
        """What only it uses, which goes with it whatever a snapshot keeps."""
        return tuple(volume for volume in (self.volume, self.work) if volume) if self.lowers else ()


def encode(value: object) -> str:
    """A label value: what a label holds is a string without the quotes and spaces of JSON."""
    return base64.urlsafe_b64encode(json.dumps(value, sort_keys=True).encode()).decode()


def _decoded(label: str | None) -> object:
    return json.loads(base64.urlsafe_b64decode(label.encode())) if label else None


def decode(label: str | None) -> dict[str, Stack]:
    """A snapshot's stacks, by path, from its label."""
    value = _decoded(label) or {}
    assert isinstance(value, dict)
    return {
        path: Stack(tuple(entry["layers"]), Root(*entry["root"]), bool(entry.get("copied")))
        for path, entry in value.items()
    }


def _label(stacks: Mapping[str, Stack]) -> str:
    return encode(
        {
            path: {
                "layers": list(stack.layers),
                "root": [stack.root.uid, stack.root.gid, stack.root.mode],
                "copied": stack.copied,
            }
            for path, stack in stacks.items()
        }
    )


def mounts_label(mounts: Sequence[Mount]) -> str:
    return encode(
        [
            [m.path, m.volume, list(m.lowers), m.upper, m.work, m.copied, m.restored, m.overlaid]
            for m in mounts
        ]
    )


def from_label(label: str | None) -> tuple[Mount, ...]:
    """A container's mounts, from its label."""
    value = _decoded(label) or []
    assert isinstance(value, list)
    return tuple(
        Mount(path, volume, tuple(lowers), upper, work, None, copied, restored, overlaid)
        for path, volume, lowers, upper, work, copied, restored, overlaid in value
    )


async def _docker(*args: str, timeout: float = 120) -> str:
    code, out, err = await run("docker", *args, timeout=timeout)
    if code != 0:
        raise ProviderStartError(f"docker {args[0]} {args[1]}: {err.strip() or out.strip()}")
    return out.strip()


async def directories(image: str, python: str, paths: Sequence[str]) -> tuple[str, ...]:
    """Which of ``paths`` are directories in ``image``, no link on their way, by its own
    framework's ``python`` in a helper container of it that starts nothing else."""
    if not paths:
        return ()
    found = await _docker(
        "run", "--rm", *HELPER_RUNTIME, "--network", "none", "--entrypoint", python,
        image, "-I", "-c", _DIRECTORIES, *paths,
    )  # fmt: skip
    listed = json.loads(found.splitlines()[-1])
    return tuple(path for path in paths if path in listed)


def _name() -> str:
    return f"orbit-v-{uuid.uuid4().hex[:12]}"


async def _create(owner: str, created: list[str], *options: str, name: str = "") -> str:
    name = name or _name()
    await _docker(
        "volume", "create", "--label", "orbit.managed=true", "--label", f"{VOLUME_LABEL}={owner}",
        *options, name,
    )  # fmt: skip
    created.append(name)
    return name


def _bound(disk: Disk, name: str) -> tuple[str, ...]:
    """The options of a volume that binds its directory on ``disk``."""
    return ("--driver", "local", "--opt", "type=none", "--opt", "o=bind",
            "--opt", f"device={disk.directory(name)}")  # fmt: skip


async def _writable(
    owner: str, created: list[str], disk: Disk, *, copy: str = "", fill: str = ""
) -> str:
    """A volume that holds what the Sandbox writes, on its disk, which holds a copy of the
    layer ``copy`` there, or of what the image holds at ``fill``, where one is named, as Docker
    would otherwise fill it."""
    name = _name()
    disk.hold(name, copy=await _location(copy) if copy else "", fill=fill)
    return await _create(owner, created, *_bound(disk, name), name=name)


async def mount(
    owner: str,
    *,
    fresh: Sequence[str] = (),
    engines: Sequence[str] = (),
    stacks: Mapping[str, Stack] | None = None,
    restore: bool = False,
    disk: Disk,
) -> tuple[Mount, ...]:
    """Prepare new volume contents, private writable restores, or verifier views."""
    created: list[str] = []
    mounts: list[Mount] = []
    overlaid = disk.kind == "fuse"
    try:
        for path, stack in (stacks or {}).items():
            if stack.copied and path not in engines:
                continue
            if stack.copied or (restore and not overlaid and len(stack.layers) == 1):
                # A continuation can reclaim its own files by unlinking or truncating them.
                (source,) = stack.layers
                volume = await _writable(owner, created, disk, copy=source, fill=path)
                mounts.append(Mount(path, volume, copied=stack.copied, restored=True))
                continue
            # A separate verifier sees every layer. When restoring a writable view,
            # the top layer is its own and the remaining layers are still read-only.
            layers = stack.layers[1:] if restore else stack.layers
            if overlaid:
                if restore and len(layers) == 1:
                    # gVisor restores the upper over the same untouched image contents.
                    mounts.append(Mount(path, layers[0], overlaid=True, restored=True))
                else:
                    view = await _view(owner, created, layers)
                    mounts.append(Mount(path, view, layers, root=stack.root, overlaid=True))
                continue
            lowers = [await _location(volume) for volume in layers]
            disk.reads(*lowers)
            upper, work = _name(), ""
            source = await _location(stack.layers[0]) if restore else ""
            upper_dir = disk.hold(upper, copy=source)
            work_dir = disk.hold(f"{upper}.work")
            await _create(owner, created, *_bound(disk, upper), name=upper)
            options = f"lowerdir={':'.join(lowers)},upperdir={upper_dir},workdir={work_dir}"
            view = await _create(
                owner, created,
                "--driver", "local", "--opt", "type=overlay", "--opt", "device=overlay",
                "--opt", f"o={options}", "--label", f"{LOWERS_LABEL}={encode(list(layers))}",
            )  # fmt: skip
            mounts.append(Mount(path, view, layers, upper, work, stack.root))
        mounted = {m.path for m in mounts}
        for path in fresh if stacks is None else ():
            if overlaid:
                mounts.append(Mount(path, await _create(owner, created), overlaid=True))
                continue
            volume = await _writable(owner, created, disk, fill=path)
            mounts.append(Mount(path, volume, restored=True))
        for path in engines:
            if path not in mounted:
                volume = await _writable(owner, created, disk, fill=path)
                mounts.append(Mount(path, volume, copied=True, restored=True))
    except BaseException:
        await _remove(reversed(created))
        raise
    return tuple(mounts)


def freeze(
    mounts: Sequence[Mount],
    roots: Mapping[str, Root],
    exported: Mapping[str, str] | None = None,
) -> str:
    """Pin each independent disk volume and gVisor's immutable verifier views."""
    stacks = {}
    for mount in mounts:
        layers = mount.stack
        if mount.overlaid:
            assert exported is not None
            layers = (exported[mount.path], *layers)
        stacks[mount.path] = Stack(layers, roots[mount.path], copied=mount.copied)
    return _label(stacks)


async def _view(owner: str, created: list[str], layers: Sequence[str]) -> str:
    """Read the exported upper over the untouched image volume. Rootless Docker
    uses the user namespace for opaque-directory marks (``userxattr``)."""
    lowers = [await _location(layer) for layer in layers]
    return await _create(
        owner, created, "--driver", "local", "--opt", "type=overlay", "--opt", "device=overlay",
        "--opt", f"o=ro,userxattr,lowerdir={':'.join(lowers)}",
        "--label", f"{LOWERS_LABEL}={encode(list(layers))}",
    )  # fmt: skip


async def freeze_root(disk: Disk) -> str:
    """Keep the raw upper under a volume name the snapshot pins."""
    name = _name()
    created: list[str] = []
    try:
        await _create(disk.owner, created, *_bound(disk, name), name=name)
        await disk.freeze_root(name)
        return name
    except BaseException:
        await _remove(created)
        raise


async def restore_root(disk: Disk, name: str) -> str | None:
    """Return the gVisor checkpoint, or arrange a raw upper copy as the disk is laid."""
    if disk.kind == "fuse":
        return await _mountpoint(name)
    disk.hold("", copy=await _location(name))
    return None


async def layer(owner: str) -> tuple[str, str]:
    """A new, empty layer on the Host's own filesystem for what an overlaid mount wrote: its
    volume and its directory."""
    created: list[str] = []
    volume = await _create(owner, created)
    try:
        return volume, await _mountpoint(volume)
    except BaseException:
        await _remove(created)
        raise


async def _mountpoint(volume: str) -> str:
    return await _docker("volume", "inspect", "--format", "{{.Mountpoint}}", volume)


async def _location(volume: str) -> str:
    """Where the files of the layer ``volume`` are: its own directory, or the directory of a
    disk that it binds."""
    return await _docker("volume", "inspect", "--format", _LOCATION, volume)


async def _remove(volumes: Iterable[str]) -> list[str]:
    """Remove each of ``volumes`` that exists and no container mounts, as a held Sandbox may
    mount a snapshot's layer; return those Docker would not remove otherwise."""
    left = []
    for volume in volumes:
        code, _, err = await run("docker", "volume", "rm", volume, timeout=120)
        if code != 0 and not any(why in err.lower() for why in ("no such volume", "in use")):
            left.append(f"{volume}: {err.strip()}")
    return left


async def remove(mounts: Sequence[Mount]) -> set[str]:
    """Remove a Sandbox's volumes once its container is gone: what only it used, and the
    layers it stacked that no snapshot and no view stacks any more. The Sandboxes whose disks
    held a layer it removed."""
    left = await _remove(volume for m in mounts for volume in m.scratch)
    if left:
        raise ProviderStartError(f"could not remove volumes: {'; '.join(left)}")
    return await collect(layer for m in mounts for layer in m.stack)


async def _inspected(kind: str, names: Sequence[str]) -> list[dict[str, object]]:
    """What ``docker <kind> inspect`` finds of ``names``, less those another process removed
    since they were listed."""
    if not names:
        return []
    code, out, err = await run("docker", kind, "inspect", *names, timeout=120)
    errors = [line for line in err.splitlines() if line.strip()]
    if code != 0 and not all("no such" in line.lower() for line in errors):
        raise ProviderStartError(f"docker {kind} inspect: {err.strip()}")
    found = json.loads(out) if out.strip() else []
    assert isinstance(found, list)
    return found


async def collect(layers: Iterable[str]) -> set[str]:
    """Remove each of ``layers`` that no snapshot and no view stacks any more; the Sandboxes
    whose disks held one it removed."""
    used: set[str] = set()
    images = await _docker("image", "ls", "-q", "--no-trunc", "--filter", f"label={LAYERS_LABEL}")
    for image in await _inspected("image", list(dict.fromkeys(images.split()))):
        labels = (image.get("Config") or {}).get("Labels") or {}  # type: ignore[union-attr]
        if root := labels.get(ROOT_LABEL):
            used.add(root)
        used.update(
            layer for stack in decode(labels.get(LAYERS_LABEL)).values() for layer in stack.layers
        )
    views = await _docker("volume", "ls", "-q", "--filter", f"label={LOWERS_LABEL}")
    for view in await _inspected("volume", views.split()):
        lowers = _decoded((view.get("Labels") or {}).get(LOWERS_LABEL)) or []  # type: ignore[union-attr]
        assert isinstance(lowers, list)
        used.update(lowers)
    unused = [layer for layer in dict.fromkeys(layers) if layer not in used]
    held = set()
    for volume in await _inspected("volume", unused):
        options, labels = volume.get("Options") or {}, volume.get("Labels") or {}
        if options.get("o") == "bind" and VOLUME_LABEL in labels:  # type: ignore[union-attr,operator]
            held.add(str(labels[VOLUME_LABEL]))  # type: ignore[index]
    left = await _remove(unused)
    if left:
        raise ProviderStartError(f"could not remove volume layers: {'; '.join(left)}")
    return held
