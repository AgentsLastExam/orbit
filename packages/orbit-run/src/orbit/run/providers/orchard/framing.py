"""Install the framework into a macOS image once, and keep the result as a local image.

A Tart disk is APFS, which only macOS reads, so a macOS image is framed on this Mac the
way the QEMU Provider frames a qcow2: a clone of the image is changed offline by
``framework_macos.sh``, which runs as root without starting any of the image's programs,
and records the privacy grants Cua Driver needs as System Settings would. The clone is
then booted once, without the agent or the Driver, so macOS finishes the image's first
login; the background-item notice it posts then, which Notification Center shows again at
every login until someone dismisses it, is dismissed before the disk is kept. The stopped
VM is kept as a local Tart image, and every later VM boots a clone of it at its desktop
resolution, which on APFS copies no data. That boot also grows the disk and its APFS
container to what a Sandbox of the default ``storage_mb`` needs, so such a VM grows nothing
as it starts, and measures what the image holds of its disk, recorded with it, since only
the guest reads its APFS container.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import re
import uuid
from collections.abc import AsyncIterator
from dataclasses import asdict, dataclass
from pathlib import Path

from orbit.core.errors import ProviderStartError
from orbit.core.ids import content_hash
from orbit.core.sandbox import DesktopResolution, PreparedTaskImage
from orbit.core.taskspec import DEFAULT_STORAGE_MB
from orbit.run.framework import MACOS_PYTHON, macos_framework_identity, macos_framework_payload
from orbit.run.guestd.protocol import RESERVE_MB
from orbit.run.images import acquire_lock
from orbit.run.providers.orchard.client import (
    PULL_TIMEOUT_SEC,
    LocalOrchard,
    OrchardClient,
    OwnedVM,
    await_running,
    create_owned,
    delete_owned,
    vm_spec,
)
from orbit.run.sources import cache_root

__all__ = [
    "DISK_SPACE",
    "FORGET_DISPLAYS",
    "NO_AUTOMATIC_UPDATES",
    "FramedImage",
    "at_resolution",
    "disk_gb",
    "disk_space",
    "frame_image",
    "framed_record",
    "remove_locks",
]

#: Tart's unit for a disk's size, the decimal gigabyte.
_GB = 10**9
_MIB = 1 << 20
#: Room on a VM's disk beyond what its image holds, its ``storage_mb`` and Orbit's reserve,
#: for what its boot holds by ready that framing's did not, chiefly the icon cache macOS
#: rebuilds at every boot: up to 2.8 GB on Cirrus Labs' Tahoe base. Several times that, as
#: Tart's disk is sparse and the reserve holds whatever is left over.
_DISK_MARGIN_BYTES = 8192 * _MIB
#: The first login of a framed disk, from boot until its notices have been posted.
_SETTLE_TIMEOUT_SEC = 600
#: macOS posts a first login's background-item notice some seconds after it registers the
#: account's items, and reports neither that nor having none to post; nine was observed.
_NOTICE_GRACE_SEC = 30
#: Run as the account: dismiss what its first login delivered to Notification Center.
#: usernoted writes the notices it holds back at shutdown, so it is stopped without saving.
_DISMISS_NOTICES = (
    'db="$1/Library/Group Containers/group.com.apple.usernoted/db2/db"; '
    '[ ! -f "$db" ] || /usr/bin/sqlite3 "$db" '
    '"DELETE FROM record; DELETE FROM delivered; DELETE FROM displayed;"; '
    "/usr/bin/pkill -9 -x usernoted || true"
)
#: Run as root first in the first login: macOS downloads its updates, and system data such
#: as XProtect's, by itself, which would take a Sandbox's disk space and change its system
#: during an episode; every later VM boots with these off. macOS still checks for updates:
#: ``softwareupdate --schedule off`` changes nothing, and macOS deletes the
#: ``AutomaticCheckEnabled`` preference as a legacy default (Orchard's AGENTS.md).
NO_AUTOMATIC_UPDATES = [
    "/bin/sh",
    "-c",
    "for key in AutomaticDownload ConfigDataInstall CriticalUpdateInstall; do "
    "/usr/bin/defaults write /Library/Preferences/com.apple.SoftwareUpdate $key -bool false "
    "|| exit; done",
]
#: Run as root before a disk is kept: forget the display mode its desktop saved. macOS
#: restores it on a display of the same identity whatever size Tart gives that display, so a
#: VM would otherwise keep that size rather than start at its own.
FORGET_DISPLAYS = ["/bin/rm", "-f", "/Library/Preferences/com.apple.windowserver.displays.plist"]
#: Run with the framework's Python: prints, as JSON, the size of the disk that holds the
#: Data volume's APFS container and the container's free space, in bytes. With ``grow``, as
#: root, it first grows the container to the end of that disk, live: the partition map is
#: repaired first, since a disk Tart grew keeps its backup GPT header at its old end, and
#: ``repairDisk`` asks before it moves it. A container already at its largest is left as it
#: is, as the base's first boot grows its own and ``resizeContainer`` then fails.
DISK_SPACE = r"""
import json, os, plistlib, subprocess, sys
def diskutil(*args, answer=None):
    done = subprocess.run(["/usr/sbin/diskutil", *args], input=answer, capture_output=True)
    if done.returncode:
        said = (done.stdout + done.stderr).decode(errors="replace").strip()[-2000:]
        sys.exit(f"diskutil {' '.join(args)} failed: {said}")
    return done.stdout
def info(target):
    return plistlib.loads(diskutil("info", "-plist", target))
data = "/System/Volumes/Data"
store = info(data)["APFSPhysicalStores"][0]["APFSPhysicalStore"]
disk = info(store)["ParentWholeDisk"]
if sys.argv[1:] == ["grow"]:
    diskutil("repairDisk", disk, answer=b"y\n")
    limits = plistlib.loads(diskutil("apfs", "resizeContainer", store, "limits", "-plist"))
    if limits["CurrentSize"] < limits["MaximumSize"]:
        diskutil("apfs", "resizeContainer", store, "0")
space = os.statvfs(data)
print(json.dumps({"disk": info(disk)["TotalSize"], "free": space.f_bavail * space.f_frsize}))
"""
#: The labels of the LaunchAgents every account's session loads.
_AGENT_LABELS = (
    'for plist in /Library/LaunchAgents/*.plist; do [ -f "$plist" ] || continue; '
    "/usr/libexec/PlistBuddy -c 'Print :Label' \"$plist\" 2>/dev/null || true; done"
)


@dataclass(frozen=True)
class FramedImage:
    """A local Tart image that carries this framework, and the account framing found."""

    name: str
    identity: str
    agent_home: str
    agent_uid: int
    held_bytes: int
    """What the Task's image holds of its disk: the disk less its APFS container's free space,
    in the boot that framed it. A snapshot keeps its image's, so what the episodes before it
    wrote counts against the ``storage_mb`` of a VM booted from it."""


def disk_gb(held_bytes: int, storage_mb: int, image_bytes: int) -> int:
    """The disk, in Tart's decimal gigabytes, that leaves ``storage_mb`` MiB and Orbit's
    reserve free beyond the ``held_bytes`` an image holds, with room for the boot; never
    smaller than the image's own disk of ``image_bytes``, since Tart only grows a disk."""
    wanted = held_bytes + (storage_mb + RESERVE_MB) * _MIB + _DISK_MARGIN_BYTES
    return max(-(-wanted // _GB), -(-image_bytes // _GB))


def disk_space(output: str) -> tuple[int, int]:
    """The disk size and free space, in bytes, that :data:`DISK_SPACE` printed."""
    try:
        space = json.loads(output)
        disk, free = space["disk"], space["free"]
    except (ValueError, TypeError, KeyError):
        raise ProviderStartError(f"the VM did not report its disk: {output.strip()!r}") from None
    if type(disk) is not int or type(free) is not int or not 0 <= free <= disk:
        raise ProviderStartError(f"the VM reported an invalid disk: {output.strip()!r}")
    return disk, free


def _identity(image: PreparedTaskImage, *, user: str) -> str:
    return content_hash(
        {
            "image": image.prepared_identity,
            "framework": macos_framework_identity(user=user),
            "first_login": [
                NO_AUTOMATIC_UPDATES,
                _DISMISS_NOTICES,
                _AGENT_LABELS,
                FORGET_DISPLAYS,
                DISK_SPACE,
            ],
            "room": [DEFAULT_STORAGE_MB, RESERVE_MB, _DISK_MARGIN_BYTES],
        }
    )


def _records() -> Path:
    root = cache_root() / "macos-frames"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _framing(image: PreparedTaskImage, *, user: str) -> tuple[str, str, Path]:
    """The identity of ``image`` framed for this account, the key its local image and lock
    are named by, and where framing records it."""
    identity = _identity(image, user=user)
    key = identity.removeprefix("sha256:")[:32]
    return identity, key, _records() / f"{key}.json"


def framed_record(image: PreparedTaskImage, *, user: str) -> FramedImage | None:
    """The framed copy of ``image`` for this account as framing recorded it, if it did."""
    _, _, record = _framing(image, user=user)
    try:
        return FramedImage(**json.loads(record.read_text()))
    except (OSError, ValueError, TypeError):
        return None


async def frame_image(local: LocalOrchard, image: PreparedTaskImage, *, user: str) -> FramedImage:
    """The framed copy of ``image`` for this account, made on first use and then reused.

    Solver and verifier VMs of one image and account share it.
    """
    identity, key, record = _framing(image, user=user)
    async with _exclusive(f"{key}.lock"):
        images = await local.local_images()
        if record.is_file():
            framed = FramedImage(**json.loads(record.read_text()))
            if framed.name in images:
                return framed
        name = f"orbit-framed-{key}"
        # Clones of an earlier framing of this image would boot instead of the new one.
        for stale in sorted(image for image in images if image.startswith(f"{name}-")):
            await local.tart("delete", stale)
        framed = await _frame(local, image, name, identity, user=user)
        record.write_text(json.dumps(asdict(framed)))
        return framed


async def at_resolution(
    local: LocalOrchard, framed: FramedImage, resolution: DesktopResolution
) -> str:
    """The local image that boots ``framed`` with its desktop at ``resolution``.

    Tart keeps a VM's display size in the VM's configuration, which a clone copies and
    Orchard cannot set, so each resolution boots its own clone of the framed image, made on
    first use. Tart takes the size in points, as the Run gives it.
    """
    name = f"{framed.name}-{resolution}"
    async with _exclusive(f"{name}.lock"):
        if name in await local.local_images():
            return name
        work = f"orbit-frame-{uuid.uuid4().hex}"
        try:
            await local.tart("clone", framed.name, work)
            await local.tart("set", work, "--display", f"{resolution}pt")
            await local.tart("rename", work, name)
        except BaseException:
            with contextlib.suppress(ProviderStartError):
                await asyncio.shield(local.tart("delete", work))
            raise
        return name


def remove_locks(image: str) -> None:
    """Remove this Host's locks for the local image ``image`` and its clones at each
    resolution, once they are deleted."""
    for lock in [_records() / f"{image}.lock", *_records().glob(f"{image}-*.lock")]:
        lock.unlink(missing_ok=True)


@contextlib.asynccontextmanager
async def _exclusive(lock_name: str) -> AsyncIterator[None]:
    """Hold this Host's lock ``lock_name``, so one process makes each local image."""
    with (_records() / lock_name).open("a") as lock:
        await acquire_lock(lock)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


async def _frame(
    local: LocalOrchard,
    image: PreparedTaskImage,
    name: str,
    identity: str,
    *,
    user: str,
) -> FramedImage:
    # A clone of a pinned reference pulls it by digest when Tart's cache lacks it, so it is the
    # image that was prepared. Deduplicating, that pull starts the disk as an APFS clone of a
    # cached image sharing at least 1 GB with it, such as the base's earlier version, so the
    # chunks they share take no new space. A local image is only cloned.
    work = f"orbit-frame-{uuid.uuid4().hex}"
    pull = ["--deduplicate"] if image.source == "external-ref" else []
    await local.tart("clone", *pull, image.runtime_ref, work, timeout_sec=PULL_TIMEOUT_SEC)
    try:
        payload = await asyncio.to_thread(macos_framework_payload)
        facts = await local.frame_disk(work, user=user, identity=identity, payload=payload)
        agent_home = str(facts["agent_home"])
        agent_uid = int(facts["agent_uid"])  # type: ignore[call-overload]
        # What the image holds is not known before it boots, but is no more than its disk.
        image_bytes = local.disk_bytes(work)
        disk = disk_gb(image_bytes, DEFAULT_STORAGE_MB, image_bytes)
        held = await _first_login(
            local, work, name, disk=disk, user=user, home=agent_home, uid=agent_uid
        )
        return FramedImage(
            name=name,
            identity=identity,
            agent_home=agent_home,
            agent_uid=agent_uid,
            held_bytes=held,
        )
    finally:
        with contextlib.suppress(ProviderStartError):
            await local.tart("delete", work)


async def _first_login(
    local: LocalOrchard, work: str, name: str, *, disk: int, user: str, home: str, uid: int
) -> int:
    """Boot the framed disk once, grown to ``disk`` decimal gigabytes, until macOS has settled
    the account's login, then keep it as the local image ``name``; what it then holds of its
    disk, in bytes."""
    client = local.client()
    await client.start()
    owned: OwnedVM | None = None
    try:
        spec = vm_spec(
            f"orbit-settle-{uuid.uuid4().hex}", work, cpus=2, memory_mb=4096, disk_gb=disk
        )
        owned = await create_owned(client, spec)
        await await_running(client, owned)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _SETTLE_TIMEOUT_SEC
        try:
            async with asyncio.timeout_at(deadline):
                await _no_automatic_updates(client, owned.name, deadline)
                await _settled(client, owned.name, user, home, uid, deadline)
                held = await _held(client, owned.name, deadline)
        except TimeoutError:
            raise ProviderStartError(
                f"the framed macOS image did not finish signing {user} in within "
                f"{_SETTLE_TIMEOUT_SEC}s"
            ) from None
        await local.shut_down(client, owned)
        await local.save(owned, name)
        return held
    finally:
        try:
            if owned is not None:
                await asyncio.shield(delete_owned(client, owned))
        finally:
            await client.close()


async def _no_automatic_updates(client: OrchardClient, name: str, deadline: float) -> None:
    turned_off = await client.exec(name, ["sudo", "-n", *NO_AUTOMATIC_UPDATES], deadline=deadline)
    if turned_off.exit_code:
        detail = turned_off.stderr.decode(errors="replace").strip()
        raise ProviderStartError(f"could not turn off automatic macOS updates: {detail}")


async def _held(client: OrchardClient, name: str, deadline: float) -> int:
    """Grow the VM ``name``'s APFS container to its disk, as root; what it then holds of its
    disk: the disk less the container's free space."""
    measured = await client.exec(
        name, ["sudo", "-n", MACOS_PYTHON, "-I", "-S", "-c", DISK_SPACE, "grow"], deadline=deadline
    )
    if measured.exit_code:
        detail = measured.stderr.decode(errors="replace").strip()
        raise ProviderStartError(f"could not grow or measure the framed image's disk: {detail}")
    disk, free = disk_space(measured.stdout.decode(errors="replace"))
    return disk - free


async def _settled(
    client: OrchardClient, name: str, user: str, home: str, uid: int, deadline: float
) -> None:
    while True:
        console = await client.exec(
            name, ["/usr/bin/stat", "-f", "%Su", "/dev/console"], deadline=deadline
        )
        if console.exit_code == 0 and console.stdout.decode().strip() == user:
            break
        await asyncio.sleep(2)
    listed = await client.exec(name, ["/bin/sh", "-c", _AGENT_LABELS], deadline=deadline)
    labels = {line for line in listed.stdout.decode().splitlines() if line}
    while True:
        dump = await client.exec(
            name, ["sudo", "-n", "/usr/bin/sfltool", "dumpbtm"], deadline=deadline
        )
        if dump.exit_code == 0 and not pending_notices(dump.stdout.decode(), uid, labels):
            break
        await asyncio.sleep(2)
    await asyncio.sleep(_NOTICE_GRACE_SEC)
    dismissed = await client.exec(
        name,
        ["sudo", "-n", "-u", user, "/bin/sh", "-c", _DISMISS_NOTICES, "sh", home],
        deadline=deadline,
    )
    if dismissed.exit_code:
        detail = dismissed.stderr.decode(errors="replace").strip()
        raise ProviderStartError(f"could not dismiss the first login's notices: {detail}")
    forgotten = await client.exec(name, ["sudo", "-n", *FORGET_DISPLAYS], deadline=deadline)
    if forgotten.exit_code:
        detail = forgotten.stderr.decode(errors="replace").strip()
        raise ProviderStartError(f"could not forget the first login's display mode: {detail}")


def pending_notices(dump: str, uid: int, labels: set[str]) -> bool:
    """Whether macOS has yet to register and announce the account's background items.

    ``sfltool dumpbtm`` lists each account's items; a LaunchAgent appears as ``8.<label>``
    once that account's login registered it, and stays ``not notified`` until its notice.
    """
    found: set[str] = set()
    pending = False
    section: int | None = None
    disposition = ""
    for line in dump.splitlines():
        if match := re.match(r"\s*Records for UID (-?\d+)", line):
            section = int(match[1])
        elif section == uid and (match := re.match(r"\s*Disposition: \[([^]]*)\]", line)):
            disposition = match[1]
        elif section == uid and (match := re.match(r"\s*Identifier: (\S+)", line)):
            states = {part.strip() for part in disposition.split(",")}
            pending |= "enabled" in states and "not notified" in states
            found.add(match[1])
            disposition = ""
    return pending or any(f"8.{label}" not in found for label in labels)
