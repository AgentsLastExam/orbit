"""Volumes of Docker Sandboxes.

A Sandbox's volumes are Docker volumes of their own: each of its volume candidates that is a
directory in its image, which Docker fills with what the image holds there as the container
first mounts it, and, in a Sandbox that runs a container engine, the engine's storage. A
snapshot keeps each as the top of the stack of layers it records for its path. A Sandbox the
snapshot serves mounts, of a candidate, an overlay view of that stack under an empty layer of
its own, so that what it writes reaches no other Sandbox, and saving it puts that layer on
top; of an engine's storage, a copy, as an overlay view hides the whiteouts of the engine's
own layers and refuses new ones. A stack about to grow past :data:`MAX_LAYERS` is copied into
one layer instead. A layer goes once no snapshot and no view stacks it.

A Sandbox with a disk of its own (disk.py) holds what it writes to its volumes on that disk: each
volume that does is a bind of a directory of the disk, which the disk's helper fills with what
the image holds at its path, as Docker would, or with the layer of an engine's storage it
copies, and a view's upper and work directories are two of its directories, which an overlay
needs on one mount. A snapshot keeps such a layer where it is, on the disk, which stays while a
snapshot or a view stacks a layer of it. What a Sandbox without one writes to its volumes is
measured from outside it, by its meter (storage.py), which mounts them.

A rootless gVisor Sandbox, whose disk is a FUSE mount, writes none of its volumes but an engine's
storage there: gVisor overlays each of the others, its file store on the disk. A fresh one is a
volume Docker fills from the image, its lower; a booted one a view that only reads its stack: a
bind of its one layer, or a read-only kernel overlay of its layers. Its snapshot exports what
gVisor's overlay holds of each as one more layer (``runsc tar --mount``), on the Host's own
filesystem.
"""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from orbit.core.errors import ProviderCapabilityError, ProviderStartError
from orbit.run import HELPER_RUNTIME
from orbit.run.process import run

if TYPE_CHECKING:
    from orbit.run.providers.docker.disk import Disk

__all__ = [
    "MAX_LAYERS",
    "Mount",
    "Root",
    "Stack",
    "collect",
    "decode",
    "directories",
    "freeze",
    "layer",
    "mount",
    "remove",
]

#: On every volume made for a Sandbox: the Sandbox it was made for.
VOLUME_LABEL = "orbit.volume"
#: On a view: the layers it stacks, which stay while it does.
LOWERS_LABEL = "orbit.volume-lowers"
#: On a snapshot: each path's stack, topmost layer first, and its root's owner and mode.
LAYERS_LABEL = "orbit.volumes"
#: On a container: its mounts, by which its volumes go with it.
MOUNTS_LABEL = "orbit.volume-mounts"
#: The most layers a view stacks: the overlay's options, which name the mount point of each,
#: must fit in one page.
MAX_LAYERS = 60
#: Prints which of the directories it is given are directories, no link on their way.
_DIRECTORIES = (
    "import json,os,sys; print(json.dumps([p for p in sys.argv[1:] "
    "if os.path.realpath(p) == p and os.path.isdir(p)]))"
)
#: Where a layer's files are: the directory of a disk that a volume binds, or its own.
_LOCATION = '{{or (index .Options "device") .Mountpoint}}'
#: Copies one volume into another as a whole, its root's owner and mode included: reflinked
#: where the filesystem can, so that it takes no data's time. An overlay's upper layer keeps
#: what was deleted as whiteouts and a directory that replaced one below it as opaque, an
#: attribute (``trusted.overlay.opaque``) only CAP_SYS_ADMIN reads and writes.
_COPY = "cp -a --reflink=auto /s/. /d/ && chown --reference=/s /d && chmod --reference=/s /d"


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
    owner: str, created: list[str], disk: Disk | None, *, copy: str = "", fill: str = ""
) -> str:
    """A volume that holds what the Sandbox writes: on its disk, if it has one, which holds a
    copy of the layer ``copy`` there, or of what the image holds at ``fill``, where one is
    named, as Docker would otherwise fill it."""
    if disk is None:
        return await _create(owner, created)
    name = _name()
    disk.hold(name, copy=await _location(copy) if copy else "", fill=fill)
    return await _create(owner, created, *_bound(disk, name), name=name)


async def _copy(source: str, target: str, helper: str) -> None:
    await _docker(
        "run", "--rm", *HELPER_RUNTIME, "--network", "none", "--cap-add", "SYS_ADMIN",
        "-v", f"{source}:/s:ro", "-v", f"{target}:/d", "--entrypoint", "sh", helper,
        "-c", _COPY, timeout=3600,
    )  # fmt: skip


async def mount(
    owner: str,
    *,
    fresh: Sequence[str] = (),
    engines: Sequence[str] = (),
    stacks: Mapping[str, Stack] | None = None,
    helper: str,
    disk: Disk | None = None,
) -> tuple[Mount, ...]:
    """A Sandbox's volumes: of its own at the candidates ``fresh`` and the engine paths
    ``engines``, or, from a snapshot's ``stacks``, a view of each candidate's and a copy of
    each engine's, an engine path the snapshot lacks being of its own too. What they hold of
    the Sandbox's writes is on its ``disk``, when it has one, which makes their directories,
    fills and copies as it is laid."""
    created: list[str] = []
    mounts: list[Mount] = []
    overlaid = disk is not None and disk.kind == "fuse"
    try:
        for path, stack in (stacks or {}).items():
            if stack.copied:
                if path not in engines:
                    continue
                volume = await _writable(owner, created, disk, copy=stack.layers[0])
                if disk is None:
                    await _copy(stack.layers[0], volume, helper)
                mounts.append(Mount(path, volume, copied=True, restored=True))
                continue
            if len(stack.layers) >= MAX_LAYERS:
                raise ProviderCapabilityError(
                    f"the volume at {path} stacks {len(stack.layers)} layers, "
                    "more than a view takes"
                )
            if overlaid:
                # gVisor's overlay holds what the Sandbox writes: the view only reads the stack.
                view = await _view(owner, created, stack.layers)
                mounts.append(Mount(path, view, stack.layers, root=stack.root, overlaid=True))
                continue
            lowers = [await _location(volume) for volume in stack.layers]
            if disk is None:
                upper = await _create(owner, created)
                work = await _create(owner, created)
                upper_dir, work_dir = await _mountpoint(upper), await _mountpoint(work)
            else:
                disk.reads(*lowers)
                # Both on the disk's own mount, which the overlay needs them on.
                upper, work = _name(), ""
                upper_dir, work_dir = disk.hold(upper), disk.hold(f"{upper}.work")
                await _create(owner, created, *_bound(disk, upper), name=upper)
            options = f"lowerdir={':'.join(lowers)},upperdir={upper_dir},workdir={work_dir}"
            view = await _create(
                owner, created,
                "--driver", "local", "--opt", "type=overlay", "--opt", "device=overlay",
                "--opt", f"o={options}", "--label", f"{LOWERS_LABEL}={encode(list(stack.layers))}",
            )  # fmt: skip
            mounts.append(Mount(path, view, stack.layers, upper, work, stack.root))
        mounted = {m.path for m in mounts}
        filled = disk is not None
        for path in fresh if stacks is None else ():
            if overlaid:
                mounts.append(Mount(path, await _create(owner, created), overlaid=True))
                continue
            volume = await _writable(owner, created, disk, fill=path)
            mounts.append(Mount(path, volume, restored=filled))
        for path in engines:
            if path not in mounted:
                volume = await _writable(owner, created, disk, fill=path)
                mounts.append(Mount(path, volume, copied=True, restored=filled))
    except BaseException:
        await _remove(reversed(created))
        raise
    return tuple(mounts)


async def freeze(
    owner: str,
    mounts: Sequence[Mount],
    roots: Mapping[str, Root],
    helper: str,
    exported: Mapping[str, str] | None = None,
) -> str:
    """The label of a snapshot of a stopped Sandbox's ``mounts``, which keeps each mount's top
    layer where it is, on its stack: of an overlaid mount, the layer ``exported`` holds of what
    it wrote (:func:`layer`). A stack that would pass :data:`MAX_LAYERS` is kept as one layer
    instead, a copy of what a view of it holds."""
    created: list[str] = []
    views: list[str] = []
    stacks: dict[str, Stack] = {}
    try:
        for m in mounts:
            if m.copied:
                stacks[m.path] = Stack((m.top,), roots[m.path], copied=True)
                continue
            layers = ((exported or {})[m.path], *m.stack) if m.overlaid else m.stack
            if len(layers) >= MAX_LAYERS:
                view = await _view(owner, views, layers) if m.overlaid else m.volume
                merged = await _create(owner, created)
                await _copy(view, merged, helper)
                layers = (merged,)
            stacks[m.path] = Stack(layers, roots[m.path])
    except BaseException:
        await _remove(reversed(created))
        raise
    finally:
        await _remove(views)
    return _label(stacks)


async def _view(owner: str, created: list[str], layers: Sequence[str]) -> str:
    """A volume that only reads ``layers``, topmost first: a bind of one, or a read-only kernel
    overlay of several, which reads their opaque directories' marks in the user namespace
    (``userxattr``), where a rootless daemon keeps them."""
    lowers = [await _location(layer) for layer in layers]
    options = (
        ("type=none", "o=bind,ro", f"device={lowers[0]}")
        if len(lowers) == 1
        else ("type=overlay", "device=overlay", f"o=ro,userxattr,lowerdir={':'.join(lowers)}")
    )
    return await _create(
        owner, created, "--driver", "local", *(part for opt in options for part in ("--opt", opt)),
        "--label", f"{LOWERS_LABEL}={encode(list(layers))}",
    )  # fmt: skip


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
