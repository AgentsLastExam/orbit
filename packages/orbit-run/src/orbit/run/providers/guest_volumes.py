"""A Linux VM's volumes, mounted as it boots, before any session starts.

The framework installs this file as ``/opt/orbit/volumes.py`` on the framework's Python, so
like guestd it is standard-library only.

* As the guest boots, ``orbit-volumes.service`` runs it with the Sandbox's volumes, which
  the Provider hands it in QEMU's firmware configuration or, on a GCE VM, which has none,
  in the instance metadata attribute ``orbit-volumes``: each path that is a directory on
  the disk, with no link on its way, becomes an overlay of that directory under a layer of
  its own on the disk, ``/opt/orbit/volumes/<name>``, which a snapshot of the disk keeps and
  a VM booted from it mounts again. What it mounted it writes to
  ``/run/orbit/volumes.json``.
* Once the guest is up, guestd runs it with ``views``, the paths of another Sandbox's
  snapshot to view and the name of that snapshot's disk, which the Provider has just
  attached: read-only on QEMU, read-write on GCE, which deletes only such a disk with its
  instance. It mounts the disk read-only either way; each path becomes an overlay of what
  that disk holds there, its directory and its layer, under a layer of this disk's own, and
  the rest of that disk is unmounted, out of sight. It prints the paths it mounted.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

CONFIG = Path("/sys/firmware/qemu_fw_cfg/by_name/opt/orbit/volumes/raw")
#: Where the firmware names the machine: ``GCE_PRODUCT`` on a GCE VM.
PRODUCT_NAME = Path("/sys/class/dmi/id/product_name")
GCE_PRODUCT = "Google Compute Engine"
GCE_METADATA_URL = "http://169.254.169.254/computeMetadata/v1/instance/attributes/orbit-volumes"
#: How long a GCE VM may take to reach its metadata server as it boots: the unit runs before
#: the network is up, and DHCP answers within the first seconds.
METADATA_WAIT_SEC = 30
VOLUMES = "/opt/orbit/volumes"
VIEWS = "/opt/orbit/views"
#: Where a viewed snapshot's disk is mounted.
VIEWED = "/opt/orbit/viewed"
MOUNTED = Path("/run/orbit/volumes.json")
#: How long udev may take to name the viewed disk.
DISK_WAIT_SEC = 60
#: How long the viewed disk's serial is looked for before any unmounted disk is tried.
SERIAL_WAIT_SEC = 10


def volume_name(path: str) -> str:
    """The layer of a volume at ``path``, the same on every snapshot of the disk."""
    return hashlib.sha256(path.encode()).hexdigest()[:16]


def _overlay(path: str, lowers: list[str], layer: str) -> None:
    """Mount at ``path`` an overlay of ``lowers``, newest first, under ``layer``, whose root
    takes the owner and mode of the newest, as the volume's root had them."""
    upper, work = f"{layer}/upper", f"{layer}/work"
    if not os.path.isdir(upper):
        os.makedirs(upper)
        os.makedirs(work, exist_ok=True)
        found = os.stat(lowers[0])
        os.chown(upper, found.st_uid, found.st_gid)
        os.chmod(upper, found.st_mode & 0o7777)
    # A view's path may be missing from the verifier's own disk.
    os.makedirs(path, exist_ok=True)
    stack = ":".join(lower.replace(":", "\\:") for lower in lowers)
    options = f"lowerdir={stack},upperdir={upper},workdir={work}"
    subprocess.run(["mount", "-t", "overlay", "overlay", "-o", options, path], check=True)


def _viewed_root(serial: str) -> str:
    """Mount read-only the file system of the disk attached with ``serial`` that holds the
    snapshot's volumes; return where.

    QEMU's disk names its serial, and so does a cloud's SCSI disk, by its device name. A
    cloud's NVMe disk may not, so once the serial has not appeared for ``SERIAL_WAIT_SEC``,
    every disk that holds no mounted file system is a candidate, and the one that holds the
    volumes is it.
    """
    started = time.monotonic()
    while True:
        links = sorted(Path("/dev/disk/by-id").glob(f"*{serial}"))
        waited = time.monotonic() - started
        if links:
            disks = [os.path.realpath(links[0])]
        else:
            disks = _unmounted_disks() if waited > SERIAL_WAIT_SEC else []
        for disk in disks:
            if root := _mounted_volumes_root(disk):
                return root
        if links:
            raise RuntimeError(f"the disk {disks[0]} holds no file system with {VOLUMES}")
        if waited > DISK_WAIT_SEC:
            raise RuntimeError(f"no disk with the serial {serial} appeared")
        time.sleep(0.5)


def _unmounted_disks() -> list[str]:
    """Every disk that neither holds a mounted file system nor has a partition that does."""
    listed = json.loads(
        subprocess.run(
            ["lsblk", "-Jpo", "NAME,TYPE,MOUNTPOINT"], capture_output=True, text=True, check=True
        ).stdout
    )

    def mounted(device: dict) -> bool:
        return bool(device.get("mountpoint")) or any(
            mounted(child) for child in device.get("children") or ()
        )

    return [
        device["name"]
        for device in listed.get("blockdevices") or ()
        if device.get("type") == "disk" and not mounted(device)
    ]


def _mounted_volumes_root(disk: str) -> str | None:
    """Where the file system of ``disk`` that holds the snapshot's volumes is mounted
    read-only, its partitions tried first; None when none holds them."""
    listed = subprocess.run(
        ["lsblk", "-lnpo", "NAME", disk], capture_output=True, text=True, check=True
    ).stdout.split()
    target = f"{VIEWED}/root"
    os.makedirs(target, exist_ok=True)
    # Its partitions, then the disk itself, which may hold a file system of its own.
    for device in [*listed[1:], listed[0]]:
        for options in ("ro,noload", "ro,norecovery", "ro"):
            if subprocess.run(["mount", "-o", options, device, target]).returncode == 0:
                break
        else:
            continue
        if os.path.isdir(target + VOLUMES):
            return target
        subprocess.run(["umount", target], check=True)
    return None


def _config() -> dict:
    """What the Provider handed the guest: QEMU's firmware configuration when the VM has it,
    else a GCE VM's instance metadata, else nothing."""
    subprocess.run(["modprobe", "qemu_fw_cfg"], capture_output=True)
    if CONFIG.exists():
        return json.loads(CONFIG.read_bytes())
    try:
        product = PRODUCT_NAME.read_text().strip()
    except OSError:
        product = ""
    return _metadata_config() if product == GCE_PRODUCT else {}


def _metadata_config() -> dict:
    """The instance metadata attribute, asked for until the metadata server answers, for at
    most ``METADATA_WAIT_SEC``; an absent attribute names no volumes."""
    request = urllib.request.Request(GCE_METADATA_URL, headers={"Metadata-Flavor": "Google"})
    # Straight to the metadata server, never through a proxy the environment names.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + METADATA_WAIT_SEC
    while True:
        try:
            with opener.open(request, timeout=5) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return {}
            failure: Exception = error
        except (OSError, http.client.HTTPException) as error:
            failure = error
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"the instance metadata did not answer within {METADATA_WAIT_SEC}s: {failure}"
            )
        time.sleep(1)


def boot() -> None:
    config = _config()
    volumes = []
    for path in config.get("volumes", ()):
        if os.path.realpath(path) == path and os.path.isdir(path):
            _overlay(path, [path], f"{VOLUMES}/{volume_name(path)}")
            volumes.append(path)
    MOUNTED.parent.mkdir(parents=True, exist_ok=True)
    MOUNTED.write_text(json.dumps(volumes))


def views(serial: str, paths: list[str]) -> None:
    root = _viewed_root(serial)
    for path in paths:
        name = volume_name(path)
        lowers = [f"{root}{VOLUMES}/{name}/upper"]
        lowers = [lower for lower in lowers if os.path.isdir(lower)] + [f"{root}{path}"]
        _overlay(path, lowers, f"{VIEWS}/{name}")
    # The views hold what they stack; the rest of the snapshot's disk is no one's to see.
    subprocess.run(["umount", "-l", root], check=True)
    print(json.dumps(paths))


if __name__ == "__main__":
    if sys.argv[1:2] == ["views"]:
        views(sys.argv[2], json.loads(sys.argv[3]))
    else:
        boot()
