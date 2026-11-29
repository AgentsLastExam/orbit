"""A Sandbox's own disk under a rootful Docker daemon.

Docker gives a container no writable layer of a fixed size: its containerd image store accepts
``--storage-opt size`` and ignores it, and its classic ``overlay2`` driver honours it only on
xfs mounted with ``pquota``. So a Sandbox gets a disk of its own: a sparse ext4 image in a
Docker volume of its own, which one run of a privileged helper, between ``docker create`` and
``docker start``, makes, mounts on the Host and lays over the container's writable layer, with
a directory on it for each of its volumes (volumes.py), holding what the image has at the
volume's path or the layer a snapshot copies onto it. Its root and its volumes then share one
disk, which ``df`` shows and which fails a write past it with ENOSPC, as a machine's does,
while ``docker commit`` and the daemon's count read the layer where they always do.

The helper sees the Host's paths at the same paths, its mounts propagating to the Host's mount
namespace, where the daemon finds them; its loop device reads the image with direct I/O, so
that what the Sandbox writes is cached once, in its own memory.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from orbit.core.errors import ProviderCapabilityError, ProviderStartError
from orbit.run import HELPER_RUNTIME
from orbit.run.process import run
from orbit.run.providers import storage

__all__ = ["DISK_PREFIX", "Disk", "Store", "store"]

#: A disk's volume is named after its Sandbox: ``orbit-disk-<sandbox id>``.
DISK_PREFIX = "orbit-disk-"
#: The label a disk's volume carries, its Sandbox's id: volumes of a Sandbox's own
#: (``orbit.volume``) are another kind, which a snapshot may keep.
DISK_LABEL = "orbit.disk"

#: Make the disk and lay it over the container's writable layer, once Docker made the container
#: and before it starts. It refuses a Host whose filesystem has less free than Orbit keeps. It
#: mounts the container's image read-only and sizes the disk once, for its room and what it
#: copies on: each volume's path in the image, as Docker would fill the volume, and each layer a
#: snapshot copies onto it; a path that passes through a link is left out, as it would lead out
#: of the image. ext4 without blocks for root, who is the agent's root too, mounted with direct
#: I/O and discards, so that what the Sandbox deletes goes back to the Host. It records what the
#: disk holds then, and the layer before the disk's ``layer`` directory is bound over it: one
#: mount, so that the overlay's upper and work directories, which must share one, do. The
#: image's layers are mounted by ``mount(2)``, as Docker mounts them: util-linux 2.41's
#: fd-based mount refuses them.
_LAY = r"""
set -eu
root=$1 base=$2 share=$3 keep=$4 layer=$5 address=$6 namespace=$7 snapshotter=$8
container=$9
shift 9
cd "$root"
host=$(df -B1M --output=avail . | tail -n 1)
if [ "$host" -lt "$keep" ]; then
  echo "$host" >&2
  exit 28
fi
if [ -z "$layer" ]; then
  mounts=$(ctr --address "$address" -n "$namespace" snapshots --snapshotter "$snapshotter" \
    mounts /x "$container" | tr ', ' '\n\n')
  layer=$(printf '%s\n' "$mounts" | sed -n 's|^upperdir=\(.*\)/fs$|\1|p')
  if [ -z "$layer" ]; then
    echo "containerd names no writable layer of $container" >&2
    exit 1
  fi
  lower=$(printf '%s\n' "$mounts" | sed -n 's|^lowerdir=||p' | sed "s|${layer%/*}/||g")
else
  lower=$(cat "$layer/lower")
fi
mkdir -p /image
(cd "${layer%/*}" && LIBMOUNT_FORCE_MOUNT2=always mount -t overlay overlay \
  -o "ro,lowerdir=$lower" /image)
in_image() {
  rest=${1#/} found=/image
  while [ -n "$rest" ]; do
    part=${rest%%/*}
    if [ "$part" = "$rest" ]; then rest=; else rest=${rest#*/}; fi
    if [ "$part" = .. ]; then return 1; fi
    found=$found/$part
    if [ -L "$found" ]; then return 1; fi
  done
  [ -d "$found" ]
}
extra=0 position=0
for argument do
  if [ $(( position % 3 )) = 1 ] && [ -n "$argument" ]; then
    extra=$(( extra + $(du -s -B1M "$argument" | cut -f1) ))
  elif [ $(( position % 3 )) = 2 ] && [ -n "$argument" ] && in_image "$argument"; then
    extra=$(( extra + $(du -s -B1M "/image$argument" | cut -f1) ))
  fi
  position=$(( position + 1 ))
done
truncate -s "$(( base + extra + extra / share ))M" disk.img
mkfs.ext4 -q -F -m 0 -E lazy_itable_init=1,lazy_journal_init=1 disk.img
mkdir -p mnt
mount -o loop,discard disk.img mnt
losetup --direct-io=on "$(findmnt -n -o SOURCE mnt)"
mkdir -p mnt/layer mnt/volumes
while [ $# -gt 0 ]; do
  directory=mnt/volumes/$1 source=$2
  if [ -z "$source" ] && [ -n "$3" ] && in_image "$3"; then
    source=/image$3
  fi
  mkdir -p "$directory"
  if [ -n "$source" ]; then
    cp -a --reflink=auto "$source/." "$directory/"
    chown --reference="$source" "$directory" && chmod --reference="$source" "$directory"
  fi
  shift 3
done
umount /image
cp -a "$layer/." mnt/layer/
df -B1M --output=used mnt | tail -n 1 > laid
printf '%s' "$layer" > layer
mount --bind mnt/layer "$layer"
df -B1M --output=size,avail mnt | tail -n 1
"""

#: What it holds over what it held as it was laid, in MiB.
_WRITTEN = r"""
set -eu
echo $(( $(df -B1M --output=used "$1/mnt" | tail -n 1) - $(cat "$1/laid") ))
"""

#: Unmount the disk from the writable layer, if laid there, and from its own directory.
_UNMOUNT = r"""
set -u
root=$1
layer=$(cat "$root/layer" 2>/dev/null || true)
if [ -n "$layer" ] && mountpoint -q "$layer"; then
  umount "$layer" || umount -l "$layer"
fi
if mountpoint -q "$root/mnt"; then
  umount "$root/mnt" || umount -l "$root/mnt"
fi
"""

#: The storage of a rootful daemon whose containers have a writable layer of their own, an
#: upper and a work directory over the image's layers, which a disk can be laid over: zfs,
#: btrfs, vfs and containerd's native snapshotter give a container a copy or clone of the
#: image instead.
OVERLAY_DRIVERS = ("overlay2",)
OVERLAY_SNAPSHOTTERS = ("overlayfs",)
#: How ``ctr plugins ls -d`` names a snapshotter's directory.
_SNAPSHOTTER_ROOT = re.compile(r"^\s*root\s+(\S+)\s*$", re.MULTILINE)


@dataclass(frozen=True)
class Store:
    """Where a rootful daemon keeps its writable layers: under its classic graph driver, which
    names each container's, or under its containerd image store, whose snapshotter containerd
    names one through its client."""

    root: str
    """The daemon's data directory, which holds its volumes and a classic driver's layers."""
    snapshotter: str | None = None
    """The containerd snapshotter of the image store; None for a classic graph driver."""
    containerd: str = ""
    """containerd's socket, for the image store."""
    namespace: str = ""
    """The containerd namespace of the daemon's containers."""
    layers: str = ""
    """The directory of the snapshotter's snapshots, for the image store; the data directory
    holds a classic driver's."""


async def _docker(*args: str, timeout: float = 120) -> tuple[int, str, str]:
    return await run("docker", *args, timeout=timeout)


async def store(helper: str) -> Store:
    """Where the daemon keeps its writable layers, as it says; under the containerd store, as
    containerd says through its client in ``helper``."""
    code, raw, stderr = await _docker("info", "--format", "{{json .}}", timeout=60)
    if code != 0:
        raise ProviderStartError(f"could not read how Docker stores layers: {stderr.strip()}")
    info = json.loads(raw)
    status = dict(info.get("DriverStatus") or [])
    driver = str(info.get("Driver") or "")
    containerd_store = status.get("driver-type") == "io.containerd.snapshotter.v1"
    if driver not in (OVERLAY_SNAPSHOTTERS if containerd_store else OVERLAY_DRIVERS):
        raise ProviderCapabilityError(
            f"Docker keeps containers' layers with {driver or 'an unnamed driver'}, which gives "
            "a container no writable layer of its own to lay its disk over: a Sandbox needs "
            f"{'the overlayfs snapshotter' if containerd_store else 'the overlay2 driver'} "
            "(providers/README.md#docker-writable-storage)"
        )
    root = str(info["DockerRootDir"])
    if not containerd_store:
        return Store(root=root, layers=root)
    containerd = info.get("Containerd") or {}
    if not (address := str(containerd.get("Address") or "")):
        raise ProviderStartError(
            "Docker uses its containerd image store but names no containerd socket"
        )
    code, out, stderr = await _docker(
        "run", "--rm", *HELPER_RUNTIME, "--network", "none", "-v", f"{address}:{address}",
        "--entrypoint", "ctr", helper, "--address", address, "plugins", "ls", "-d",
        f"type==io.containerd.snapshotter.v1,id=={driver}",
    )  # fmt: skip
    if code != 0 or not (found := _SNAPSHOTTER_ROOT.search(out)):
        raise ProviderStartError(
            f"containerd names no directory of its {driver} snapshotter: {stderr.strip() or out}"
        )
    return Store(
        root=root,
        snapshotter=driver,
        containerd=address,
        namespace=str((containerd.get("Namespaces") or {}).get("Containers") or "moby"),
        layers=found.group(1),
    )


def _parent(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[0] or "/"


class Disk:
    """The disk of the Sandbox ``owner``: the volume ``orbit-disk-<owner>`` holds its image,
    ``disk.img``, and the directory it is mounted at, ``mnt``."""

    def __init__(self, owner: str, store: Store, helper: str) -> None:
        self.owner = owner
        self.volume = f"{DISK_PREFIX}{owner}"
        self._store = store
        self._helper = helper
        self._root: str | None = None
        #: The directories its volumes take on it, each with the volume it copies or the path
        #: in the image it holds what Docker would fill it with, if either.
        self._held: list[tuple[str, str, str]] = []
        #: Whether a helper set out to mount it; None for a disk this process did not make.
        self._mounted: bool | None = None
        #: Its filesystem's size, in MiB, once it is made.
        self.size_mb = 0

    @property
    def root(self) -> str:
        """The disk volume's directory on the Host."""
        assert self._root is not None, "a disk's volume is found before it is used"
        return self._root

    @property
    def mount(self) -> str:
        """Where its filesystem is mounted on the Host."""
        return f"{self.root}/mnt"

    def directory(self, name: str) -> str:
        """The directory on the disk that holds the volume ``name``."""
        return f"{self.mount}/volumes/{name}"

    def hold(self, name: str, *, copy: str = "", fill: str = "") -> str:
        """Have the disk hold the directory of the volume ``name`` once it is laid, holding a
        copy of the volume ``copy`` or of what the image holds at ``fill``, where one is
        named; the directory."""
        self._held.append((name, copy, fill))
        return self.directory(name)

    async def _helper_run(self, script: str, *args: str, timeout: float = 600) -> str:
        """Run ``script`` as root in a privileged helper that sees the daemon's data directory
        and its layers' where the Host does, its mounts there reaching the Host, and, under
        the containerd store, containerd's socket."""
        root = self._store.root.rstrip("/")
        # A directory under the data directory is in its bind already: runc refuses to make a
        # second bind inside it shared.
        layers = self._store.layers.rstrip("/")
        shared = [root] if layers == root or layers.startswith(root + "/") else [root, layers]
        files = (self._store.containerd,) if self._store.snapshotter else ()
        # The Host's /dev, where a loop device the kernel makes for it appears: a container's
        # own /dev holds the nodes that existed as it started.
        volumes = [f"-v={path}:{path}:rshared" for path in shared if path] + [
            f"-v={path}:{path}" for path in ("/dev", *files)
        ]
        code, out, stderr = await _docker(
            "run", "--rm", *HELPER_RUNTIME, "--privileged", "--network", "none",
            "--label", "orbit.managed=true", "--label", f"{DISK_LABEL}={self.owner}",
            *volumes, "--entrypoint", "sh", self._helper, "-c", script, "sh", *args,
            timeout=timeout,
        )  # fmt: skip
        if code == 28:
            raise storage.host_full(self._store.root, (stderr.split() or ["?"])[-1])
        if code != 0:
            raise ProviderStartError(f"the disk of {self.owner}: {stderr.strip() or out.strip()}")
        return out

    async def _mountpoint(self, *volumes: str) -> list[str]:
        code, out, stderr = await _docker(
            "volume", "inspect", "--format", "{{.Mountpoint}}", *volumes, timeout=60
        )
        if code != 0:
            raise ProviderStartError(f"could not find {', '.join(volumes)}: {stderr.strip()}")
        return out.split()

    async def found(self) -> bool:
        """Whether its volume exists, as a Sandbox's of a rootful daemon does; finds it."""
        code, root, _ = await _docker(
            "volume", "inspect", "--format", "{{.Mountpoint}}", self.volume, timeout=60
        )
        if code == 0:
            self._root = root.strip()
        return code == 0

    async def create(self) -> None:
        """Make its volume, which :meth:`lay` fills."""
        code, _, stderr = await _docker(
            "volume", "create", "--label", "orbit.managed=true",
            "--label", f"{DISK_LABEL}={self.owner}", self.volume, timeout=60,
        )  # fmt: skip
        if code != 0:
            raise ProviderStartError(f"could not create {self.volume}: {stderr.strip()}")
        self._mounted = False
        (self._root,) = await self._mountpoint(self.volume)

    async def lay(self, container: str, room_mb: int) -> None:
        """Make the disk, with ``room_mb`` MiB free beside Orbit's reserve and what it holds,
        and lay it over ``container``'s writable layer before the container starts: as a
        classic driver names the layer, or as containerd's snapshotter mounts the container's
        snapshot."""
        layer = identity = ""
        if self._store.snapshotter is None:
            code, raw, stderr = await _docker(
                "container", "inspect", "--format", "{{json .GraphDriver.Data}}", container,
                timeout=60,
            )  # fmt: skip
            upper = (json.loads(raw or "null") or {}).get("UpperDir") if code == 0 else None
            if not upper:
                raise ProviderStartError(
                    f"could not find the writable layer of {container}: {stderr.strip()}"
                )
            layer = _parent(str(upper))
        else:
            code, identity, stderr = await _docker(
                "container", "inspect", "--format", "{{.Id}}", container, timeout=60
            )
            if code != 0:
                raise ProviderStartError(f"could not inspect {container}: {stderr.strip()}")
        copies = [copy for _, copy, _ in self._held if copy]
        sources = dict(zip(copies, await self._mountpoint(*copies), strict=True)) if copies else {}
        held = [
            part for name, copy, fill in self._held for part in (name, sources.get(copy, ""), fill)
        ]
        self._mounted = True
        out = await self._helper_run(
            _LAY, self.root, str(storage.disk_mb(0, room_mb)), str(storage.METADATA_SHARE),
            str(storage.HOST_RESERVE_MB), layer, self._store.containerd, self._store.namespace,
            self._store.snapshotter or "", identity.strip(), *held,
        )  # fmt: skip
        self.size_mb = int(out.split()[-2])

    async def written_mb(self) -> int:
        """What it holds over what it held as it was laid, in MiB."""
        return max(0, int((await self._helper_run(_WRITTEN, self.root)).split()[-1]))

    async def remove(self) -> None:
        """Unmount it from the Host, from its writable layer and its own directory, and
        remove its volume. Idempotent: a disk already gone is left alone, and one this process
        made but never set out to mount holds nothing mounted."""
        code, root, _ = await _docker(
            "volume", "inspect", "--format", "{{.Mountpoint}}", self.volume, timeout=60
        )
        if code != 0:
            return
        self._root = root.strip()
        if self._mounted is not False:
            await self._helper_run(_UNMOUNT, self.root, timeout=300)
        code, _, stderr = await _docker("volume", "rm", self.volume, timeout=300)
        if code != 0 and "no such volume" not in stderr.lower():
            raise ProviderStartError(f"could not remove {self.volume}: {stderr.strip()}")
