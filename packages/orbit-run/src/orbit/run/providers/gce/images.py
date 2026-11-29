"""The GCE images a Task's Sandboxes boot.

A GCE image is a whole disk: GCE keeps no layers, and nothing edits a disk before it boots.
So the qcow2 a Task names becomes a GCE image once, whole, and whatever is built on it is
built in a VM booted from that image and saved as an image of its own:

- A base image, ``orbit-base-<hash>``, per disk, operating system, framework, VM builder and
  GCE adaptation. The disk is resolved and framed as for QEMU, but for where it will run
  (``WINDOWS_PLATFORM``: guestd admits IAP's range, and the boot service reads the grant of
  elevation from instance metadata). A Linux disk then gets, in an overlay the VM builder
  writes offline, DHCP in place of the QEMU runner's static network, public resolvers, and
  a unit that binds the bochs driver to GCE's display. The chain is flattened to a raw
  disk, packed as GCE imports one and uploaded through the staging bucket. A Windows import
  then boots once more to install Google's display driver (GGA), and that VM's disk is the
  base.
- A Task image, ``orbit-task-<hash>``, per base, build context, builder and resources: the
  Task's build script runs in a VM of the base, as on QEMU, and the VM's disk is saved.
- A GPU Task's image gets NVIDIA's driver first, in a build VM with the fewest GPUs GCE
  attaches of a model the Task accepts, the first in its order GCE has room for; an image
  the Task uses directly gets only that, ``orbit-gpu-<hash>``.

Every image is named by the hash of what it is made from, which is its prepared identity,
since GCE gives no digest of a disk, and its description lists what the hash covers. One of
that name is used as it is. One process of a Host makes each, under a lock in the Orbit
cache; a name another Host takes first (``alreadyExists``) is waited for.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import io
import json
import logging
import os
import shutil
import tarfile
import urllib.parse
import urllib.request
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from orbit.core.errors import ConfigError, ProviderCapabilityError, ProviderStartError
from orbit.core.ids import content_hash
from orbit.core.sandbox import ImageRef, PreparedTaskImage, Sandbox, SandboxRequest
from orbit.core.taskspec import ImageKind, NetworkMode, NetworkPolicy, OperatingSystem, Resources
from orbit.run.framework import (
    SudoGrantSource,
    WindowsVmPlatform,
    framed_disk,
    framework_identity,
    run_vm_builder,
    vm_builder_identity,
    windows_framework_identity,
)
from orbit.run.images import (
    BUILD_VM_CPUS,
    BUILD_VM_MEMORY_MB,
    acquire_lock,
    chain_mounts,
    resolve_vm_image,
)
from orbit.run.oci import Reference, Registry
from orbit.run.process import run
from orbit.run.providers.gce.api import GCLOUD, MANAGED_LABEL, GceError, stderr_tail
from orbit.run.providers.gce.iap import gcloud_environment
from orbit.run.providers.gce.machines import GceGpu, machines_for
from orbit.run.providers.gce.setup import IAP_RANGE
from orbit.run.sources import cache_root, cached

if TYPE_CHECKING:
    from orbit.run.providers.gce.provider import GceProvider, GceSandbox

__all__ = [
    "GUEST_OS_FEATURES",
    "IMAGE_LABEL",
    "WINDOWS_PLATFORM",
    "BuildStep",
    "GceImages",
    "TaskBuild",
    "build_gpus",
    "builder_resources",
    "gpu_driver_identity",
    "linux_adaptation",
    "pack_command",
]

_logger = logging.getLogger("orbit.execution")

#: A GCE VM: IAP reaches guestd, from its range alone, and the boot service reads
#: ``orbit-sudo`` from the instance's metadata.
WINDOWS_PLATFORM = WindowsVmPlatform(
    guestd_clients=IAP_RANGE, sudo_grant=SudoGrantSource.GCE_METADATA
)
#: The label that says what an image is: ``base``, ``import``, ``task`` or ``gpu``.
IMAGE_LABEL = "orbit-run-image"
#: Every Orbit image boots with UEFI and takes gVNIC, which some machine series require.
GUEST_OS_FEATURES = ("UEFI_COMPATIBLE", "GVNIC")
#: How long a Host waits for an image another one is making.
_WAIT_SEC = 3600.0
_POLL_SEC = 10.0
_GIB = 1 << 30
#: Characters of the recipe's hash an image's name keeps: ``orbit-base-`` and 40 fit GCE's
#: 63.
_NAME_HASH = 40

# --- the Linux adaptation ---------------------------------------------------------------

#: The base's own file sets the QEMU runner's static address; GCE gives one over DHCP.
_NETWORK = """\
[Match]
Name=en*

[Network]
DHCP=ipv4
"""
#: The metadata server, which DHCP names, resolves nothing under the network's DNS policy,
#: so names go to public resolvers over the VM's own egress, which a sealed VM lacks.
_RESOLVED = """\
[Resolve]
DNS=8.8.8.8 1.1.1.1
Domains=~.
"""
#: GCE's display (PCI 1ae0:a002) speaks bochs' interface, but the bochs driver does not
#: know its id, and without it GNOME has only the firmware's 1920x1080.
_DISPLAY_SCRIPT = """\
set -eu
for device in /sys/bus/pci/devices/*; do
    if [ "$(cat "$device/vendor")" = 0x1ae0 ] && [ "$(cat "$device/device")" = 0xa002 ]; then
        if [ ! -e "$device/driver" ]; then
            modprobe bochs
            echo "1ae0 a002" > /sys/bus/pci/drivers/bochs-drm/new_id
        fi
    fi
done
"""
_DISPLAY_UNIT = """\
[Unit]
Description=Orbit: bind GCE's display to the bochs DRM driver
Before=display-manager.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh /opt/orbit/gce-display.sh

[Install]
WantedBy=multi-user.target
"""
_DISPLAY_UNIT_PATH = "/etc/systemd/system/orbit-gce-display.service"

# --- Windows' display driver ------------------------------------------------------------

#: Google's GGA display driver: without it a VM with no GPU offers only 1920x1080.
GGA_VERSION = "1.1.9@23"
GGA_SHA256 = "b58d41ae9bbdfc56e762b7d137e48b247559d74baffef90189c55c67a43022a2"
GGA_URL = (
    "https://packages.cloud.google.com/yuck/pool/google-compute-engine-stable/"
    f"{GGA_SHA256}-google-compute-engine-driver-gga-x86_64-{GGA_VERSION}.goo"
)
#: The package's Windows 10 driver, in its ``win10.0`` directory.
_GGA_FILES = ("gga.inf", "gga.cat", "gga.sys")
_GGA_TARGET = r"C:\ProgramData\Orbit\gga"
_GGA_INSTALL = rf"""
$ErrorActionPreference = 'Stop'
$output = & pnputil.exe /add-driver '{_GGA_TARGET}\gga.inf' /install | Out-String
$code = $LASTEXITCODE
Remove-Item -LiteralPath '{_GGA_TARGET}' -Recurse -Force
# 3010: installed, for the device to use from the next boot.
if ($code -ne 0 -and $code -ne 3010) {{ throw "pnputil exited $($code): $output" }}
if ((& pnputil.exe /enum-drivers | Out-String) -notmatch 'gga\.inf') {{
    throw "pnputil lists no gga.inf after installing it: $output"
}}
"""

# --- NVIDIA's driver --------------------------------------------------------------------

#: NVIDIA's GRID 21.1 driver for Windows, which a vWS accelerator needs for a desktop.
GRID_URL = (
    "https://storage.googleapis.com/nvidia-drivers-us-public/GRID/vGPU21.1/"
    "621.40_grid_win10_win11_server2022_server_2025_dch_64bit_international.exe"
)
GRID_SHA256 = "1b2ae7077bd624ad30dd4f974f00fe63223a19743c311aa70c80b9773514cbbc"
_WINDOWS_GPU_DRIVER = rf"""
$ErrorActionPreference = 'Stop'
$installer = 'C:\ProgramData\Orbit\nvidia-grid.exe'
& curl.exe --fail --silent --show-error --location --retry 3 --output $installer '{GRID_URL}'
if ($LASTEXITCODE) {{ throw "downloading the driver failed (curl exited $LASTEXITCODE)" }}
$found = (Get-FileHash -Algorithm SHA256 -LiteralPath $installer).Hash.ToLower()
if ($found -ne '{GRID_SHA256}') {{ throw "the downloaded driver's SHA-256 is $found" }}
$setup = Start-Process -FilePath $installer -ArgumentList '-s','-noreboot','-clean' -Wait -PassThru
Remove-Item -LiteralPath $installer -Force
# The installer leaves the package it unpacked here.
$unpacked = Join-Path $env:SystemDrive 'NVIDIA'
Remove-Item -LiteralPath $unpacked -Recurse -Force -ErrorAction SilentlyContinue
if ($setup.ExitCode) {{ throw "the driver's installer exited $($setup.ExitCode)" }}
$gpus = & nvidia-smi.exe --query-gpu=name,driver_version --format=csv,noheader | Out-String
if ($LASTEXITCODE -or -not $gpus.Trim()) {{
    throw "nvidia-smi sees no GPU after the install: $gpus"
}}
"""
#: Ubuntu's prebuilt, signed NVIDIA modules, per kernel of a Linux base, and the userspace
#: of the same driver.
_LINUX_NVIDIA_MODULES = {"6.8.0-151-generic": "6.8.0-151.151"}
_LINUX_NVIDIA_VERSION = "595.91.07"
_LINUX_NVIDIA_USERSPACE = f"{_LINUX_NVIDIA_VERSION}-0ubuntu0.24.04.1"
#: The root filesystem a Linux build VM that installs the driver has beyond its image's
#: disk, which leaves too little room for the driver's packages (AGENTS.md, "The Linux
#: driver needs room the base lacks").
_LINUX_DRIVER_ROOM_MB = 4096
#: Run as root: the kernel, its modules' package version, the userspace's.
_LINUX_GPU_DRIVER = """\
set -eu
kernel="$1"
modules="$2"
userspace="$3"
# The module package links its modules into this kernel's tree only when the kernel's image
# is in /boot, and the base keeps it beside its modules.
if [ ! -e "/boot/vmlinuz-$kernel" ]; then
    mkdir -p /boot
    ln -s "/usr/lib/modules/$kernel/vmlinuz" "/boot/vmlinuz-$kernel"
fi
export DEBIAN_FRONTEND=noninteractive
apt-get update
# The whole driver, as other Providers give a GPU Sandbox the Host's: CUDA, OpenGL, EGL and
# Vulkan, the video decoder and encoder, and frame capture.
apt-get install -y --no-install-recommends \\
    "linux-modules-nvidia-595-server-$kernel=$modules" \\
    "nvidia-utils-595-server=$userspace" \\
    "libnvidia-compute-595-server=$userspace" \\
    "libnvidia-gl-595-server=$userspace" \\
    "libnvidia-decode-595-server=$userspace" \\
    "libnvidia-encode-595-server=$userspace" \\
    "libnvidia-fbc1-595-server=$userspace"
# Their postinst indexes the modules against the kernel's System.map, which the base lacks
# too, so modprobe would not find them.
depmod -a "$kernel"
rm -rf /var/lib/apt/lists/*
"""

#: Something done in a build VM before it is saved.
BuildStep = Callable[["GceSandbox"], Awaitable[None]]


@dataclass(frozen=True)
class TaskBuild:
    """A Task's build script on a base, as Task preparation describes it."""

    contract: str
    """The build contract: which script runs, where and as whom."""
    context_identity: str
    """What the build reads from ``environment/``."""
    image_source_identity: str
    storage_mb: int | None
    """The Task's storage, which the build VM's disk, and so the image's, is sized by."""
    run: Callable[[Sandbox], Awaitable[None]]
    """Runs the script in the build VM: stages the context, runs it, removes the inputs and
    refuses inputs that changed meanwhile."""


@dataclass(frozen=True)
class _Recipe:
    """What one image is made from. The hash of ``parts`` is its key, which names it."""

    kind: str
    parts: Mapping[str, object]
    #: Said in the description, outside the key.
    notes: Mapping[str, object] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return content_hash(dict(self.parts))

    @property
    def name(self) -> str:
        return f"orbit-{self.kind}-{self.key.removeprefix('sha256:')[:_NAME_HASH]}"

    @property
    def labels(self) -> dict[str, str]:
        return {MANAGED_LABEL: "true", IMAGE_LABEL: self.kind}

    @property
    def description(self) -> str:
        return json.dumps(
            {"orbit": self.kind, "key": self.key, **self.parts, **self.notes},
            sort_keys=True,
            separators=(",", ":"),
        )

    def renamed(self, kind: str) -> _Recipe:
        """The same recipe under another kind, which only its name and label say."""
        return _Recipe(kind, self.parts, self.notes)


class GceImages:
    """The images one GCE Provider prepares, in its project."""

    def __init__(self, provider: GceProvider) -> None:
        self._provider = provider

    @property
    def _project(self) -> str:
        return self._provider.api.project

    def image_path(self, name: str) -> str:
        """The image's resource path, the ``runtime_ref`` of a GCE prepared image."""
        return f"projects/{self._project}/global/images/{name}"

    async def prepared(self, image: ImageRef | PreparedTaskImage) -> PreparedTaskImage:
        """``image``, an image this Provider prepared, once it is checked. A VM disk named by
        reference is refused: it becomes an image only for a Task's operating system and
        account, which Task preparation gives (:meth:`base_image`)."""
        if isinstance(image, PreparedTaskImage):
            return await self.check(image)
        raise ProviderCapabilityError(
            "GCE makes a VM disk into an image for a Task's operating system and account; "
            "prepare it through its Task"
        )

    async def check(self, image: PreparedTaskImage) -> PreparedTaskImage:
        """``image``, once GCE shows it ready and made from what it was prepared from."""
        prefix = self.image_path("")
        if image.kind is not ImageKind.VM or not image.runtime_ref.startswith(prefix):
            raise ProviderCapabilityError(
                f"GCE boots the images it prepared in {self._project}, not {image.runtime_ref}"
            )
        name = image.runtime_ref.removeprefix(prefix)
        found = await self._provider.api.get_image(name)
        status = "missing" if found is None else found.get("status")
        if found is None or status != "READY":
            raise ProviderStartError(f"GCE image {name} is {status}; prepare its Task again")
        if _described_key(found) != image.prepared_identity:
            raise ProviderStartError(
                f"GCE image {name} was made from {_described_key(found)}, "
                f"not {image.prepared_identity}"
            )
        return image

    async def base_image(
        self, image: ImageRef, *, operating_system: OperatingSystem, user: str
    ) -> tuple[PreparedTaskImage, bool]:
        """The base image of the VM disk ``image`` names, and whether it already existed."""
        if image.kind is not ImageKind.VM or operating_system is OperatingSystem.MACOS:
            raise ProviderCapabilityError("GCE runs Linux and Windows VM images only")
        identity, pinned = await _named_disk(image)
        recipe = _Recipe(
            "base",
            {
                "disk": identity,
                "os": operating_system.value,
                "framework": _framework(operating_system, user),
                "vm_builder": await vm_builder_identity(),
                "adaptation": adaptation_identity(operating_system),
            },
            {"reference": pinned},
        )
        prepared = PreparedTaskImage(
            kind=ImageKind.VM,
            source="external-ref",
            input_identity=identity,
            runtime_ref=self.image_path(recipe.name),
            prepared_identity=recipe.key,
            resolved_reference=pinned,
        )

        async def make() -> None:
            # Only now the disk itself: a Host that finds the image never pulls it.
            disk = await resolve_vm_image(ImageRef(kind=ImageKind.VM, reference=_path(pinned)))
            if disk.prepared_identity != identity:
                raise ProviderStartError(f"{pinned} changed while it was prepared")
            await self._make_base(disk, recipe, operating_system=operating_system, user=user)

        return prepared, not await self._ensure(recipe, make)

    async def gpu_image(
        self,
        base: PreparedTaskImage,
        *,
        operating_system: OperatingSystem,
        user: str,
        gpus: Sequence[GceGpu],
        storage_mb: int | None,
    ) -> tuple[PreparedTaskImage, bool]:
        """``base``, an image a Task uses directly, with NVIDIA's driver installed on a GPU
        of one of ``gpus``' models, and whether it already existed."""
        storage_mb = await self._driver_room(base, storage_mb, operating_system)
        resources = builder_resources(storage_mb, gpus)
        recipe = _Recipe(
            "gpu",
            {
                "base": base.prepared_identity,
                "builder": _gpu_builder(operating_system, gpus),
                "resources": resources.model_dump(mode="json"),
            },
        )
        prepared = base.model_copy(
            update={"runtime_ref": self.image_path(recipe.name), "prepared_identity": recipe.key}
        )

        async def make() -> None:
            await self._build(
                base,
                recipe,
                operating_system=operating_system,
                user=user,
                resources=resources,
                steps=(_gpu_driver(operating_system),),
            )

        return prepared, not await self._ensure(recipe, make)

    async def task_image(
        self,
        base: PreparedTaskImage,
        build: TaskBuild,
        *,
        operating_system: OperatingSystem,
        user: str,
        gpus: Sequence[GceGpu],
    ) -> tuple[PreparedTaskImage, bool]:
        """The Task's build on ``base``, with NVIDIA's driver installed first on a GPU of one
        of ``gpus``' models when it names any, and whether it already existed."""
        builder = content_hash(
            {
                "contract": build.contract,
                "provider": "gce",
                "framework": _framework(operating_system, user),
                **({"gpu": _gpu_builder(operating_system, gpus)} if gpus else {}),
            }
        )
        storage_mb = build.storage_mb
        if gpus:
            storage_mb = await self._driver_room(base, storage_mb, operating_system)
        resources = builder_resources(storage_mb, gpus)
        recipe = _Recipe(
            "task",
            {
                "base": base.prepared_identity,
                "context": build.context_identity,
                "builder": builder,
                "resources": resources.model_dump(mode="json"),
            },
            {"source": build.image_source_identity},
        )
        prepared = PreparedTaskImage(
            kind=ImageKind.VM,
            source="solver-local",
            input_identity=recipe.key,
            image_source_identity=build.image_source_identity,
            runtime_ref=self.image_path(recipe.name),
            prepared_identity=recipe.key,
            # The disk the Task named, and the base image made of it.
            base_materials=tuple(dict.fromkeys((base.input_identity, base.prepared_identity))),
            builder_identity=builder,
        )
        steps = (*((_gpu_driver(operating_system),) if gpus else ()), build.run)

        async def make() -> None:
            await self._build(
                base,
                recipe,
                operating_system=operating_system,
                user=user,
                resources=resources,
                steps=steps,
            )

        return prepared, not await self._ensure(recipe, make)

    async def _driver_room(
        self, base: PreparedTaskImage, storage_mb: int | None, operating_system: OperatingSystem
    ) -> int | None:
        """The storage of a build VM that installs NVIDIA's driver on ``base``: on Linux, at
        least ``_LINUX_DRIVER_ROOM_MB`` beyond the image's disk, which a Sandbox's
        ``storage_mb``, at least the root it gets, may leave too little room in."""
        if operating_system is not OperatingSystem.LINUX:
            return storage_mb
        found = await self._ready(base.runtime_ref.removeprefix(self.image_path("")))
        if found is None:
            raise ProviderStartError(f"GCE image {base.runtime_ref} is gone")
        least = int(found.get("diskSizeGb") or 0) * 1024 + _LINUX_DRIVER_ROOM_MB
        return max(storage_mb or 0, least)

    # --- making images -------------------------------------------------------------

    async def _ensure(self, recipe: _Recipe, make: Callable[[], Awaitable[None]]) -> bool:
        """Make the image ``recipe`` names unless it is ready; whether this made it."""
        root = cache_root() / "gce-images"
        root.mkdir(parents=True, exist_ok=True)
        with (root / f"{recipe.name}.lock").open("a") as lock:
            await acquire_lock(lock)
            try:
                if await self._ready(recipe.name) is not None:
                    return False
                started = asyncio.get_running_loop().time()
                await make()
                _logger.info(
                    "made GCE image %s in %.0fs",
                    recipe.name,
                    asyncio.get_running_loop().time() - started,
                )
                return True
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    async def _ready(self, name: str) -> dict[str, Any] | None:
        """The image once it is ready, after waiting out one being made; None once there is
        none, a failed one deleted."""
        api = self._provider.api
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _WAIT_SEC
        while True:
            found = await api.get_image(name)
            if found is None:
                return None
            status = found.get("status")
            if status == "READY":
                return found
            if status == "FAILED":
                await api.delete_image(name)
                return None
            if loop.time() >= deadline:
                raise ProviderStartError(
                    f"GCE image {name} was still {status} after {_WAIT_SEC:g}s"
                )
            await asyncio.sleep(_POLL_SEC)

    async def _made_elsewhere(self, name: str) -> None:
        """Wait for the image another Host named first."""
        if await self._ready(name) is None:
            raise ProviderStartError(
                f"another Host began GCE image {name} and did not finish it; prepare again"
            )

    async def _make_base(
        self,
        disk: PreparedTaskImage,
        recipe: _Recipe,
        *,
        operating_system: OperatingSystem,
        user: str,
    ) -> None:
        framed, _ = await framed_disk(
            disk, operating_system=operating_system, user=user, windows_platform=WINDOWS_PLATFORM
        )
        work = cache_root() / "gce-images" / recipe.name
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            top = Path(framed.runtime_ref)
            if operating_system is OperatingSystem.LINUX:
                await self._import(await _adapted(top, work), recipe, work)
                return
            # Windows boots it once to install the display driver, then that disk is the base.
            imported = recipe.renamed("import")
            if await self._ready(imported.name) is None:
                await self._import(top, imported, work)
            shutil.rmtree(work, ignore_errors=True)
            boot = PreparedTaskImage(
                kind=ImageKind.VM,
                source="external-ref",
                input_identity=disk.input_identity,
                runtime_ref=self.image_path(imported.name),
                prepared_identity=imported.key,
                resolved_reference=self.image_path(imported.name),
            )
            await self._build(
                boot,
                recipe,
                operating_system=operating_system,
                user=user,
                resources=builder_resources(None, ()),
                steps=(_install_gga,),
            )
            await self._provider.api.delete_image(imported.name)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    async def _import(self, disk: Path, recipe: _Recipe, work: Path) -> None:
        """Make ``disk``, a qcow2 chain, the image ``recipe`` names: flattened to a raw disk
        of whole GiB, packed, uploaded to the staging bucket and imported from there."""
        bucket = self._provider.config.image_staging_bucket
        if bucket is None:
            raise ConfigError(
                "the gce Provider imports VM disks through sandbox.gce.image_staging_bucket, "
                "a Cloud Storage bucket of its project"
            )
        loop = asyncio.get_running_loop()
        started = loop.time()
        raw = work / "disk.raw"
        archive = work / "disk.tar.gz"
        await _checked("qemu-img", "convert", "-O", "raw", str(disk), str(raw), timeout=3600)
        size = raw.stat().st_size
        if size % _GIB:
            whole = str(-(-size // _GIB) * _GIB)
            await _checked("qemu-img", "resize", "-q", "-f", "raw", str(raw), whole, timeout=300)
        await _checked(*pack_command(raw, archive, pigz=shutil.which("pigz") is not None))
        raw.unlink()
        packed = loop.time()
        staged = f"{bucket}/{recipe.name}-{uuid.uuid4().hex[:8]}.tar.gz"
        try:
            await _gcloud("storage", "cp", "--quiet", str(archive), f"gs://{staged}")
            archive.unlink()
            uploaded = loop.time()
            try:
                await self._provider.api.insert_image(
                    recipe.name,
                    labels=recipe.labels,
                    raw_disk_url=f"https://storage.googleapis.com/{staged}",
                    guest_os_features=GUEST_OS_FEATURES,
                    description=recipe.description,
                )
            except GceError as error:
                if not error.already_exists:
                    raise
                await self._made_elsewhere(recipe.name)
            _logger.info(
                "imported GCE image %s: flattened and packed in %.0fs, uploaded in %.0fs, "
                "made in %.0fs",
                recipe.name,
                packed - started,
                uploaded - packed,
                loop.time() - uploaded,
            )
        finally:
            with contextlib.suppress(Exception):
                await asyncio.shield(_gcloud("storage", "rm", "--quiet", f"gs://{staged}"))

    async def _build(
        self,
        boot: PreparedTaskImage,
        recipe: _Recipe,
        *,
        operating_system: OperatingSystem,
        user: str,
        resources: Resources,
        steps: Sequence[BuildStep],
    ) -> None:
        """Boot a build VM of ``boot``, take ``steps`` in it and save its disk as the image
        ``recipe`` names."""
        sandbox = await self._provider.create_builder(
            SandboxRequest(
                episode_id=f"image-{recipe.kind}-{recipe.key.removeprefix('sha256:')[:16]}",
                os=operating_system,
                prepared_image=boot,
                resources=resources,
                network=NetworkPolicy(mode=NetworkMode.OPEN),
                sudo=True,
                user=user,
            )
        )
        try:
            for step in steps:
                await step(sandbox)
            try:
                await sandbox.save_image(
                    recipe.name, labels=recipe.labels, description=recipe.description
                )
            except GceError as error:
                if not error.already_exists:
                    raise
                await self._made_elsewhere(recipe.name)
        finally:
            await asyncio.shield(sandbox.destroy())


# --- what an image is made from ----------------------------------------------------------


async def _named_disk(image: ImageRef) -> tuple[str, str]:
    """The identity of the disk ``image`` names, and the reference pinned to it, as
    ``images.resolve_vm_image`` resolves it, without fetching a registry disk."""
    named = _path(image.reference)
    if Path(named).is_absolute():
        disk = await resolve_vm_image(ImageRef(kind=ImageKind.VM, reference=named))
        assert disk.resolved_reference is not None
        return disk.prepared_identity, disk.resolved_reference
    reference = Reference.parse(named)
    digest = reference.digest
    if digest is None:
        async with Registry(reference, connections=1) as registry:
            data, _ = await registry.manifest(reference.tag or "latest")
        digest = f"sha256:{hashlib.sha256(data).hexdigest()}"
    return digest, reference.pinned(digest)


def _path(reference: str) -> str:
    """A reference as ``resolve_vm_image`` takes it: a local disk by its path, not its
    ``file:`` URI."""
    if not reference.startswith("file://"):
        return reference
    return urllib.parse.unquote(urllib.parse.urlsplit(reference).path)


def adaptation_identity(operating_system: OperatingSystem) -> str:
    """Everything that makes a framed disk a GCE base besides the framework, so a change to
    any of it imports again."""
    adapted: dict[str, object] = (
        {"gga": GGA_SHA256, "install": _GGA_INSTALL}
        if operating_system is OperatingSystem.WINDOWS
        else {"customize": linux_adaptation(Path("/disk.qcow2"))}
    )
    return content_hash(
        {
            **adapted,
            "guest_os_features": GUEST_OS_FEATURES,
            "archive": pack_command(Path("disk.raw"), Path("disk.tar.gz"), pigz=False),
        }
    )


def gpu_driver_identity(operating_system: OperatingSystem) -> str:
    """The NVIDIA driver a GPU image of ``operating_system`` gets, and how."""
    if operating_system is OperatingSystem.WINDOWS:
        return content_hash({"installer": GRID_SHA256, "script": _WINDOWS_GPU_DRIVER})
    return content_hash(
        {
            "modules": _LINUX_NVIDIA_MODULES,
            "userspace": _LINUX_NVIDIA_USERSPACE,
            "script": _LINUX_GPU_DRIVER,
            "reboot": True,
        }
    )


def _gpu_builder(operating_system: OperatingSystem, gpus: Sequence[GceGpu]) -> str:
    """The driver a GPU image gets and the models it may be installed on."""
    return content_hash(
        {"driver": gpu_driver_identity(operating_system), "gpus": [gpu.model for gpu in gpus]}
    )


def _framework(operating_system: OperatingSystem, user: str) -> str:
    if operating_system is OperatingSystem.WINDOWS:
        return windows_framework_identity(user=user, platform=WINDOWS_PLATFORM)
    return framework_identity(user=user, vm=True)


def _described_key(image: Mapping[str, Any]) -> str | None:
    """The key an Orbit image's description gives."""
    try:
        return str(json.loads(image.get("description") or "")["key"])
    except (ValueError, KeyError, TypeError):
        return None


def build_gpus(resources: Resources, operating_system: OperatingSystem) -> tuple[GceGpu, ...]:
    """The GPU models an image of a Sandbox of ``resources`` may be built on: those GCE
    offers it, in the order it offers them; none for a Sandbox without GPUs. One driver
    serves them all, and the build takes the first one a zone has room for, as the
    Sandbox will: a model out of stock everywhere does not stop the image."""
    if not resources.gpus:
        return ()
    gpus = [machine.gpu for machine in machines_for(resources, operating_system)]
    return tuple(dict.fromkeys(gpu for gpu in gpus if gpu is not None))


def builder_resources(storage_mb: int | None, gpus: Sequence[GceGpu]) -> Resources:
    """A build VM's: QEMU's, sized by the Task's storage, and when ``gpus`` names models, a
    GPU of one of them, as few as any of them comes. The Provider gives the VM the fewest of
    the model it gets (``machines.build_machines``)."""
    if not gpus:
        return Resources(cpus=BUILD_VM_CPUS, memory_mb=BUILD_VM_MEMORY_MB, storage_mb=storage_mb)
    return Resources(
        cpus=BUILD_VM_CPUS,
        memory_mb=BUILD_VM_MEMORY_MB,
        storage_mb=storage_mb,
        gpus=min(gpu.fewest for gpu in gpus),
        gpu_types=tuple(gpu.model for gpu in gpus),
    )


# --- the import --------------------------------------------------------------------------


def linux_adaptation(disk: Path) -> list[str]:
    """The VM builder's ``virt-customize`` arguments that adapt the Linux disk ``disk`` to
    GCE. Each file is written as root, mode 0644."""
    wants = "/etc/systemd/system/multi-user.target.wants"
    return [
        "--format", "qcow2", "--add", str(disk), "--no-logfile", "--no-network",
        "--write", f"/etc/systemd/network/20-wired.network:{_NETWORK}",
        "--mkdir", "/etc/systemd/resolved.conf.d",
        "--write", f"/etc/systemd/resolved.conf.d/orbit-gce.conf:{_RESOLVED}",
        "--write", f"/opt/orbit/gce-display.sh:{_DISPLAY_SCRIPT}",
        "--write", f"{_DISPLAY_UNIT_PATH}:{_DISPLAY_UNIT}",
        "--mkdir", wants,
        "--link", f"{_DISPLAY_UNIT_PATH}:{wants}/orbit-gce-display.service",
    ]  # fmt: skip


async def _adapted(framed: Path, work: Path) -> Path:
    """A qcow2 overlay on the framed Linux disk with GCE's adaptation, in ``work``.

    It names the disk below by a relative path, and the VM builder sees every layer at its
    Host path, where that path resolves (``images.chain_mounts``).
    """
    overlay = work / "adapted.qcow2"
    await _checked(
        "qemu-img", "create", "-q", "-f", "qcow2", "-F", "qcow2",
        "-b", os.path.relpath(framed.resolve(), work.resolve()), str(overlay),
        timeout=60,
    )  # fmt: skip
    code, output, stderr = await run_vm_builder(
        "virt-customize", *linux_adaptation(overlay.resolve()),
        options=(
            "--device=/dev/kvm", "--network=none", *await chain_mounts(overlay, writable=True)
        ),
        timeout=1800,
    )  # fmt: skip
    if code != 0:
        raise ProviderStartError(
            f"could not adapt the Linux disk to GCE: {stderr_tail(stderr or output)}"
        )
    return overlay


def pack_command(raw: Path, archive: Path, *, pigz: bool) -> list[str]:
    """The ``tar`` command that packs ``raw``, which must be named ``disk.raw``, as GCE
    imports a disk: an old GNU tar keeping its holes, gzipped (by pigz on every core where
    the Host has it)."""
    return [
        "tar", "--format=oldgnu", "--sparse",
        f"--use-compress-program={'pigz' if pigz else 'gzip'}",
        "-cf", str(archive), "-C", str(raw.parent), raw.name,
    ]  # fmt: skip


async def _checked(*argv: str, timeout: float = 3600) -> None:
    code, output, stderr = await run(*argv, timeout=timeout)
    if code != 0:
        raise ProviderStartError(
            f"{' '.join(argv[:2])} failed while making a GCE image: {stderr_tail(stderr or output)}"
        )


async def _gcloud(*argv: str, timeout: float = 3600) -> None:
    try:
        code, output, stderr = await run(GCLOUD, *argv, timeout=timeout, env=gcloud_environment())
    except FileNotFoundError:
        raise ConfigError(
            "the gce Provider uploads disks with gcloud, which is not installed"
        ) from None
    if code != 0:
        raise ProviderStartError(
            f"gcloud {' '.join(argv[:2])} failed: {stderr_tail(stderr or output)}"
        )


# --- steps in a build VM -----------------------------------------------------------------


def _powershell(script: str) -> list[str]:
    return [
        "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-Command", script,
    ]  # fmt: skip


async def _install_gga(sandbox: Sandbox) -> None:
    """Install Google's display driver into a Windows build VM."""
    files = await asyncio.to_thread(_gga_files)
    await sandbox.upload_dir(str(files), _GGA_TARGET)
    result = await sandbox.exec(_powershell(_GGA_INSTALL), timeout_sec=600)
    if not result.ok:
        raise ProviderStartError(
            f"could not install GCE's display driver (GGA): {result.stderr or result.stdout}"
        )


def _gga_files() -> Path:
    """GGA's Windows 10 driver files, fetched once and checked against the pinned package."""

    def fill(into: Path) -> None:
        try:
            with urllib.request.urlopen(GGA_URL, timeout=300) as response:
                payload = response.read()
        except OSError as error:
            raise ProviderStartError(f"could not download GCE's display driver: {error}") from error
        if hashlib.sha256(payload).hexdigest() != GGA_SHA256:
            raise ProviderStartError("GCE's display driver does not match its pinned checksum")
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as package:
            for name in _GGA_FILES:
                member = package.extractfile(f"win10.0/{name}")
                if member is None:
                    raise ProviderStartError(f"GCE's display driver package has no {name}")
                (into / name).write_bytes(member.read())

    return cached(cache_root() / "gce-images" / "gga" / GGA_VERSION, fill)


def _gpu_driver(operating_system: OperatingSystem) -> BuildStep:
    """The step that installs NVIDIA's driver in a build VM with a GPU."""
    return (
        _install_windows_gpu_driver
        if operating_system is OperatingSystem.WINDOWS
        else _install_linux_gpu_driver
    )


async def _install_windows_gpu_driver(sandbox: Sandbox) -> None:
    """NVIDIA's GRID driver, downloaded in the VM, checked, and installed without a reboot."""
    result = await sandbox.exec(_powershell(_WINDOWS_GPU_DRIVER), timeout_sec=1800)
    if not result.ok:
        raise ProviderStartError(
            f"could not install NVIDIA's GRID driver: {result.stderr or result.stdout}"
        )


async def _install_linux_gpu_driver(sandbox: GceSandbox) -> None:
    """Ubuntu's NVIDIA modules for the base's kernel and their userspace, then a reboot, as
    nouveau holds the GPU until one."""
    result = await sandbox.exec(["uname", "-r"], timeout_sec=60)
    kernel = result.stdout.strip()
    modules = _LINUX_NVIDIA_MODULES.get(kernel)
    if not result.ok or modules is None:
        raise ProviderCapabilityError(
            f"GCE gives a Linux VM's GPUs NVIDIA's {_LINUX_NVIDIA_VERSION} driver from "
            f"Ubuntu's prebuilt modules, pinned for kernel {', '.join(_LINUX_NVIDIA_MODULES)}; "
            f"this base runs kernel {kernel or result.stderr.strip()!r}"
        )
    result = await sandbox.exec(
        ["sh", "-c", _LINUX_GPU_DRIVER, "sh", kernel, modules, _LINUX_NVIDIA_USERSPACE],
        timeout_sec=1800,
    )
    if not result.ok:
        # dpkg says why on its output, apt only that dpkg failed on its errors.
        said = stderr_tail(f"{result.stdout}\n{result.stderr}", lines=12)
        raise ProviderStartError(f"could not install NVIDIA's driver: {said}")
    await sandbox.reboot()
    result = await sandbox.exec(
        ["nvidia-smi", "--query-gpu=name,driver_version", "--format=csv,noheader"],
        timeout_sec=120,
    )
    versions = [line.rpartition(",")[2].strip() for line in result.stdout.splitlines() if line]
    if not result.ok or not versions or set(versions) != {_LINUX_NVIDIA_VERSION}:
        raise ProviderStartError(
            f"nvidia-smi does not show NVIDIA's {_LINUX_NVIDIA_VERSION} driver after the "
            f"install: {result.stdout or result.stderr}"
        )
