"""A Sandbox's own disk, which its root and its volumes share.

Docker gives a container no writable layer of a fixed size: its containerd image store accepts
``--storage-opt size`` and ignores it, and its classic ``overlay2`` driver honours it only on
xfs mounted with ``pquota``. So a Sandbox gets a disk of its own in a Docker volume of its own,
which one script, between ``docker create`` and ``docker start``, makes, sizes once and lays
over the container's writable layer, with a directory on it for each of its volumes
(volumes.py), holding what the image has at the volume's path or the layer a snapshot copies
onto it. Its root and its volumes then share one disk, which ``df`` shows and which fails a
write past it with ENOSPC, as a machine's does, and the daemon sees the layer where it expects it.

Under a rootful daemon the disk is a sparse ext4 image (:class:`Disk`), which a privileged
helper makes and mounts on the Host, its mounts propagating to the Host's mount namespace,
where the daemon finds them; its loop device reads the image with direct I/O, so that what the
Sandbox writes is cached once, in its own memory. Under a rootless daemon, which mounts no
disk, it is a directory served by Orbit's quota passthrough FUSE server, ptq (:class:`FuseDisk`),
which the script mounts in rootlesskit's namespaces, where the daemon finds it; the server then
runs in the Sandbox's cgroup, which is charged with the page cache of what it writes.

A snapshot keeps the layers of its volumes where they are, so a disk stays, holding those
alone, while a volume binds a directory of it; a Sandbox that views or copies one mounts an
image disk again where a reboot unmounted it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import uuid
from dataclasses import dataclass
from pathlib import Path

from orbit.core.errors import ProviderCapabilityError, ProviderStartError
from orbit.run import HELPER_RUNTIME
from orbit.run.process import run
from orbit.run.providers import storage
from orbit.run.providers.docker.volumes import VOLUME_LABEL, bind_mount

__all__ = ["DISK_PREFIX", "Disk", "FuseDisk", "Store", "store"]

#: A disk's volume is named after its Sandbox: ``orbit-disk-<sandbox id>``.
DISK_PREFIX = "orbit-disk-"
#: The label a disk's volume carries, its Sandbox's id: volumes of a Sandbox's own
#: (``orbit.volume``) are another kind, which a snapshot may keep.
DISK_LABEL = "orbit.disk"
#: The absolute path of an external disk image on the daemon Host, fixed at volume creation.
IMAGE_LABEL = "orbit.disk-image"
_DISK_ALLOCATION = "orbit.disk-allocation"
_DISK_LOCATION = (
    '{{.Mountpoint}}\t{{with index .Labels "orbit.disk-image"}}{{.}}{{end}}'
    '\t{{with index .Labels "orbit.disk-allocation"}}{{.}}{{end}}'
    '\t{{with index .Labels "orbit.disk"}}{{.}}{{end}}'
)
_IMAGE_NAME = re.compile(r"orbit-disk-[0-9a-f]{32}\.img")


#: Refuse a filesystem that would receive loop I/O on ZFS, as the daemon's mount namespace
#: sees it: a loop over a ZFS file coincided with a kernel fault in the Host's loop worker
#: (AGENTS.md). findmnt reads the mount itself, so a bind's source name cannot hide it.
_CHECK_BACKING = r"""
check_backing() (
  display=${2:-$1}
  actual=$(realpath -e -- "$1") && mount=$(findmnt -rn -o FSTYPE,SOURCE -T "$actual") ||
    mount=
  # findmnt --raw escapes whitespace in SOURCE. Keep glob characters in that field literal.
  IFS=' ' read -r fs source <<EOF
$mount
EOF
  case "$fs" in
    ''|zfs) ;;
    *) return 0 ;;
  esac
  printf 'Unsafe Docker loop disk backing at %s (filesystem %s, source %s). %s\n' \
    "$display" "${fs:-unknown}" "${source:-unknown}" \
    'A loop over ZFS faulted the Host kernel; set [sandbox.docker] disk_dir for new disks.' >&2
  return 65
)
check_disk_image() {
  [ -f "$1" ] || { echo "Missing or invalid Docker disk image: $1" >&2; return 65; }
  check_backing "$1"
}
check_new_image() {
  if [ -e "$1" ] || [ -L "$1" ]; then
    check_disk_image "$1"
  else
    check_backing "$(dirname -- "$1")" "$1"
  fi
}
check_images() (
  check_new_image "$1" || return
  count=$2
  shift 2
  while [ "$count" -gt 0 ]; do
    check_disk_image "$2" || return
    check_image_identity "$1" "$2" || return
    count=$((count - 1))
    shift 2
  done
)
"""

#: Called under the disk directory's lock. The loop stays open until its ext4 mount
#: takes a reference, so autoclear also releases it if the mount fails.
_LOOP_DISK = r"""
fail_disk() { echo "$*" >&2; exit 1; }
associated() { losetup --list --noheadings --raw --output "$2" --associated "$1"; }
check_source() {
  disk_id=$(associated "$1" MAJ:MIN) || exit 1
  mount_id=$(findmnt -rn -o MAJ:MIN,FSROOT,FSTYPE --mountpoint "$2") || exit 1
  # A shared overlay2 bind can show the same mount twice. Distinct sources still fail.
  mount_id=$(printf '%s\n' "$mount_id" | sort -u) || exit 1
  [ -n "$disk_id" ] && [ "$mount_id" = "$disk_id $3 ext4" ] ||
    fail_disk "$2 is not the expected ext4 mount of $1"
}
check_mount() {
  check_source "$1" "$2" /
  [ "$(associated "$1" DIO,AUTOCLEAR,OFFSET,SIZELIMIT,RO)" = "1 1 0 0 0" ] ||
    fail_disk "$2 is not a direct-I/O autoclear mount of $1"
}
release_image() (
  backing=$1
  devices=$(associated "$backing" NAME)
  if [ -z "$devices" ]; then exit 0; fi
  # A helper killed between allocation and arming autoclear can leave a device of
  # its own. Pin the current association before inspecting or detaching the device.
  for device in $devices; do
    exec 7<"$device"
    current=$(associated "$backing" NAME,AUTOCLEAR)
    if printf '%s\n' "$current" | grep -Fxq "$device 0"; then losetup --detach "$device"; fi
    exec 7<&-
  done
  # Autoclear waits for the last reference, including those in concurrent
  # helpers' mount namespaces. Poll the backing file, never the loop number.
  for delay in 0 0.1 0.2 0.5 1 2 4 8 16; do
    sleep "$delay"
    devices=$(associated "$backing" NAME)
    if [ -z "$devices" ]; then exit 0; fi
  done
  fail_disk "$backing is still attached to $devices; retry cleanup"
)
image_fs_uuid() (
  uuid=$(findmnt -nro UUID -T "$1") && [ -n "$uuid" ] ||
    fail_disk "cannot identify the filesystem UUID of the external disk backing at $1"
  printf '%s\n' "$uuid"
)
check_image_identity() {
  [ -f "$2" ] && [ ! -L "$2" ] || fail_disk "missing or invalid disk image: $2"
  if [ "$2" != "$1/disk.img" ]; then
    inode=$(stat -c %i -- "$2") || exit 1
    actual_uuid=$(image_fs_uuid "$2") || exit 1
    [ "$actual_uuid $inode" = "$(cat "$1/image-id")" ] ||
      fail_disk "unowned external disk image: $2"
  fi
}
mount_disk() (
  backing=$1 target=$2
  if mountpoint -q "$target"; then
    check_mount "$backing" "$target"
    exit
  fi
  # Serialize Orbit's free-device searches, including those for different Sandboxes.
  exec 8</dev/loop-control
  flock 8
  device=$(losetup --find --show --nooverlap --direct-io=on "$backing")
  exec 7<"$device"
  [ "$(associated "$backing" NAME)" = "$device" ] || fail_disk "ambiguous loop for $backing"
  losetup --detach "$device"
  [ "$(associated "$backing" NAME,DIO,AUTOCLEAR,OFFSET,SIZELIMIT,RO)" = "$device 1 1 0 0 0" ] ||
    fail_disk "$device cannot serve $backing with direct I/O and autoclear"
  exec 8<&-
  mount -t ext4 -o discard "$device" "$target"
)
"""

#: Make the disk and lay it over the container's writable layer, once Docker made the container
#: and before it starts. It refuses a Host whose filesystem has less free than Orbit keeps, and
#: mounts again each image disk whose layers the Sandbox reads that is not mounted. It mounts
#: the container's image read-only and sizes the disk once, for its room and what it copies on:
#: each volume's path in the original image, as Docker would fill the volume. A restored
#: upper and changes in a volume occupy the writable budget. A symlink could lead out of the
#: image, so such paths are left out. The disk is ext4 without reserved blocks for root, mounted
#: with direct I/O and discards, so that what the Sandbox deletes goes back to the Host, and the
#: container's writable layer is copied onto it and bound over it: one mount, so that the
#: overlay's upper and work directories, which must share one, do. A FUSE disk is ptq's mount of
#: ``src`` with that quota, ``make`` its command, with ``files`` for gVisor's file stores. It
#: prints the disk's size and free space and the cgroup the script ran in. The image's
#: layers are mounted by ``mount(2)``, as Docker mounts them: util-linux 2.41's fd-based
#: mount refuses them.
_LAY = (
    _CHECK_BACKING
    + _LOOP_DISK
    + r"""
set -eu
root=$1 base=$2 share=$3 keep=$4 layer=$5 address=$6 namespace=$7 snapshotter=$8
container=$9 read=${10} make=${11} options=${12} image=${13} restore=${14}
shift 14
if [ "$make" = loop ]; then
  check_images "$image" "$read" "$@"
  if [ "$image" != "$root/disk.img" ]; then fs_uuid=$(image_fs_uuid "$(dirname "$image")"); fi
fi
cd "$root"
if [ "$make" = loop ]; then
  exec 9<.
  flock 9
  [ . -ef "$root" ] || fail_disk "$root disappeared before setup"
  [ ! -e retiring ] || fail_disk "$root is being removed"
fi
check_room() {
  available=$(df -B1M --output=avail "$1")
  host=$(printf '%s\n' "$available" | tail -n 1)
  if [ "$host" -lt "$keep" ]; then
    echo "$host" >&2
    exit "$2"
  fi
  if [ "$host" -lt "$(( keep + $3 ))" ]; then
    echo "cannot restore $3 MiB on $1: only $host MiB free including the $keep MiB reserve" >&2
    exit 1
  fi
}
check_room "$(dirname "$image")" 28 "$restore"
if [ "$image" != "$root/disk.img" ]; then check_room "$root" 27 0; fi
while [ "$read" -gt 0 ]; do
  other=$1 source_image=$2
  (
    exec 6<"$other"
    flock 6
    [ /proc/self/fd/6 -ef "$other" ] || fail_disk "$other disappeared before remount"
    [ ! -e "$other/retiring" ] || fail_disk "$other is being removed"
    check_image_identity "$other" "$source_image"
    mount_disk "$source_image" "$other/mnt"
  )
  read=$((read - 1))
  shift 2
done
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
mkdir -p image
(cd "${layer%/*}" && LIBMOUNT_FORCE_MOUNT2=always mount -t overlay overlay \
  -o "ro,lowerdir=$lower$options" "$root/image")
in_image() {
  rest=${1#/} found=$root/image
  while [ -n "$rest" ]; do
    part=${rest%%/*}
    if [ "$part" = "$rest" ]; then rest=; else rest=${rest#*/}; fi
    if [ "$part" = .. ]; then return 1; fi
    found=$found/$part
    if [ -L "$found" ]; then return 1; fi
  done
  [ -d "$found" ]
}
measure_copies() {
  extra_bytes=0 copy_bytes=0
  while [ "$#" -gt 0 ]; do
    # Size the guest disk for the image's original volume contents.
    bytes=0
    if [ -n "$3" ] && in_image "$3"; then
      usage=$(du -s -B1 -- "image$3")
      bytes=${usage%%[[:space:]]*}
      extra_bytes=$(( extra_bytes + bytes ))
    fi
    # On the Host, count the allocated blocks we will actually copy. A
    # snapshot can have deleted or replaced any of the original files.
    if [ -n "$2" ]; then
      usage=$(du -s -B1 -- "$2")
      bytes=${usage%%[[:space:]]*}
    fi
    copy_bytes=$(( copy_bytes + bytes ))
    shift 3
  done
}
measure_copies "$@"
extra=$(( (extra_bytes + 1048575) / 1048576 ))
copies=$(( (copy_bytes + 1048575) / 1048576 ))
# The saved charge checked above already includes writes in these copies.
if [ "$copies" -gt "$restore" ]; then check_room "$(dirname "$image")" 28 "$copies"; fi
size=$(( base + extra + extra / share ))
mkdir -p mnt
if [ "$make" = loop ]; then
  # Refuse any existing file, even one named by a reused volume. Only this allocation's
  # inode can be removed on cleanup.
  if [ -e "$image" ] || [ -L "$image" ] || ! (umask 077; set -C; : > "$image"); then
    echo "refusing to replace existing disk image $image" >&2; exit 1
  fi
  if [ "$image" != "$root/disk.img" ]; then
    inode=$(stat -c %i -- "$image")
    printf '%s %s\n' "$fs_uuid" "$inode" > image-id
  fi
  truncate -s "${size}M" "$image"
  mkfs.ext4 -q -F -m 0 -E lazy_itable_init=1,lazy_journal_init=1 "$image"
  mount_disk "$image" "$root/mnt"
  mkdir -p mnt/layer
else
  mkdir -p src
  $make "$size" src mnt
  mkdir -p mnt/files
fi
mkdir -p mnt/volumes
if [ "$make" = loop ]; then
  cp -a "$layer/." mnt/layer/
  printf '%s' "$layer" > layer
fi
# Mark the disk as laid even if the boot never reaches guestd.
touch laid
while [ $# -gt 0 ]; do
  directory=mnt/volumes/$1 source=$2
  if [ -z "$1" ]; then
    # Only the raw upper belongs to the restored root. The lower chain,
    # Docker init layer and overlay workdir are those of this container.
    directory=mnt/layer/diff
    if [ -n "$snapshotter" ]; then directory=mnt/layer/fs; fi
    # Docker may already have made the working directory on this fresh disk.
    rm -rf -- "$directory"
  fi
  if [ -z "$source" ] && [ -n "$3" ] && in_image "$3"; then
    source=image$3
  fi
  mkdir -p "$directory"
  if [ -n "$source" ]; then
    cp -a --reflink=auto "$source/." "$directory/"
    chown --reference="$source" "$directory" && chmod --reference="$source" "$directory"
  fi
  shift 3
done
umount image
if [ -e layer ]; then mount --bind mnt/layer "$layer"; fi
echo "$(df -B1M --output=size,avail mnt | tail -n 1) cgroup=$(sed -n 's/^0:://p' /proc/self/cgroup)"
"""
)

#: The initial boot's baseline and the blocks in use now, both in bytes.
_WRITTEN = r"""
set -eu
cat "$1/laid"
df -B1 --output=used "$1/mnt" | tail -n 1
"""

#: Unmount the disk from the writable layer, if laid there, and from its own directory; or,
#: given the volumes that still bind directories of it,
#: delete all else it holds instead, which a FUSE disk then keeps where its mount was. A dead
#: FUSE mount fails a ``stat``, so its mount table says what is mounted.
_UNMOUNT = (
    _LOOP_DISK
    + r"""
set -eu
root=$1 kind=$2 image=$3
shift 3
# A dead FUSE mount cannot be stat'ed. findmnt reads the namespace's mount table.
mounted() { findmnt -rn --nocanonicalize --mountpoint "$1" >/dev/null; }
mounted / || fail_disk "cannot read the disk helper's mount table; retry cleanup"
unmount() {
  if mounted "$1"; then
    if [ "$kind" = fuse ]; then umount "$1" || umount -l "$1"; else umount "$1"; fi
    if mounted "$1"; then fail_disk "$1 is still mounted"; fi
  fi
}
if [ "$kind" = loop ]; then
  exec 9<"$root"
  # A helper that reopens the disk, or mounts it again for another Sandbox, holds the lock
  # for seconds. Wait for it rather than fail the episode's teardown.
  flock -w 30 9 || fail_disk "$root has an active disk helper; retry cleanup"
  # A helper killed between creating an external image and recording it leaves it empty.
  if [ "$image" != "$root/disk.img" ] && [ ! -e "$root/image-id" ] &&
    [ -f "$image" ] && [ ! -L "$image" ] && [ ! -s "$image" ]; then
    :
  elif [ -e "$image" ] || [ -L "$image" ]; then
    check_image_identity "$root" "$image"
  fi
  if [ $# -eq 0 ]; then : > "$root/retiring"; fi
fi
layer=
if [ -e "$root/layer" ]; then layer=$(cat "$root/layer"); fi
if [ -n "$layer" ] && mounted "$layer"; then
  if [ "$kind" = loop ]; then
    check_source "$image" "$layer" /layer
    # Docker export can leave the stopped container's merged view on its layer.
    unmount "$layer/merged"
  fi
  unmount "$layer"
fi
unmount "$root/image"
files=$root/mnt
if [ "$kind" = fuse ]; then
  unmount "$root/mnt"
  files=$root/src
elif [ $# -eq 0 ]; then
  if mounted "$root/mnt"; then check_source "$image" "$root/mnt" /; fi
  unmount "$root/mnt"
  if [ -e "$image" ]; then
    # Autoclear can outlive the mount (e.g. another namespace still holds it). A
    # recycled loop number proves nothing; query the backing file's device and inode.
    release_image "$image"
  elif [ ! -e "$root/detached" ] &&
    { [ -e "$root/image-id" ] || [ -e "$root/laid" ] || [ -e "$root/layer" ]; }; then
    fail_disk "missing $image; cannot verify loop detachment"
  fi
  : > "$root/detached"
  if [ "$image" != "$root/disk.img" ]; then rm -f -- "$image"; fi
elif mounted "$root/mnt"; then
  check_mount "$image" "$root/mnt"
else
  # A reboot unmounts a retained disk; its layers still live in the image.
  exit 0
fi
if [ $# -eq 0 ]; then
  exit 0
fi
if [ ! -d "$files/volumes" ]; then exit 0; fi
rm -rf "$files/layer"
for directory in "$files"/volumes/*; do
  held=
  for name do
    if [ "${directory##*/}" = "$name" ]; then held=1; fi
  done
  if [ -z "$held" ]; then rm -rf "$directory"; fi
done
if [ "$kind" = fuse ]; then
  rmdir "$root/mnt" && mv "$root/src" "$root/mnt"
fi
"""
)

#: Upper bound on unmounting a disk: Linux 6.12's ``inode_switch_wbs`` worker can hold every
#: unmount on the Host for minutes (AGENTS.md).
UNMOUNT_SEC = 1800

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


async def store(helper: str, *, rootless: bool = False) -> Store:
    """Where the daemon keeps its writable layers, as it says; under the containerd store, as
    containerd says through its client in ``helper``, which a ``rootless`` daemon's Sandboxes
    cannot reach."""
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
    if rootless:
        raise ProviderCapabilityError(
            "a rootless Docker daemon gives a Sandbox a disk only with the overlay2 driver, "
            "not its containerd image store (providers/README.md#docker-writable-storage)"
        )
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


#: Where a disk holds its volumes' directories, below its volume's directory.
_VOLUMES = "/mnt/volumes/"


def _parent(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[0] or "/"


class Disk:
    """The disk of the Sandbox ``owner`` under a rootful daemon: the volume
    ``orbit-disk-<owner>`` holds its image, ``disk.img``, and the directory it is mounted at,
    ``mnt``."""

    #: What :data:`_UNMOUNT` takes it for.
    kind = "loop"

    def __init__(self, owner: str, store: Store, helper: str, *, disk_dir: str = "") -> None:
        self.owner = owner
        self.volume = f"{DISK_PREFIX}{owner}"
        self.store = store
        self._helper = helper
        self._disk_dir = disk_dir
        self._external = ""
        self._allocation: str | None = None
        self._source_images: dict[str, str] = {}
        self._root: str | None = None
        #: The directories its volumes take on it, each with the directory it copies or the
        #: path in the image it holds what Docker would fill it with, if either.
        self._held: list[tuple[str, str, str]] = []
        #: The disks of other Sandboxes whose layers it reads, which must be mounted.
        self._read: set[str] = set()
        #: Whether a helper set out to mount it; None for a disk this process did not make.
        self._mounted: bool | None = None
        #: The cgroup it was laid in, which a FUSE disk's server stays in until it is moved.
        self._cgroup = ""
        #: Its filesystem's size, in MiB, once it is made.
        self.size_mb = 0
        self.baseline_bytes = 0

    def of(self, owner: str) -> Disk:
        """The disk of the Sandbox ``owner``, of the same kind."""
        return Disk(owner, self.store, self._helper, disk_dir=self._disk_dir)

    @property
    def root(self) -> str:
        """The disk volume's directory on the Host."""
        assert self._root is not None, "a disk's volume is found before it is used"
        return self._root

    @property
    def backing_dir(self) -> str:
        """Where a new image goes on the daemon Host, for checking its backing filesystem."""
        return self._disk_dir or f"{self.store.root.rstrip('/')}/volumes"

    @property
    def image(self) -> str:
        """The image's absolute path on the daemon Host, as recorded by its volume."""
        return self._external or f"{self.root}/disk.img"

    @staticmethod
    def _helper_image(external: str, root: str) -> str:
        """Where a helper sees the image; its private bind needs no mount propagation."""
        if not external:
            return f"{root}/disk.img"
        name = Path(external).name
        if not Path(external).is_absolute() or not _IMAGE_NAME.fullmatch(name):
            raise ProviderStartError(f"invalid external disk image in Docker volume: {external}")
        return f"/orbit-disk-images/{name}/{name}"

    @property
    def mount(self) -> str:
        """Where its filesystem is mounted, as the daemon sees it."""
        return f"{self.root}/mnt"

    def directory(self, name: str) -> str:
        """The directory on the disk that holds the volume ``name``."""
        return f"{self.mount}/volumes/{name}"

    def hold(self, name: str, *, copy: str = "", fill: str = "") -> str:
        """Have the disk hold the directory of the volume ``name`` once it is laid, holding a
        copy of the directory ``copy`` or of what the image holds at ``fill``, where one is
        named; the directory."""
        self._held.append((name, copy, fill))
        self.reads(copy)
        return self.directory(name)

    async def freeze_root(self, name: str) -> None:
        """Keep the stopped container's upper as a layer on its disk, without copying it.

        The Docker daemon owns the layer directory and its workdir. Only its diff moves
        into the snapshot. Both directories are on this disk, so the rename is atomic.
        """
        await self._run(
            _LOOP_DISK
            + r"""
set -eu
exec 9<"$1"
flock 9
check_mount "$2" "$1/mnt"
source=$1/mnt/layer/$3
mv -T "$source" "$1/mnt/volumes/$4"
mkdir "$source"
""",
            self.root,
            self._helper_image(self._external, self.root),
            "fs" if self.store.snapshotter else "diff",
            name,
        )

    def reads(self, *directories: str) -> None:
        """Have the disk of another Sandbox that holds any of ``directories`` mounted as this
        one is laid."""
        self._read.update(d.split(_VOLUMES)[0] for d in directories if _VOLUMES in d)

    async def _run(
        self, script: str, *args: str, timeout: float = 600, scoped: bool = False
    ) -> str:
        """Run ``script`` as root in a privileged helper that sees the daemon's data directory
        and its layers' where the Host does, its mounts there reaching the Host, and, under
        the containerd store, containerd's socket."""
        root = self.store.root.rstrip("/")
        # A directory under the data directory is in its bind already: runc refuses to make a
        # second bind inside it shared.
        layers = self.store.layers.rstrip("/")
        shared = [root] if layers == root or layers.startswith(root + "/") else [root, layers]
        files = (self.store.containerd,) if self.store.snapshotter else ()
        # The Host's /dev, where a loop device the kernel makes for it appears: a container's
        # own /dev holds the nodes that existed as it started.
        volumes = [f"-v={path}:{path}:rshared" for path in shared if path] + [
            f"-v={path}:{path}" for path in ("/dev", *files)
        ]
        external = {self._external}
        if scoped:
            external.update(self._source_images.values())
        for image in sorted(external - {""}):
            target = _parent(self._helper_image(image, ""))
            # --mount fails for a missing source on a remote daemon; -v silently creates it.
            source = _parent(image).replace('"', '""')
            volumes.extend(("--mount", f'type=bind,"src={source}",dst={target}'))
        helper = f"orbit-disk-helper-{uuid.uuid4().hex}"
        try:
            code, out, stderr = await _docker(
                "run", "--rm", "--name", helper, *HELPER_RUNTIME, "--privileged",
                "--network", "none", "--label", "orbit.managed=true",
                "--label", f"{DISK_LABEL}={self.owner}",
                *volumes, "--entrypoint", "sh", self._helper, "-c", script, "sh", *args,
                timeout=timeout,
            )  # fmt: skip
        except (ProviderStartError, asyncio.CancelledError):
            # Killing the Docker CLI does not stop the helper in the daemon.
            with contextlib.suppress(ProviderStartError):
                await asyncio.shield(_docker("rm", "-f", helper, timeout=30))
            raise
        if code:
            # Report daemon paths even when a snapshot came from another disk directory.
            detail = stderr.strip() or out.strip()
            for image in external - {""}:
                target = _parent(self._helper_image(image, ""))
                detail = detail.replace(target, _parent(image).rstrip("/"))
            stderr = detail
        return self._ran(code, out, stderr)

    def _ran(self, code: int, out: str, stderr: str) -> str:
        if code == 65:
            raise ProviderCapabilityError(stderr.strip() or out.strip())
        if code in {27, 28}:
            raise storage.host_full(
                _parent(self._external) if code == 28 and self._external else self.store.root,
                (stderr.split() or ["?"])[-1],
            )
        if code != 0:
            raise ProviderStartError(f"the disk of {self.owner}: {stderr.strip() or out.strip()}")
        return out

    async def found(self) -> bool:
        """Find the volume and its persisted image, including after reconfiguration."""
        code, out, stderr = await _docker(
            "volume", "inspect", "--format", _DISK_LOCATION, self.volume, timeout=60
        )
        if code:
            if "no such volume" in stderr.lower():
                return False
            raise ProviderStartError(f"could not inspect {self.volume}: {stderr.strip()}")
        root, external, allocation, owner = out.rstrip("\n").split("\t")
        if owner != self.owner:
            raise ProviderStartError(f"{self.volume} is not a disk owned by {self.owner}")
        if self._allocation is not None and self._allocation != allocation:
            raise ProviderStartError(f"Docker reused the name of disk volume {self.volume}")
        if self._root is not None and (root != self._root or external != self._external):
            raise ProviderStartError(f"Docker replaced the disk volume {self.volume}")
        self._root, self._external, self._allocation = root, external, allocation
        self._helper_image(self._external, self.root)
        return True

    async def reopen(self) -> None:
        """Verify the running Sandbox's mounted disk using its original volume record."""
        if not await self.found():
            raise ProviderStartError(
                f"cannot reconnect to {self.owner}: disk volume {self.volume} is missing"
            )
        await self._run(
            _CHECK_BACKING
            + _LOOP_DISK
            + r"""
set -eu
exec 9<"$1"
flock -s 9
[ ! -e "$1/retiring" ] || fail_disk "$1 is being removed"
check_disk_image "$2"
check_image_identity "$1" "$2"
check_mount "$2" "$1/mnt"
""",
            self.root,
            self._helper_image(self._external, self.root),
        )

    async def preflight(self) -> None:
        """Check the daemon's disk directory without making a volume or attaching a loop."""
        directory = self.backing_dir
        code, out, stderr = await _docker(
            "run", "--rm", *HELPER_RUNTIME, "--network", "none", "--read-only",
            "--cap-drop", "ALL", "--mount", bind_mount(directory, "/orbit-backing"),
            "--entrypoint", "sh", self._helper, "-c",
            _CHECK_BACKING + """
if [ ! -d /orbit-backing ]; then echo "Not a disk backing directory: $1" >&2; exit 65; fi
check_backing /orbit-backing "$1"
""", "sh", directory, timeout=60,
        )  # fmt: skip
        if code and code != 65:
            raise ProviderStartError(
                f"could not inspect Docker disk backing at {directory}: "
                f"{stderr.strip() or out.strip()}"
            )
        self._ran(code, out, stderr)

    async def create(self) -> None:
        """Make its volume, which :meth:`lay` fills. Its immutable labels record the placement."""
        # Docker returns success for an existing volume with the same name. Its original
        # allocation label then differs, so a colliding create cannot take over that disk.
        self._allocation = uuid.uuid4().hex
        image = ""
        labels: tuple[str, ...] = ()
        if self._disk_dir:
            image = str(Path(self._disk_dir) / f"{DISK_PREFIX}{self._allocation}.img")
            labels = ("--label", f"{IMAGE_LABEL}={image}")
        code, _, stderr = await _docker(
            "volume", "create", "--label", "orbit.managed=true",
            "--label", f"{DISK_LABEL}={self.owner}",
            "--label", f"{_DISK_ALLOCATION}={self._allocation}", *labels, self.volume, timeout=60,
        )  # fmt: skip
        if code != 0:
            raise ProviderStartError(f"could not create {self.volume}: {stderr.strip()}")
        if not await self.found() or self._external != image:
            raise ProviderStartError(f"could not claim the disk volume {self.volume}")
        self._mounted = False

    async def _sources(self) -> list[str]:
        """Locate retained images by their volumes, independent of current configuration."""
        if not self._read:
            return []
        volumes = [Path(root).parent.name for root in sorted(self._read)]
        code, out, stderr = await _docker(
            "volume", "inspect", "--format", _DISK_LOCATION, *volumes, timeout=60
        )
        if code:
            raise ProviderStartError(f"could not locate retained disk images: {stderr.strip()}")
        self._source_images = {}
        for line in out.splitlines():
            root, external, _, owner = line.split("\t")
            if Path(root).parent.name != f"{DISK_PREFIX}{owner}":
                raise ProviderStartError(f"retained disk at {root} is missing its owner label")
            self._source_images[root] = external
        if self._source_images.keys() != self._read:
            raise ProviderStartError(
                "Docker returned different mountpoints for retained disk images"
            )
        return [
            part
            for root, image in self._source_images.items()
            for part in (root, self._helper_image(image, root))
        ]

    async def lay(self, container: str, room_mb: int, *, restore_mb: int = 0) -> None:
        """Make a disk of ``room_mb`` writable MiB including the restored contents,
        and lay it over ``container``'s writable layer before the container starts: as a
        classic driver names the layer, or as containerd's snapshotter mounts the container's
        snapshot."""
        layer = identity = ""
        if self.store.snapshotter is None:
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
        sources = await self._sources()
        held = [part for entry in self._held for part in entry]
        self._mounted = True
        out = await self._run(
            _LAY, self.root, str(storage.disk_mb(0, room_mb)), str(storage.METADATA_SHARE),
            str(storage.HOST_RESERVE_MB), layer, self.store.containerd, self.store.namespace,
            self.store.snapshotter or "", identity.strip(), str(len(self._read)),
            *self._make(), self._helper_image(self._external, self.root), str(restore_mb),
            *sources, *held,
            scoped=True, timeout=3600 if any(copy for _, copy, _ in self._held) else 600,
        )  # fmt: skip
        size, _, cgroup = out.split()[-3:]
        self.size_mb, self._cgroup = int(size), cgroup.removeprefix("cgroup=")

    def _make(self) -> tuple[str, str]:
        """How :data:`_LAY` makes the disk, and the options of its mount of the image."""
        return "loop", ""

    async def ready(self, baseline_bytes: int) -> None:
        """Persist the first boot's usage outside the Sandbox for a later reattach."""
        await self._run('echo "$2" > "$1/laid"', self.root, str(baseline_bytes))

    async def written_mb(self) -> int:
        """What the disk holds above its original ready state, rounded up to MiB."""
        baseline, used = (await self._run(_WRITTEN, self.root)).split()[-2:]
        self.baseline_bytes = int(baseline)
        return max(0, -((self.baseline_bytes - int(used)) >> 20))

    async def started(self, container: str) -> None:
        """What ``container`` needs of it once started."""

    async def remove(self) -> None:
        """Unmount it from its writable layer, and from the Host and remove its volume; or,
        while a volume a snapshot keeps binds a directory of it, delete all else it holds.
        An existing rootful volume may have a mount from an earlier process, even when
        Docker just returned its name from volume create."""
        if not await self.found():
            return
        code, owned, stderr = await _docker(
            "volume", "ls", "-q", "--filter", f"label={VOLUME_LABEL}={self.owner}", timeout=60
        )
        if code == 0 and owned.split():
            # Of them, those that bind a directory of it; the others are the Host's own.
            code, owned, stderr = await _docker(
                "volume", "inspect", "--format", '{{.Name}} {{index .Options "device"}}',
                *owned.split(), timeout=60,
            )  # fmt: skip
        if code != 0:
            raise ProviderStartError(f"could not list the volumes of {self.owner}: {stderr}")
        kept = [
            name
            for name, _, device in (line.partition(" ") for line in owned.splitlines())
            if device.startswith(f"{self.root}{_VOLUMES}")
        ]
        if self.kind == "loop" or self._mounted is not False:
            await self._run(
                _UNMOUNT,
                self.root,
                self.kind,
                self._helper_image(self._external, self.root),
                *kept,
                timeout=UNMOUNT_SEC,
            )
        if kept:
            return
        code, _, stderr = await _docker("volume", "rm", self.volume, timeout=300)
        if code != 0 and "no such volume" not in stderr.lower():
            raise ProviderStartError(f"could not remove {self.volume}: {stderr.strip()}")


class FuseDisk(Disk):
    """The disk of the Sandbox ``owner`` under a rootless daemon: the volume
    ``orbit-disk-<owner>`` holds the directory ptq serves, ``src``, and its mount, ``mnt``, seen
    in rootlesskit's namespaces, with gVisor's file stores and a container engine's storage;
    once only volumes a snapshot keeps are left, ``mnt`` holds them alone, as plain
    directories."""

    kind = "fuse"

    def __init__(self, owner: str, store: Store, command: tuple[str, ...], pid: int) -> None:
        super().__init__(owner, store, "")
        #: ptq's command, but its quota in MiB, source and mount point.
        self.command = command
        #: The daemon's process, in rootlesskit's user and mount namespaces.
        self.pid = pid

    def of(self, owner: str) -> FuseDisk:
        return FuseDisk(owner, self.store, self.command, self.pid)

    @property
    def files(self) -> str:
        """Where gVisor keeps the file stores of its overlays of the root and the volumes."""
        return f"{self.mount}/files"

    def reads(self, *directories: str) -> None:
        """A FUSE disk's kept layers are plain directories, mounted where they are."""

    async def _run(
        self, script: str, *args: str, timeout: float = 600, scoped: bool = False
    ) -> str:
        """Run ``script`` as root in rootlesskit's user and mount namespaces, where the daemon
        sees what it mounts; ``scoped``, in a scope of the user's systemd of its own, from
        which its server can move into the Sandbox's cgroup, delegated to the user."""
        argv = ["nsenter", "-U", "-m", "-t", str(self.pid), "--", "sh", "-c", script]
        if scoped:
            argv = ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--", *argv]
        return self._ran(*await run(*argv, "sh", *args, timeout=timeout))

    async def reopen(self) -> None:
        """Find the rootless disk for snapshot accounting."""
        await self.found()

    async def preflight(self) -> None:
        """ptq serves a directory. Its block map was checked when the store was found."""

    def _make(self) -> tuple[str, str]:
        # A rootless daemon marks its layers' opaque directories in the user namespace
        # (``user.overlay.opaque``), which a read-only mount of the image reads with
        # ``userxattr``.
        return " ".join(self.command), ",userxattr"

    async def started(self, container: str) -> None:
        """Move its server into ``container``'s cgroup, which is then charged with what the
        server caches of the Sandbox's files and ends the server with the container."""
        code, pid, stderr = await _docker(
            "inspect", "--format", "{{.State.Pid}}", container, timeout=60
        )
        if code != 0:
            raise ProviderStartError(f"could not inspect {container}: {stderr.strip()}")
        try:
            cgroup = Path(f"/proc/{pid.strip()}/cgroup").read_text().strip().rpartition(":")[2]
            procs = Path(f"/sys/fs/cgroup{self._cgroup}/cgroup.procs").read_text().split()
            for server in procs:
                Path(f"/sys/fs/cgroup{cgroup}/cgroup.procs").write_text(server)
        except OSError as error:
            raise ProviderStartError(
                f"could not move the FUSE server of {self.owner} into its cgroup: {error}"
            ) from None
