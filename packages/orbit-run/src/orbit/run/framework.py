"""What the engine adds to every Task image.

A Task image is whatever its author built, from any base. What the engine itself needs in
a sandbox is added here, when the image is prepared. A Linux container image gets one more
image layer:

- guestd, the guest service every sandbox operation goes through, under root-only
  ``/opt/orbit`` so the agent cannot read the protocol driving its sandbox;
- the framework's own Python at a pinned version in ``/opt/orbit-python``, which guestd
  runs on whatever Python the image has, verification falls back to, and every account
  may run, so the agent's desktop tool and Harness helpers need no Python of the image's;
- Cua Driver at a pinned version, which guestd starts inside the desktop session when the
  image has one;
- a check that the Task's agent account exists in the image;
- sudo, installed when the image lacks it, so that any sandbox can be granted elevation.
  The grant is never part of the image: the Provider makes or revokes it at every sandbox
  start (``providers/privileges.py``), so one prepared image serves a Task with and
  without ``[agent].sudo``;
- for a Harbor Task (``ImageSpec.keep_alive``), Harbor's command in place of the image's,
  which keeps the container running whatever the image's own command does;
- for a Task one of whose Sandboxes spans several nodes (``ImageSpec.multinode``), Orbit's
  static OpenSSH from ``orbit-multinode-ssh`` at ``/opt/orbit-ssh``, which every node's sshd
  and the agent's ``ssh`` between the nodes run (``guestd/nodes.py``).

The result is an ordinary image built on the Task image, which Docker runs. A label
records what it was built with, which makes adding the same layer twice a no-op.

A Linux VM disk gets the same pieces, and the systemd unit that starts guestd at boot,
installed offline into an overlay on it, inside the VM builder's own small appliance VM,
so the disk's programs never run on the Host. Both record what they installed in a marker
file; a disk that already carries this framework is used as it is.

On Windows the pieces are guestd, Cua Driver and a boot service that starts both in the
agent's session, which replaces the logon tasks only a running Windows could register
(``framework_windows.py`` installs them). The service is framed for the platform the VM
will run on (``WindowsVmPlatform``): whom its firewall lets reach guestd, and where it reads
each boot's grant of elevation. A Linux or Windows Task image's build VM boots an
overlay on its base that is framed first, so the framework is already there when the
Task's own image script runs, and the overlay becomes the Task's layer with the framework
in it. There too elevation is not part of the image; the Host grants it per boot.

A macOS disk is APFS, which only macOS reads, so the Orchard Provider frames a copy of it
offline on the Mac itself with ``framework_macos.sh``. The pieces are guestd, the
framework's Python and Cua Driver with the privacy grants macOS otherwise takes only
through its settings. The Provider starts the Driver in the agent's session, which the
image signs in at boot, and sets elevation at every start, as on Linux.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import urllib.parse
import urllib.request
import uuid
import zipfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PureWindowsPath

from orbit.core.capability import Arch
from orbit.core.errors import ProviderStartError, TaskDefinitionError
from orbit.core.ids import content_hash
from orbit.core.sandbox import PreparedTaskImage
from orbit.core.taskspec import OperatingSystem
from orbit.run import HELPER_RUNTIME, guestd, orbit_image
from orbit.run.guestd.nodes import SSH
from orbit.run.images import (
    acquire_lock,
    base_layer,
    chain_mounts,
    daemon_builder,
    finished_layer,
    record_layer,
    remove_disk,
    valid_qcow2,
)
from orbit.run.oci import Reference, Registry, api
from orbit.run.process import run
from orbit.run.sources import cache_root, cached, fetched

__all__ = [
    "CUA_DRIVER_VERSION",
    "KEEP_ALIVE",
    "LABEL",
    "MACOS_DRIVER",
    "MACOS_DRIVER_APP",
    "MACOS_DRIVER_SOCKET",
    "MACOS_FRAMER",
    "MACOS_PYTHON",
    "MARKER",
    "MATERIALIZER_IMAGE",
    "MULTINODE_SSH_IMAGE",
    "QEMU_WINDOWS_PLATFORM",
    "STATION_X11_IMAGE",
    "WINDOWS_MARKER",
    "SudoGrantSource",
    "WindowsVmPlatform",
    "container_framework",
    "frame_disk",
    "framed_disk",
    "framework_identity",
    "framework_on_disk",
    "macos_framework_identity",
    "macos_framework_payload",
    "run_vm_builder",
    "stage_container_framework",
    "vm_builder_identity",
    "windows_framework_identity",
    "with_framework",
]

LABEL = "orbit.framework"
#: What Harbor runs in every Task container in place of its image's command; the image's
#: entrypoint, if any, still runs it.
KEEP_ALIVE = ("sh", "-c", "sleep infinity")
#: Where a prepared Linux image, or a framed macOS disk, records the framework identity it
#: carries.
MARKER = "/opt/orbit/framework"
#: The same for a Windows disk, as libguestfs names ``C:\ProgramData\Orbit\framework``.
WINDOWS_MARKER = "/ProgramData/Orbit/framework"
#: The VM builder: its libguestfs installs the framework into a Linux or Windows qcow2 and
#: discards a build layer's free space. Orbit's Linux base disk is made with it as well.
MATERIALIZER_IMAGE = os.environ.get("ORBIT_VM_MATERIALIZER", orbit_image("orbit-vm-materializer"))
CUA_DRIVER_VERSION = "0.38.0"
#: The OpenSSH a multi-node Task's framework layer copies from its ``/openssh``
#: (``images/framework/multinode-ssh/``), at the engine's version.
MULTINODE_SSH_IMAGE = orbit_image("orbit-multinode-ssh")
#: python-build-standalone release of the framework's own Python, and its build per guest
#: platform with the release's published SHA-256. The Linux build needs glibc.
PYTHON_RELEASE = "20261013"
_PYTHON = {
    "linux": (
        "cpython-3.12.15+20261013-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz",
        "178d3d83b6e8e99285a65d3fce9c16b87952cc5efdb4d1a0e3ff3be18ff0fc9c",
    ),
    "linux-arm64": (
        "cpython-3.12.15+20261013-aarch64-unknown-linux-gnu-install_only_stripped.tar.gz",
        "9467a99bacc7d90b64b02de7fa9ecfc99b72905e64e74f7ff6b460ad95cfed5a",
    ),
    "windows": (
        "cpython-3.12.15+20261013-x86_64-pc-windows-msvc-install_only_stripped.tar.gz",
        "7a2aef48e5ee569e310b29b32681debbc5d888e92790d85331a47736c6b06aad",
    ),
    "macos": (
        "cpython-3.12.15+20261013-aarch64-apple-darwin-install_only_stripped.tar.gz",
        "9866e11cf2ae9caa1e671383786f248859a52dd8bfb702fb4c0dc2c65f1d36de",
    ),
}
#: Release asset and its published SHA-256, per guest platform.
_CUA_DRIVER = {
    "linux": (
        f"cua-driver-rs-{CUA_DRIVER_VERSION}-linux-x86_64-binary.tar.gz",
        "31ab9709dd91ce73677e49b9f3e75c6f0d3e4d9625c286c9e58262bfbea698dd",
    ),
    "linux-arm64": (
        f"cua-driver-rs-{CUA_DRIVER_VERSION}-linux-arm64-binary.tar.gz",
        "80c9ae66bc7322052dd426c6133c96086b33894bf06c972bca8215384400b33d",
    ),
    "windows": (
        f"cua-driver-rs-{CUA_DRIVER_VERSION}-windows-x86_64-binary.zip",
        "5edaa74d0afa1b55a9668dbc4f32736507bd2bd4d75b18ca1dc8881bb12402b5",
    ),
    "macos": (
        f"cua-driver-rs-{CUA_DRIVER_VERSION}-darwin-arm64.tar.gz",
        "5f71191c082ca07c9dfc13b7c9a6eec60a82818c245a93534cc0eb7911471d72",
    ),
}
_CUA_DRIVER_BINARY = {
    "linux": "cua-driver",
    "linux-arm64": "cua-driver",
    "windows": "cua-driver.exe",
}
#: Git for Windows, whose Git Bash a Windows Station's CLIs launch through, wherever the machine
#: has none: its portable release, a self-extracting archive, and its published SHA-256.
GIT_FOR_WINDOWS = "2.56.1.2"
_PORTABLE_GIT = (
    "v2.56.1.windows.2",
    f"PortableGit-{GIT_FOR_WINDOWS}-64-bit.7z.exe",
    "61c3b2828a05e801c8b0f70abfd6df3d8af8c25dfd117d96aadb28f6f326f391",
)
#: Orbit's X11 for a Linux Station that lacks its own (``images/framework/station-x11/``):
#: Xvfb, a window manager, a session bus and the libraries Cua Driver needs, at the engine's
#: version, under ``/x11``. Published for x86-64.
STATION_X11_IMAGE = orbit_image("orbit-station-x11")
#: The Station platforms whose framework brings it.
_STATION_X11 = {"linux": "amd64"}
#: How a Linux Station runs Cua Driver: with the machine's own X11 libraries where it has
#: them, the framework's otherwise, which a machine without a desktop lacks.
_STATION_DRIVER = """#!/bin/sh
# Cua Driver, with the X11 libraries Orbit brings where the machine has none of its own.
here=$(dirname "$0")/..
for ldconfig in /sbin/ldconfig /usr/sbin/ldconfig; do [ -x "$ldconfig" ] && break; done
known=$("$ldconfig" -p 2>/dev/null)
for library in libX11.so.6 libXi.so.6 libxkbcommon.so.0; do
    case $known in
        *"$library "*) ;;
        *) export LD_LIBRARY_PATH="$here/x11/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"; break ;;
    esac
done
[ -d /usr/share/X11/xkb ] || export XKB_CONFIG_ROOT="$here/x11/share/X11/xkb"
exec "$here/libexec/cua-driver" "$@"
"""
#: Run inside the VM builder to install the Windows framework into a disk.
_WINDOWS_INSTALLER = Path(__file__).with_name("framework_windows.py")


class SudoGrantSource(StrEnum):
    """Where a Windows VM's boot service reads, at each boot, whether the Task grants the
    agent Administrator access (``guestd/service.py``)."""

    #: The VM's SMBIOS system serial reads ``orbit-sudo``.
    SMBIOS_SERIAL = "smbios-serial"
    #: The GCE instance metadata attribute ``orbit-sudo`` reads ``1``.
    GCE_METADATA = "gce-metadata"


@dataclass(frozen=True)
class WindowsVmPlatform:
    """What a Windows disk's boot service is framed to know of the platform its VM runs on.

    It is part of the Windows framework's identity, so a disk framed for one platform never
    passes for one framed for another.
    """

    #: The address or CIDR range guestd's connections come from: Windows' firewall lets no
    #: other reach guestd's port.
    guestd_clients: str
    #: Where the service reads each boot's grant of elevation.
    sudo_grant: SudoGrantSource


#: A QEMU VM: its runner forwards guestd's port from the Host's address on the VM's network
#: and sets the SMBIOS serial when the Task grants elevation.
QEMU_WINDOWS_PLATFORM = WindowsVmPlatform(
    guestd_clients=guestd.HOST_ADDRESS, sudo_grant=SudoGrantSource.SMBIOS_SERIAL
)

#: Where the macOS framework puts its Python, which every account may run.
MACOS_PYTHON = guestd.PYTHON["macos"]
MACOS_DRIVER_APP = "/Applications/CuaDriver.app"
MACOS_DRIVER = f"{MACOS_DRIVER_APP}/Contents/MacOS/cua-driver"
MACOS_DRIVER_SOCKET = "/tmp/orbit-cua-driver.sock"
#: Run as root on the Mac to install the macOS framework into a stopped VM's disk.
MACOS_FRAMER = Path(__file__).with_name("framework_macos.sh")

#: How a prepared VM disk starts the guest service at boot. The commands it runs are in its
#: unit, and one the kernel's OOM killer ends is that command's alone: systemd's default
#: ``OOMPolicy=stop`` would stop the unit, guestd and every other command with it.
_GUEST_UNIT = f"""\
[Unit]
Description=Orbit guest service
After=network.target

[Service]
Environment=ORBIT_AGENT_USER={{user}}
WorkingDirectory=/
ExecStart={guestd.PYTHON["linux"]} -I /opt/orbit/guestd/main.py --tcp 0.0.0.0:{guestd.PORT}
OOMPolicy=continue
Restart=always
RestartSec=1

[Install]
WantedBy=multi-user.target
"""
#: Mounts a VM's volumes as it boots, before the guest service, the display manager or any
#: login starts, from what the Provider hands it in QEMU's firmware configuration or a GCE
#: VM's instance metadata.
_VOLUMES_UNIT = f"""\
[Unit]
Description=Orbit volumes
DefaultDependencies=no
After=local-fs.target systemd-udevd.service
Before=orbit-guestd.service display-manager.service systemd-user-sessions.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart={guestd.PYTHON["linux"]} -I /opt/orbit/volumes.py

[Install]
WantedBy=multi-user.target
"""
_VOLUMES_SCRIPT = Path(__file__).parent / "providers" / "guest_volumes.py"

#: Run as root while the layer is built. POSIX sh, so it works in any Linux image.
_SETUP = r"""set -eu
user="$1"
identity="$2"
python="$3"
if ! id -u "$user" >/dev/null 2>&1; then
    echo "Orbit: the agent account '$user' does not exist in this image; create it in the" \
        "image or name an existing account with [agent].user in task.toml" >&2
    exit 1
fi
rm -rf /opt/orbit-python /opt/orbit/python
cp -RP "$python" /opt/orbit-python
if ! /opt/orbit-python/bin/python3 -c "" >/dev/null 2>&1; then
    echo "Orbit: the framework's Python does not run in this image; Orbit needs an x86-64" \
        "image with glibc" >&2
    exit 1
fi
chown -R 0:0 /opt/orbit /opt/orbit-python
chmod -R go-rwx /opt/orbit
chmod -R go-w,a+rX /opt/orbit-python
chown 0:0 /usr/local/bin/cua-driver
chmod 0755 /usr/local/bin/cua-driver
for unit in orbit-guestd orbit-volumes; do
    if [ -f "/etc/systemd/system/$unit.service" ]; then
        chown 0:0 "/etc/systemd/system/$unit.service"
        chmod 0644 "/etc/systemd/system/$unit.service"
        mkdir -p /etc/systemd/system/multi-user.target.wants
        ln -sf "/etc/systemd/system/$unit.service" \
            "/etc/systemd/system/multi-user.target.wants/$unit.service"
    fi
done
# Only the program: the grant is made at every sandbox start. An image with neither sudo
# nor a package manager can still serve a Task that does not ask for elevation.
if ! command -v sudo >/dev/null 2>&1; then
    if command -v apt-get >/dev/null 2>&1; then
        export DEBIAN_FRONTEND=noninteractive
        apt-get update && apt-get install -y --no-install-recommends sudo
        rm -rf /var/lib/apt/lists/*
    elif command -v dnf >/dev/null 2>&1; then dnf install -y sudo && dnf clean all
    elif command -v microdnf >/dev/null 2>&1; then microdnf install -y sudo
    elif command -v yum >/dev/null 2>&1; then yum install -y sudo && yum clean all
    elif command -v zypper >/dev/null 2>&1; then zypper --non-interactive install sudo
    fi
fi
printf '%s\n' "$identity" > /opt/orbit/framework
"""


def framework_identity(
    *, user: str, vm: bool, multinode: bool = False, arch: Arch = Arch.X86_64
) -> str:
    """Everything the Linux framework is built from, for a container image or, with its boot
    unit, a VM disk, so a change to any of it rebuilds it."""
    platform = "linux-arm64" if arch is Arch.ARM64 else "linux"
    return content_hash(
        {
            "guestd": _guestd_digests(),
            "cua_driver": _CUA_DRIVER[platform][1],
            "python": _PYTHON[platform][1],
            "setup": _SETUP,
            "unit": _GUEST_UNIT if vm else None,
            "volumes": (_VOLUMES_UNIT, _VOLUMES_SCRIPT.read_text()) if vm else None,
            "user": user,
            # Only when added, so every other Task's image keeps its identity.
            **({"multinode_ssh": MULTINODE_SSH_IMAGE} if multinode else {}),
        }
    )


def windows_framework_identity(*, user: str, platform: WindowsVmPlatform) -> str:
    """Everything the Windows framework is built from, for the VM platform it is framed for,
    so a change to any of it reframes."""
    return content_hash(
        {
            "guestd": _guestd_digests(),
            "cua_driver": _CUA_DRIVER["windows"][1],
            "python": _PYTHON["windows"][1],
            "installer": hashlib.sha256(_WINDOWS_INSTALLER.read_bytes()).hexdigest(),
            "guestd_clients": platform.guestd_clients,
            "sudo_grant": platform.sudo_grant.value,
            "user": user,
        }
    )


def macos_framework_identity(*, user: str) -> str:
    """Everything the macOS framework is installed from, so a change to any of it reframes.

    Elevation is not part of it: as on Linux and Windows, the Provider sets it per boot.
    """
    return content_hash(
        {
            "guestd": _guestd_digests(),
            "cua_driver": _CUA_DRIVER["macos"][1],
            "python": _PYTHON["macos"][1],
            "framer": hashlib.sha256(MACOS_FRAMER.read_bytes()).hexdigest(),
            "user": user,
        }
    )


def station_framework_identity(platform: str, program: Path, *, driver: bool = True) -> str:
    """The identity of the framework a Station of ``platform`` installs (``station_framework``),
    without making it."""
    return content_hash(
        {
            "guestd": _guestd_digests(),
            "cua_driver": _CUA_DRIVER[platform][1] if driver else None,
            "python": _PYTHON[platform][1],
            "program": hashlib.sha256(program.read_bytes()).hexdigest(),
            **({"git": _PORTABLE_GIT[2]} if platform == "windows" else {}),
            **(
                {
                    "x11": STATION_X11_IMAGE,
                    "driver": hashlib.sha256(_STATION_DRIVER.encode()).hexdigest(),
                }
                if platform in _STATION_X11
                else {}
            ),
        }
    )


def station_framework(platform: str, program: Path, *, driver: bool = True) -> tuple[str, Path]:
    """The framework a Station of ``platform`` installs into one directory, as its identity
    and a gzipped tar of that directory, made once per identity: the framework's Python in
    ``python/``, Cua Driver unless the Station drives its desktops otherwise (on Windows its
    whole release in ``cua-driver/``, as on every Windows Sandbox; on Linux in ``libexec/``,
    run from ``bin/`` with the X11 libraries of ``x11/`` where the machine lacks them), on
    x86-64 Linux Orbit's X11 in ``x11/`` (``STATION_X11_IMAGE``), on Windows Git for Windows'
    portable archive as ``git.7z.exe``, which the Station unpacks itself, guestd in
    ``guestd/``, and ``program`` (the Station's own control program) at its top."""
    identity = station_framework_identity(platform, program, driver=driver)

    def fill(into: Path) -> None:
        with tarfile.open(into / "framework.tar.gz", "w:gz", compresslevel=6) as bundle:
            bundle.add(_python(platform), arcname="python")
            if driver and platform == "windows":
                bundle.add(_cua_driver(platform), arcname="cua-driver")
            elif driver:
                binary = _cua_driver(platform) / _CUA_DRIVER_BINARY[platform]
                bundle.add(binary, arcname=f"libexec/{binary.name}")
                wrapper = tarfile.TarInfo(f"bin/{binary.name}")
                wrapper.size, wrapper.mode = len(_STATION_DRIVER.encode()), 0o755
                bundle.addfile(wrapper, io.BytesIO(_STATION_DRIVER.encode()))
            if platform in _STATION_X11:
                bundle.add(_station_x11(platform), arcname="x11")
            if platform == "windows":
                bundle.add(_portable_git(), arcname="git.7z.exe")
            for name in guestd.FILES:
                bundle.add(guestd.SOURCE / name, arcname=f"guestd/{name}")
            bundle.add(program, arcname=program.name)

    root = cached(cache_root() / "station" / identity.removeprefix("sha256:")[:32], fill)
    return identity, root / "framework.tar.gz"


def _station_x11(platform: str) -> Path:
    """Orbit's X11 for a Linux Station, its ``x11`` tree, taken once per version from
    ``STATION_X11_IMAGE``: Docker's copy where it has one, as it has one built before it is
    published (``images/build.sh orbit-station-x11``), else the registry's."""
    architecture = _STATION_X11[platform]

    def fill(into: Path) -> None:
        image = into / "image.tar"
        if not _exported(STATION_X11_IMAGE, architecture, image):
            try:
                asyncio.run(_pulled_layer(STATION_X11_IMAGE, architecture, image))
            except ProviderStartError as error:
                raise ProviderStartError(
                    f"{error}; Docker has no {STATION_X11_IMAGE} either: build it with "
                    "images/build.sh orbit-station-x11"
                ) from error
        with tarfile.open(image) as tree:
            members = [
                member
                for member in tree.getmembers()
                if member.name.removeprefix("./").split("/")[0] == "x11"
            ]
            tree.extractall(into, members=members, filter="data")
        image.unlink()
        if not (into / "x11" / "bin" / "Xvfb").is_file():
            raise ProviderStartError(f"{STATION_X11_IMAGE} has no x11/bin/Xvfb")

    tag = STATION_X11_IMAGE.rpartition(":")[2]
    return cached(cache_root() / "station-x11" / tag / platform, fill) / "x11"


def _exported(reference: str, architecture: str, into: Path) -> bool:
    """Write the files of Docker's copy of ``reference`` for ``architecture`` to ``into`` as
    a tar; False where Docker has none."""
    if shutil.which("docker") is None:
        return False
    inspected = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Architecture}}", reference],
        capture_output=True,
        text=True,
        check=False,
    )
    if inspected.returncode or inspected.stdout.strip() != architecture:
        return False
    created = subprocess.run(
        ["docker", "create", reference, "unused"], capture_output=True, text=True, check=False
    )
    if created.returncode:
        raise ProviderStartError(f"could not read {reference}: {created.stderr.strip()}")
    container = created.stdout.strip()
    try:
        with into.open("wb") as output:
            exported = subprocess.run(
                ["docker", "export", container], stdout=output, stderr=subprocess.PIPE, check=False
            )
        if exported.returncode:
            raise ProviderStartError(f"could not read {reference}: {exported.stderr.decode()}")
    finally:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True, check=False)
    return True


async def _pulled_layer(reference: str, architecture: str, into: Path) -> None:
    """Download the one layer of the published ``reference`` for ``architecture`` to
    ``into``, checked against its digest."""
    source = Reference.parse(reference)
    async with Registry(api(source), connections=1) as registry:
        data, _ = await registry.manifest(source.digest or source.tag or "latest")
        manifest = json.loads(data)
        if "manifests" in manifest:
            chosen = next(
                (
                    each["digest"]
                    for each in manifest["manifests"]
                    if each.get("platform", {}).get("os") == "linux"
                    and each["platform"].get("architecture") == architecture
                ),
                None,
            )
            if chosen is None:
                raise ProviderStartError(f"{reference} is not published for linux/{architecture}")
            manifest = json.loads((await registry.manifest(chosen))[0])
        layers = manifest.get("layers") or []
        if len(layers) != 1:
            raise ProviderStartError(f"{reference} has {len(layers)} layers, not its build's one")
        digest = layers[0]["digest"]
        hasher = hashlib.sha256()
        with into.open("wb") as output:
            async with registry.blob(digest) as response:
                async for block in response.content.iter_chunked(1 << 20):
                    hasher.update(block)
                    output.write(block)
        if f"sha256:{hasher.hexdigest()}" != digest:
            raise ProviderStartError(f"the layer of {reference} did not match its digest")


def fleet_framework_identity() -> str:
    """Every framework this engine installs, as one identity.

    A Sandbox runs the framework of the engine driving it, so a Fleet Node serves a Run only
    when the two engines would install the same frameworks; the account is a placeholder,
    since each identity takes it only as a field.
    """
    return content_hash(
        {
            "linux": framework_identity(user="user", vm=False),
            "linux-vm": framework_identity(user="user", vm=True),
            "windows": windows_framework_identity(user="user", platform=QEMU_WINDOWS_PLATFORM),
            "macos": macos_framework_identity(user="user"),
        }
    )


def macos_framework_payload() -> bytes:
    """The tar stream ``framework_macos.sh`` installs: the Python, the Driver and guestd."""
    members = {
        "driver.tar.gz": macos_driver_archive(),
        **{f"guestd/{name}": (guestd.SOURCE / name).read_bytes() for name in guestd.FILES},
    }
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as bundle:
        bundle.add(_python("macos"), arcname="python")
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            bundle.addfile(info, io.BytesIO(data))
    return stream.getvalue()


def _guestd_digests() -> dict[str, str]:
    return {
        name: hashlib.sha256((guestd.SOURCE / name).read_bytes()).hexdigest()
        for name in guestd.FILES
    }


async def with_framework(
    image: str, *, user: str, keep_alive: bool = False, multinode: bool = False
) -> str:
    """Return the local identity of the container image ``image`` with the framework layer
    added.

    ``image`` is a local image ID or reference. Building is serialized per result, and an
    image that already carries this exact layer is returned unchanged. With ``keep_alive``,
    as a Harbor Task's preparation asks, the layer also replaces the image's command with
    ``KEEP_ALIVE``. The label stays the framework's, so a Provider framing a prepared image
    again, which never asks for it, keeps the command the image was prepared with. With
    ``multinode`` it also carries the nodes' OpenSSH.
    """
    identity = framework_identity(user=user, vm=False, multinode=multinode)

    def carries(config: dict) -> bool:
        framed = (config.get("Labels") or {}).get(LABEL) == identity
        return framed and (not keep_alive or config.get("Cmd") == list(KEEP_ALIVE))

    config = await _inspect(image)
    if carries(config):
        return config["Id"]
    built_from = f"{config['Id']}\n{identity}" + ("\nkeep-alive" if keep_alive else "")
    digest = hashlib.sha256(built_from.encode()).hexdigest()[:32]
    tag = f"orbit-framework:{digest}"
    root = cache_root() / "framework"
    root.mkdir(parents=True, exist_ok=True)
    with (root / f"{digest}.lock").open("a") as lock:
        await acquire_lock(lock)
        try:
            built = await _inspect(tag, missing_ok=True)
            if built and carries(built):
                return built["Id"]
            await _build(config, tag, user=user, keep_alive=keep_alive, multinode=multinode)
            return (await _inspect(tag))["Id"]
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


async def framed_disk(
    image: PreparedTaskImage,
    *,
    operating_system: OperatingSystem,
    user: str,
    windows_platform: WindowsVmPlatform,
) -> tuple[PreparedTaskImage, bool]:
    """A VM disk with the framework installed, and whether it was already there; a Windows
    disk's for ``windows_platform``.

    A disk that already carries this exact framework, such as one Orbit prepared, is used as
    it is; that is read from the disk once and then recorded. Any other disk is framed once
    per disk, framework and builder into an overlay on its base (``images.base_layer``: a
    disk Orbit pulled as it is, an uncompressed copy of any other), so framing writes only
    what it installs; the framed disk is that overlay, recorded as a layer on the disk.
    """
    identity = (
        windows_framework_identity(user=user, platform=windows_platform)
        if operating_system is OperatingSystem.WINDOWS
        else framework_identity(user=user, vm=True)
    )
    key = content_hash(
        {
            "disk": image.prepared_identity,
            "framework": identity,
            "builder": await vm_builder_identity(),
        }
    )
    root = cache_root() / "vm-builds"
    root.mkdir(parents=True, exist_ok=True)
    disk = root / f"{key.removeprefix('sha256:')}.qcow2"
    # Names the input disk when it already carried this framework, so it is checked once.
    carried = disk.with_suffix(".carried")
    source = Path(image.runtime_ref)
    with disk.with_suffix(".lock").open("a") as lock:
        await acquire_lock(lock)
        try:
            if (layer := await finished_layer(disk)) is not None:
                return _with_disk(image, disk, layer), True
            if _carried(carried) == str(source):
                return image, True
            found = await framework_on_disk(
                source, operating_system=operating_system, builder=MATERIALIZER_IMAGE
            )
            if found == identity:
                carried.write_text(json.dumps({"disk": str(source)}), encoding="utf-8")
                return image, True
            base = await base_layer(image)
            await remove_disk(disk)
            partial = disk.with_suffix(".partial")
            try:
                # Relative to where the overlay really is, as the kernel resolves its
                # ``..``: the cache may be reached through a symlink.
                code, _, stderr = await _run(
                    "qemu-img", "create", "-q", "-f", "qcow2", "-F", "qcow2",
                    "-b", os.path.relpath(base.resolve(), root.resolve()), str(partial),
                    timeout=60,
                )  # fmt: skip
                if code != 0:
                    raise ProviderStartError(
                        f"could not create the framing overlay: {stderr.strip()}"
                    )
                await frame_disk(
                    partial,
                    operating_system=operating_system,
                    user=user,
                    windows_platform=windows_platform,
                    builder=MATERIALIZER_IMAGE,
                )
                if not await valid_qcow2(partial):
                    raise ProviderStartError("framing produced no valid qcow2")
            except BaseException:
                partial.unlink(missing_ok=True)
                raise
            os.replace(partial, disk)
            layer = await record_layer(disk, image.prepared_identity)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    return _with_disk(image, disk, layer), False


def _carried(record: Path) -> str | None:
    try:
        return str(json.loads(record.read_text(encoding="utf-8"))["disk"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _with_disk(image: PreparedTaskImage, disk: Path, identity: str) -> PreparedTaskImage:
    return image.model_copy(
        update={"runtime_ref": str(disk.resolve()), "prepared_identity": identity}
    )


async def framework_on_disk(
    disk: Path, *, operating_system: OperatingSystem, builder: str
) -> str | None:
    """The framework identity a VM disk records, or None when it carries none.

    Judged by what is printed: virt-cat can print the file and still exit non-zero over
    an unrelated mount it could not follow.
    """
    _, output, _ = await run_vm_builder(
        "virt-cat", "--format", "qcow2", "--add", str(disk.resolve()),
        WINDOWS_MARKER if operating_system is OperatingSystem.WINDOWS else MARKER,
        options=("--device=/dev/kvm", "--network=none", *await chain_mounts(disk)),
        builder=builder,
        timeout=300,
    )  # fmt: skip
    found = output.strip()
    return found if re.fullmatch(r"sha256:[0-9a-f]{64}", found) else None


async def frame_disk(
    disk: Path,
    *,
    operating_system: OperatingSystem,
    user: str,
    windows_platform: WindowsVmPlatform,
    builder: str,
) -> None:
    """Install the framework into a VM disk, in place, without booting it; a Windows disk's
    for ``windows_platform``.

    ``disk`` is an overlay, which takes everything the framework writes; the layers below
    it are only read. ``builder`` is the VM builder image. Its libguestfs edits the
    disk from a small appliance VM of its own, never on the Host.
    """
    if operating_system is OperatingSystem.WINDOWS:
        await _frame_windows_disk(disk, user=user, platform=windows_platform, builder=builder)
    else:
        await _frame_linux_disk(disk, user=user, builder=builder)


async def _frame_windows_disk(
    disk: Path, *, user: str, platform: WindowsVmPlatform, builder: str
) -> None:
    """Check the disk and install the framework, by ``framework_windows.py`` in the builder."""
    identity = windows_framework_identity(user=user, platform=platform)
    driver = await asyncio.to_thread(_cua_driver, "windows")
    python = await asyncio.to_thread(_python, "windows")
    with tempfile.TemporaryDirectory(prefix="orbit-framework-") as temporary:
        context = Path(temporary)
        shutil.copytree(guestd.SOURCE, context / "guestd", ignore=_only(guestd.FILES))
        shutil.copytree(driver, context / "cua-driver")
        shutil.copy2(_WINDOWS_INSTALLER, context / "install.py")
        code, output, stderr = await run_vm_builder(
            "python3", "/framework/install.py", str(disk.resolve()), "/framework", "/python",
            "--user", user, "--identity", identity,
            "--guestd-clients", platform.guestd_clients, "--sudo-grant", platform.sudo_grant,
            options=(
                "--device=/dev/kvm", "--network=none",
                *await chain_mounts(disk, writable=True),
                "--mount", f"type=bind,src={context},dst=/framework,readonly",
                "--mount", f"type=bind,src={python},dst=/python,readonly",
            ),
            builder=builder,
            timeout=1800,
        )  # fmt: skip
    if code != 0:
        raise TaskDefinitionError(
            f"could not add the Orbit framework to the Windows disk: {_explained(stderr, output)}"
        )


async def _frame_linux_disk(disk: Path, *, user: str, builder: str) -> None:
    """Run the setup script inside the disk's own appliance VM; installing sudo uses its network."""
    identity = framework_identity(user=user, vm=True)
    driver = await asyncio.to_thread(_cua_driver, "linux")
    python = await asyncio.to_thread(_python, "linux")
    with tempfile.TemporaryDirectory(prefix="orbit-framework-") as temporary:
        context = Path(temporary)
        _stage(context, driver, user=user, vm=True)
        setup = shlex.join(["/bin/sh", "/opt/orbit/setup.sh", user, identity, "/tmp/python"])
        code, output, stderr = await run_vm_builder(
            "virt-customize",
            "--format", "qcow2", "--add", str(disk.resolve()), "--no-logfile",
            "--delete", "/opt/orbit/guestd",
            "--mkdir", "/opt/orbit",
            "--copy-in", "/framework/guestd:/opt/orbit",
            "--upload", "/framework/setup.sh:/opt/orbit/setup.sh",
            "--upload", "/framework/cua-driver:/usr/local/bin/cua-driver",
            "--upload", "/framework/orbit-guestd.service:/etc/systemd/system/orbit-guestd.service",
            "--upload",
            "/framework/orbit-volumes.service:/etc/systemd/system/orbit-volumes.service",
            "--upload", "/framework/volumes.py:/opt/orbit/volumes.py",
            "--copy-in", "/python:/tmp",
            "--run-command", setup,
            "--delete", "/tmp/python",
            options=(
                "--device=/dev/kvm",
                *await chain_mounts(disk, writable=True),
                "--mount", f"type=bind,src={context},dst=/framework,readonly",
                "--mount", f"type=bind,src={python},dst=/python,readonly",
            ),
            builder=builder,
            timeout=1800,
        )  # fmt: skip
    if code != 0:
        raise TaskDefinitionError(
            f"could not add the Orbit framework to the VM disk: {_explained(stderr, output)}"
        )


def _explained(stderr: str, stdout: str = "") -> str:
    """What a framing script said was wrong, else the tail of what it printed.

    Once each: buildx repeats a failed step's output in its summary.
    """
    said = dict.fromkeys(
        line.split("Orbit: ", 1)[1]
        for line in f"{stderr}\n{stdout}".splitlines()
        if "Orbit: " in line
    )
    return " ".join(said) if said else stderr.strip()[-2000:]


def container_framework(
    *, user: str, keep_alive: bool, multinode: bool = False, arch: Arch = Arch.X86_64
) -> tuple[list[str], list[str]]:
    """The framework layer's instructions below its ``FROM``, which a container image builds
    from a context :func:`stage_container_framework` laid out: those before the base's own
    account is restored, and those after it."""
    identity = framework_identity(user=user, vm=False, multinode=multinode, arch=arch)
    body = [
        "USER root",
        "COPY guestd/ /opt/orbit/guestd/",
        "COPY --chmod=0755 cua-driver /usr/local/bin/cua-driver",
        "COPY setup.sh /opt/orbit/setup.sh",
        # Outside root's /opt/orbit, as the agent runs its ssh too.
        *([f"COPY --from={MULTINODE_SSH_IMAGE} /openssh/ {SSH}/"] if multinode else []),
        # Mounted, not copied: a copy would land in the layer once more when setup takes it
        # into /opt/orbit-python.
        "RUN --mount=type=bind,from=python,target=/tmp/python "
        + json.dumps(["/bin/sh", "/opt/orbit/setup.sh", user, identity, "/tmp/python"]),
    ]
    tail = [f"CMD {json.dumps(list(KEEP_ALIVE))}"] if keep_alive else []
    return body, [*tail, f"LABEL {LABEL}={json.dumps(identity)}"]


def linux_python(arch: Arch) -> Path:
    """The framework's Python for Linux on ``arch``: its ``python`` tree, fetched once."""
    return _python("linux-arm64" if arch is Arch.ARM64 else "linux")


def stage_container_framework(context: Path, arch: Arch = Arch.X86_64) -> Path:
    """Lay out the files a container image's framework layer copies in ``context``; return
    the framework's Python, which the build mounts as the ``python`` context."""
    platform = "linux-arm64" if arch is Arch.ARM64 else "linux"
    _stage(context, _cua_driver(platform), user="", vm=False)
    return _python(platform)


async def _build(base: dict, tag: str, *, user: str, keep_alive: bool, multinode: bool) -> None:
    base_tag = f"orbit-framework-base:{base['Id'].removeprefix('sha256:')}"
    code, _, stderr = await _run("docker", "tag", base["Id"], base_tag)
    if code != 0:
        raise ProviderStartError(f"could not reference the Task image: {stderr.strip()}")
    with tempfile.TemporaryDirectory(prefix="orbit-framework-") as temporary:
        context = Path(temporary)
        python = await asyncio.to_thread(stage_container_framework, context)
        body, tail = container_framework(user=user, keep_alive=keep_alive, multinode=multinode)
        restored = [f"USER {base['User']}"] if base.get("User") else []
        lines = [f"FROM {base_tag}", *body, *restored, *tail]
        (context / "Dockerfile").write_text("\n".join(lines) + "\n")
        code, _, stderr = await _run(
            "docker", "buildx", "build", "--builder", await daemon_builder(run=_run),
            "--provenance=false", "--sbom=false",
            "--build-context", f"python={python}",
            "--tag", tag, str(context), timeout=1800,
        )  # fmt: skip
    if code != 0:
        # The setup script explains what the image lacks; buildx's own summary does not.
        raise TaskDefinitionError(
            f"could not add the Orbit framework layer to the Task image: {_explained(stderr)}"
        )


def _stage(context: Path, driver: Path, *, user: str, vm: bool) -> None:
    """Lay out what the Linux framework installs, for either installation path."""
    shutil.copytree(guestd.SOURCE, context / "guestd", ignore=_only(guestd.FILES))
    shutil.copy2(driver / "cua-driver", context / "cua-driver")
    (context / "setup.sh").write_text(_SETUP)
    if vm:
        (context / "orbit-guestd.service").write_text(_GUEST_UNIT.format(user=user))
        (context / "orbit-volumes.service").write_text(_VOLUMES_UNIT)
        shutil.copy2(_VOLUMES_SCRIPT, context / "volumes.py")


def _only(names: tuple[str, ...]):  # type: ignore[no-untyped-def]
    return lambda directory, entries: [entry for entry in entries if entry not in names]


def _cua_driver(platform: str) -> Path:
    """The pinned Cua Driver release files, downloaded once and verified against the release."""
    asset, sha256 = _CUA_DRIVER[platform]

    def unpack(payload: bytes, into: Path) -> None:
        for name, data in _archive_files(asset, payload):
            (into / name).write_bytes(data)
        binary = into / _CUA_DRIVER_BINARY[platform]
        if not binary.is_file():
            raise ProviderStartError(f"Cua Driver archive has no {binary.name}")
        binary.chmod(0o755)

    return fetched(
        cache_root() / "cua-driver" / CUA_DRIVER_VERSION / platform,
        "https://github.com/trycua/cua/releases/download/"
        f"cua-driver-rs-v{CUA_DRIVER_VERSION}/{asset}",
        sha256,
        unpack,
        what="Cua Driver",
    )


def _python(platform: str) -> Path:
    """The framework's Python for one guest platform: its ``python`` tree."""
    asset, sha256 = _PYTHON[platform]

    def unpack(payload: bytes, into: Path) -> None:
        with tarfile.open(fileobj=io.BytesIO(payload)) as bundle:
            bundle.extractall(into, filter="data")
        if not (into / "python").is_dir():
            raise ProviderStartError(f"{asset} has no python directory")

    return (
        fetched(
            cache_root() / "python" / PYTHON_RELEASE / platform,
            "https://github.com/astral-sh/python-build-standalone/releases/download/"
            f"{PYTHON_RELEASE}/{urllib.parse.quote(asset)}",
            sha256,
            unpack,
            what="the framework's Python",
        )
        / "python"
    )


def _portable_git() -> Path:
    """Git for Windows' pinned portable release, downloaded once and verified: a 7-Zip archive
    that unpacks itself on Windows, which Python's own library cannot unpack."""
    tag, asset, sha256 = _PORTABLE_GIT

    def keep(payload: bytes, into: Path) -> None:
        (into / asset).write_bytes(payload)

    files = fetched(
        cache_root() / "git-for-windows" / GIT_FOR_WINDOWS,
        f"https://github.com/git-for-windows/git/releases/download/{tag}/{asset}",
        sha256,
        keep,
        what="Git for Windows",
    )
    return files / asset


def macos_driver_archive() -> bytes:
    """The macOS release as published: its signed app bundle must stay whole."""
    asset, sha256 = _CUA_DRIVER["macos"]

    def keep(payload: bytes, into: Path) -> None:
        (into / asset).write_bytes(payload)

    files = fetched(
        cache_root() / "cua-driver" / CUA_DRIVER_VERSION / "macos",
        "https://github.com/trycua/cua/releases/download/"
        f"cua-driver-rs-v{CUA_DRIVER_VERSION}/{asset}",
        sha256,
        keep,
        what="Cua Driver",
    )
    return (files / asset).read_bytes()


def _archive_files(asset: str, payload: bytes) -> Iterator[tuple[str, bytes]]:
    """The regular files of a release archive, by base name only."""
    if asset.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(payload)) as bundle:
            for info in bundle.infolist():
                if not info.is_dir():
                    yield PureWindowsPath(info.filename).name, bundle.read(info)
        return
    with tarfile.open(fileobj=io.BytesIO(payload)) as bundle:
        for member in bundle.getmembers():
            source = bundle.extractfile(member) if member.isfile() else None
            if source is not None:
                yield PureWindowsPath(member.name).name, source.read()


async def _inspect(reference: str, *, missing_ok: bool = False) -> dict:
    code, output, stderr = await _run(
        "docker", "image", "inspect", "--format",
        '{{json .Config}}{{"\\n"}}{{.Id}}', reference, timeout=60,
    )  # fmt: skip
    if code != 0:
        if missing_ok:
            return {}
        raise ProviderStartError(f"could not inspect image {reference}: {stderr.strip()}")
    config, _, image_id = output.strip().rpartition("\n")
    loaded = json.loads(config or "null") or {}
    loaded["Id"] = image_id.strip()
    return loaded


async def vm_builder_identity() -> str:
    """The VM builder's identity, the same on every Host: the digest its registry gives the
    image, pulled first when this Host lacks it. Docker's image ID is not the same: a store
    of image layers gives the image's config digest, the containerd store its index's. A
    builder built on this Host, which no registry names, is known by its image ID."""
    found = await _registry_digests(MATERIALIZER_IMAGE)
    if found is None:
        code, _, stderr = await _run("docker", "pull", MATERIALIZER_IMAGE, timeout=900)
        found = await _registry_digests(MATERIALIZER_IMAGE) if code == 0 else None
        if found is None:
            raise ProviderStartError(
                f"could not acquire image {MATERIALIZER_IMAGE}: {stderr.strip()}"
            )
    digests, image_id = found
    repository = _repository(MATERIALIZER_IMAGE)
    return next(
        (
            digest
            for name, _, digest in (entry.partition("@") for entry in digests)
            if name == repository
        ),
        image_id,
    )


async def _registry_digests(reference: str) -> tuple[list[str], str] | None:
    """The ``repository@digest`` names registries give the local image ``reference``, and
    its image ID; None when this Host has no such image."""
    code, output, _ = await _run(
        "docker", "image", "inspect", "--format",
        '{{json .RepoDigests}}{{"\\n"}}{{.Id}}', reference, timeout=60,
    )  # fmt: skip
    if code != 0:
        return None
    digests, _, image_id = output.strip().rpartition("\n")
    return list(json.loads(digests or "null") or ()), image_id.strip()


def _repository(reference: str) -> str:
    """``reference`` without its tag or digest, as Docker names a repository."""
    name = reference.partition("@")[0]
    head, slash, last = name.rpartition("/")
    return f"{head}{slash}{last.partition(':')[0]}"


async def run_vm_builder(
    *command: str,
    options: Sequence[str] = (),
    builder: str = MATERIALIZER_IMAGE,
    timeout: float,
) -> tuple[int, str, str]:
    """Run ``command``, its first word the program, in a container of the VM builder image
    ``builder`` with the ``docker run`` ``options``: ``docker run --rm`` that ends with this
    call, as killing the client alone would leave the container running, still writing into
    files this process has given up."""
    name = f"orbit-framework-{uuid.uuid4().hex[:12]}"
    program, *arguments = command
    try:
        return await _run(
            "docker", "run", "--rm", *HELPER_RUNTIME, "--name", name, *options,
            "--entrypoint", program, builder, *arguments,
            timeout=timeout,
        )  # fmt: skip
    except BaseException:
        with contextlib.suppress(Exception):
            await asyncio.shield(_run("docker", "rm", "--force", name, timeout=60))
        raise


async def _run(*argv: str, timeout: float = 300) -> tuple[int, str, str]:
    return await run(*argv, timeout=timeout)
