"""Rootless Podman Sandboxes under Orbit's gVisor on this machine, with neither root nor a
Docker daemon: a workstation's, a VM's or a cluster node's, for an ordinary account.

A Sandbox here is what a cluster's node runs for one (``cluster/worker.py``), started by
Orbit's own process rather than by a job's worker: a container under Orbit's runsc on pasta's
network, sealed outside gVisor, with a disk of ptq's for its root and volumes, in a store of
Orbit's own on this machine's disk ([`store`](store.py)). Nothing of Orbit's holds a running
Sandbox, so one kept outlives the process that made it: its handle names its container,
whose record in the store lets another process on the machine drive it again or destroy it.
A snapshot is an image of the store, its volumes layers there, which records keep too.
Where ``shared_fs_dir`` names a directory on a file system other machines share, the images
prepared here and the snapshots a Run may keep are written out there too, as a cluster's
jobs write theirs below its shared directory, and another machine of the same setting loads
one into its own store when it first uses it.

Each Sandbox runs on as many of Orbit's CPUs as it asks for, with its own memory limit
in a scope of the user's systemd manager. The Sentry reads that limit from the scope.

A Sandbox that asks for GPUs leases them as a Docker leaf's does (``docker/gpu_sharing.py``):
whole by default, or shared by ``gpu_memory_mb`` with operator opt-in. Its record holds
the lease, written under the store's lock before it starts, and with it its Sentry's PID, by
which the machine's ``nvidia-smi`` shows what it uses; destroying it ends the lease.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import math
import os
import secrets
import shutil
import socket
import sys
from collections import Counter
from collections.abc import Sequence
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Literal

from orbit.core.capability import Arch, CapabilityProfile, GpuHold, GpuModel
from orbit.core.config import PodmanProviderConfig
from orbit.core.errors import (
    GuestUnreachableError,
    MemoryExhaustedError,
    ProviderCapabilityError,
    ProviderStartError,
    TaskDefinitionError,
)
from orbit.core.sandbox import (
    SANDBOX_PIDS_LIMIT,
    GpuAllocation,
    GpuDevice,
    ImageKind,
    ImageRef,
    PreparedTaskImage,
    Provider,
    ResolvedImage,
    ResourceAllocation,
    RetainedSandbox,
    SandboxCheck,
    SandboxNeeds,
    SandboxRequest,
    SandboxRole,
    SandboxState,
)
from orbit.core.taskspec import ContainerFeature, NetworkMode, OperatingSystem, Resources
from orbit.run import guestd, image_recipes
from orbit.run.framework import container_framework, stage_container_framework
from orbit.run.gpu import check_cuda
from orbit.run.guestd.protocol import RESERVE_MB
from orbit.run.image_recipes import Recipe
from orbit.run.images import acquire_lock
from orbit.run.process import run
from orbit.run.providers import machine_arch, memory, relay, storage
from orbit.run.providers.cluster import images, worker
from orbit.run.providers.cluster.job import exists
from orbit.run.providers.desktop import CONTAINER_VARIABLE, require_resolution
from orbit.run.providers.docker import gpu_sharing, gvisor
from orbit.run.providers.podman.store import (
    CDI_SPEC_DIRS,
    Store,
    cdi_devices,
    check_machine,
    shared_path,
    store,
    store_path,
)
from orbit.run.providers.privileges import set_and_prove_elevation
from orbit.run.providers.tunnel import PROXY_PORT, GatewayTunnel, TunneledSandbox, tunnel_plan
from orbit.run.secrets import stage_build_secrets
from orbit.run.transport import GuestClient, StdioTransport

__all__ = ["PodmanProvider", "PodmanSandbox"]

HANDLE_PREFIX = "podman:"
SNAPSHOT_PREFIX = "podman:snapshot:"
#: Each Sandbox's container, by its id.
NAME_PREFIX = "orbit-"
#: Below the store: a record of each Sandbox and of each snapshot, by id, which another
#: process reattaches, lists and destroys them by; the images prepared there, by key; and
#: where a preparation works.
SANDBOXES, SNAPSHOTS, IMAGES, PREPARING = ("sandboxes", "snapshots", "images", "preparing")
#: The account an image named by its reference alone is prepared for.
USER = "user"
#: How long a Sandbox may take to start, its disk laid and its volumes filled.
START_TIMEOUT_SEC = 900
#: Below the records: the lock every process of the store holds to lease GPUs, from reading
#: what is free until the Sandbox's record holds what it took.
GPU_LOCK = ".gpu.lock"


def _handle(name: str) -> str:
    return HANDLE_PREFIX + name


def _named(handle: str) -> str:
    """The container a Sandbox's handle names."""
    name = handle.removeprefix(HANDLE_PREFIX)
    if handle.startswith(SNAPSHOT_PREFIX) or not handle.startswith(HANDLE_PREFIX):
        raise ProviderCapabilityError(f"{handle!r} is not a Podman sandbox handle")
    if not name.startswith(NAME_PREFIX) or not name.removeprefix(NAME_PREFIX).isalnum():
        raise ProviderCapabilityError(f"{handle!r} names no Sandbox of Orbit's")
    return name


def _snapshot_id(handle: str) -> str:
    identity = handle.removeprefix(SNAPSHOT_PREFIX)
    if not handle.startswith(SNAPSHOT_PREFIX) or not identity.isalnum():
        raise ProviderCapabilityError(f"{handle!r} is not a Podman snapshot handle")
    return identity


def _read(path: Path) -> dict[str, object] | None:
    try:
        return dict(json.loads(path.read_text()))
    except (OSError, ValueError, TypeError):
        return None


def _write(path: Path, value: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f".{path.name}.{os.getpid()}")
    partial.write_text(json.dumps(value))
    partial.replace(path)


def _enclosing() -> Path | None:
    """The memory boundary a new user scope must stay inside, if any."""
    try:
        path = worker.own_cgroup()
    except (OSError, StopIteration):
        return None
    for parent in (path, *path.parents):
        try:
            limit = (parent / "memory.max").read_text().strip()
        except OSError:
            continue
        if limit != "max":
            return parent
    return None


def _machine_memory_mb() -> int:
    """The enclosing cgroup's limit, else the machine's."""
    limit = _enclosing()
    if limit is not None:
        return int((limit / "memory.max").read_text()) >> 20
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemTotal:"):
            return int(line.split()[1]) >> 10
    raise ProviderStartError("/proc/meminfo names no MemTotal")


class _Session(StdioTransport):
    """A guest session, which explains its loss by the Sentry's OOM kills."""

    def __init__(self, argv: list[str], watcher: memory.GuestEvents | None) -> None:
        super().__init__(argv)
        self.watcher = watcher

    async def explain(self, error: GuestUnreachableError) -> GuestUnreachableError:
        if self.watcher is not None:
            await self.watcher.settled(2)
            if counted := self.watcher.oom_killed():
                return MemoryExhaustedError(f"{counted} ({error})")
        return error


class _Exec:
    """A command channel into a container, as Podman runs one: what carries the Gateway
    tunnel."""

    def __init__(self, store: Store, name: str, runtime_flags: Sequence[str]) -> None:
        self._command = store.command(*runtime_flags, "exec", "-i", "--user", "0", name)

    async def argv(self, remote_command: str) -> list[str]:
        return [*self._command, "sh", "-c", remote_command]


class PodmanSandbox(TunneledSandbox):
    """A container of this machine's store; its record there names what it is."""

    def __init__(
        self,
        provider: PodmanProvider,
        record: dict[str, object],
        client: GuestClient,
        file_client: GuestClient,
        connections: AsyncExitStack,
        *,
        request: SandboxRequest,
        resolved_image: ResolvedImage,
        allocation: ResourceAllocation,
        home: str,
        gateway: str | None,
        sealed: bool,
    ) -> None:
        super().__init__(
            sandbox_id=str(record["id"]),
            request=request,
            resolved_image=resolved_image,
            allocation=allocation,
            agent_user=request.user,
            agent_home=home,
        )
        self.provider = provider
        self.record = record
        self.name = str(record["name"])
        self._client, self._file_client = client, file_client
        self.connections = connections
        self._local_gateway = gateway
        self._relay: str | None = None
        self._sealed = sealed
        self.volumes = tuple(str(path) for path in record.get("volumes") or ())  # type: ignore[attr-defined]

    @property
    def handle(self) -> str:
        return _handle(self.name)

    async def _network(self, mode: str) -> None:
        await self.provider.store.worker("network", self.name, mode)

    async def open_egress(self) -> None:
        if self._sealed:
            await relay.stop(self._client, self.request)
            await self._network("open")
            self._relay = None
            self._sealed = False

    async def close_egress(self) -> None:
        if self.request.network.mode is NetworkMode.OPEN:
            return
        if not self._sealed:
            await self._network("block")
        self._sealed = True
        await self._start_relay()

    async def _start_relay(self) -> None:
        self._relay = await relay.start(
            self._client,
            self.request,
            self.allocation,
            proxy=f"http://127.0.0.1:{PROXY_PORT}",
            host="127.0.0.1",
        )

    async def retain(
        self, *, roles: tuple[Literal["solver", "verifier"], ...], reason: str
    ) -> RetainedSandbox:
        """Leave the container running for another process to drive by its handle; this
        process's sessions end, the egress relay in it stays. Its record keeps the episode
        that made it, as a Docker container's labels do."""
        await self.connections.aclose()
        self.record["retained"] = True
        self.record.setdefault("roles", list(roles))
        self.record.setdefault("reason", reason)
        self.provider.keep_record(self.record)
        return RetainedSandbox(
            provider=self.provider.name,
            handle=self.handle,
            episode_id=self.request.episode_id,
            roles=roles,
            reason=reason,
            cleanup_command=f"orbit sandbox destroy {self.handle}",
        )

    async def snapshot(
        self, *, roles: tuple[Literal["solver", "verifier"], ...], reason: str
    ) -> RetainedSandbox:
        """Save the Sandbox as a cluster's node saves one (``worker.save``): its processes
        end as a machine's do, gVisor writes out what it wrote over its image, which becomes
        an image of the store, and each volume's upper layer a layer there. It stops; its
        record and its disk stay until it is destroyed."""
        # What it holds over the Task's image: what its disk shows used since it was ready,
        # once Orbit's reserve, which no layer keeps, is gone, over what it booted from.
        await self._client.release_reserve()
        laid, carried = int(self.record["laid"]), int(self.record["carried"])  # type: ignore[call-overload]
        written = carried + max(0, await storage.settled(self._client) - laid)
        await relay.stop(self._client, self.request)
        self._relay = None
        await self.connections.aclose()
        store = self.provider.store
        saved = json.loads(
            await store.worker(
                "save",
                json.dumps(
                    dict(
                        runsc=self.record["runsc"],
                        name=self.name,
                        environment=self.record["environment"],
                        image=self.record["image"],
                        tag=f"{worker.SNAPSHOT_REPOSITORY}:{self.sandbox_id}",
                        max_layers=worker.MAX_LAYERS,
                        python=guestd.PYTHON["linux"],
                        end_processes=gvisor.END_PROCESSES,
                        runtime_flags=self.record["runtime_flags"],
                        disk=self.sandbox_id,
                        mounts=self.record["mounts"],
                    )
                ),
                timeout=gvisor.EXPORT_SEC,
            )
        )
        # Stopped, it holds its GPUs no more.
        for key in ("gpus", "gpu_memory_mb"):
            self.record.pop(key, None)
        self.provider.keep_record(self.record)
        handle = SNAPSHOT_PREFIX + self.sandbox_id
        record: dict[str, object] = dict(
            image="sha256:" + str(saved["image"]),
            volumes=saved["volumes"],
            written=written,
            prepared_identity=self.request.prepared_image.prepared_identity,
            episode=self.request.episode_id,
            roles=list(roles),
            reason=reason,
        )
        _write(store.path / SNAPSHOTS / f"{self.sandbox_id}.json", record)
        # One a Run may keep, not one a validation round boots from, which goes with it.
        if self.request.retention != "destroy" and not self.request.planned_saves:
            await self.provider.write_out(self.sandbox_id, record)
        return RetainedSandbox(
            provider=self.provider.name,
            handle=handle,
            episode_id=self.request.episode_id,
            roles=roles,
            reason=reason,
            cleanup_command=f"orbit sandbox destroy {handle}",
        )

    async def destroy(self) -> None:
        if self.state is SandboxState.DESTROYED:
            return
        self.state = SandboxState.DESTROYED
        try:
            await self.connections.aclose()
        finally:
            await self.provider.remove(self.record)


class PodmanProvider(Provider):
    """Rootless Podman under Orbit's gVisor on this machine."""

    name = "podman"
    supports_asset_mounts = True

    def __init__(self, config: PodmanProviderConfig = PodmanProviderConfig()) -> None:
        self.config = config
        self._store: Store | None = None
        self._runtime: Path | None = None
        self._ready = asyncio.Lock()
        self._gpu_models: tuple[GpuModel, ...] | None = None
        self._gpus_checked = False

    @property
    def id(self) -> str:
        return "podman:gvisor"

    @property
    def architecture(self) -> Arch:
        """This machine's, which its Sandboxes run natively."""
        return machine_arch()

    @property
    def store(self) -> Store:
        if self._store is None:
            self._store = store(self.config, self.architecture)
        return self._store

    async def profiles(self) -> tuple[CapabilityProfile, ...]:
        if sys.platform != "linux":
            return ()  # :meth:`unserved` says why
        models = await self._models()
        return tuple(
            CapabilityProfile(
                provider=self.id,
                kind=ImageKind.CONTAINER,
                os=OperatingSystem.LINUX,
                arch=self.architecture,
                gui=True,
                network_modes=frozenset(NetworkMode),
                snapshot=True,
                max_cpus=len(os.sched_getaffinity(0)),
                max_memory_mb=_machine_memory_mb(),
                gpus=bool(models),
                gpu_models=models,
                gpu_hold=GpuHold.LIMIT if models and self.config.share_gpus else GpuHold.WHOLE,
                container_features=features,
                volumes=True,
            )
            for features in gvisor.podman_features(deviceless=self.config.deviceless)
        )

    async def unserved(
        self, needs: SandboxNeeds, *, user: str, role: SandboxRole
    ) -> tuple[str, ...]:
        if sys.platform != "linux":
            # Refused here, before selection, so that a Run passes the Sandbox on, as on a Mac
            # to Orchard, rather than reaching a preflight that checks Linux programs.
            return ("runs only on Linux",)
        return await super().unserved(needs, user=user, role=role)

    async def _host_gpus(self, *, healthy_only: bool = False) -> dict[int, GpuDevice]:
        return await gpu_sharing.host_gpus(healthy_only=healthy_only)

    async def _models(self) -> tuple[GpuModel, ...]:
        """The models of the machine's GPUs it may lease, read once: a machine's GPUs are a
        fact of it, which a Run selects by; none where nvidia-smi finds none. Whether it can
        attach them is its preflight's to say (:meth:`_attachable`), once its runsc is there
        to ask."""
        if self._gpu_models is None:
            try:
                devices = await self._host_gpus()
            except ProviderCapabilityError:
                devices = {}
            self._gpu_models = gpu_sharing.models(
                devices,
                self.config.gpus,
                self.config.gpu_memory_margin_mb if self.config.share_gpus else 0,
            )
        return self._gpu_models

    async def preflight(self, needs: Sequence[SandboxNeeds] = ()) -> SandboxCheck | None:
        """The store and its runsc made ready, and, where a Sandbox of ``needs`` asks for
        GPUs, the machine checked able to attach them."""
        runtime = await self._prepared()
        if any(need.resources.gpus for need in needs):
            await self._attachable(runtime)
        return None

    async def _attachable(self, runtime: Path) -> None:
        """Refuse, saying what to change, GPUs it cannot attach: Podman attaches each by its
        CDI device, which a spec must name by its UUID, and Orbit's runsc's nvproxy must
        support their driver. Checked once."""
        if self._gpus_checked:
            return
        devices = await self._host_gpus()
        leasable = [
            device
            for index, device in sorted(devices.items())
            if not self.config.gpus or index in self.config.gpus
        ]
        named = await asyncio.to_thread(cdi_devices)
        if unnamed := [
            device.id for device in leasable if f"nvidia.com/gpu={device.id}" not in named
        ]:
            raise ProviderCapabilityError(
                f"{self.id} attaches a GPU as Podman's CDI device nvidia.com/gpu=<its UUID>, "
                f"and no CDI spec in {' or '.join(CDI_SPEC_DIRS)} names {', '.join(unnamed)}: "
                "an administrator generates one with the NVIDIA Container Toolkit (`sudo "
                "nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml`)"
            )
        code, listed, stderr = await run(str(runtime / "runsc"), *gvisor.DRIVERS, timeout=30)
        if code:
            raise ProviderStartError(
                f"runsc could not list the NVIDIA drivers it supports: {stderr.strip()}"
            )
        drivers = {device.driver_version for device in leasable}
        if unsupported := sorted(drivers - set(listed.split())):
            raise ProviderCapabilityError(
                f"{self.id} attaches no GPU here: Orbit's runsc does not support NVIDIA driver "
                f"{', '.join(unsupported)}, as `runsc {' '.join(gvisor.DRIVERS)}` shows; GPU "
                "Tasks need a driver it lists, or another Provider"
            )
        self._gpus_checked = True

    async def _configured(self) -> Store:
        """The store, its program found or fetched, its configuration written and its user
        namespace held."""
        found = await asyncio.to_thread(lambda: self.store)
        await asyncio.to_thread(found.configure)
        await found.hold()
        return found

    async def _prepared(self) -> Path:
        """The store, on a machine checked once, and Orbit's runsc in it."""
        async with self._ready:
            if self._runtime is None:
                await asyncio.to_thread(
                    check_machine, store_path(self.config), deviceless=self.config.deviceless
                )
                found = await self._configured()
                await found.check_scope(_enclosing())
                mapped = await found.run("unshare", "cat", "/proc/self/uid_map")
                if len(mapped.splitlines()) < 2:
                    raise ProviderCapabilityError(
                        "rootless Podman maps only the account itself, not its subordinate "
                        f"IDs: {mapped}"
                    )
                if not self.config.deviceless:
                    info = json.loads(await found.run("info", "--format", "json"))
                    if not ((info.get("host") or {}).get("pasta") or {}).get("executable"):
                        raise ProviderCapabilityError(
                            f"podman:gvisor needs pasta, and {found.program} finds none. "
                            "Install the passt package (`sudo apt-get install passt` on Debian "
                            "and Ubuntu) or set [sandbox.podman].podman to a Podman that has it"
                        )
                self._runtime = await found.runtime()
            return self._runtime

    async def prepare_image(self, image: ImageRef | PreparedTaskImage) -> PreparedTaskImage:
        """An image prepared in the store: one a Task names is pulled and framed there from
        its recipe (:meth:`prepare_recipe`)."""
        if isinstance(image, ImageRef):
            if image.kind is not ImageKind.CONTAINER:
                raise ProviderCapabilityError(f"{self.id} requires a Linux container image")
            pinned = await image_recipes.pin(image.reference)
            prepared, _ = await self.prepare_recipe(
                Recipe(
                    key=image_recipes.key(
                        "external-ref",
                        reference=pinned,
                        context=None,
                        user=USER,
                        keep_alive=False,
                        multinode=False,
                        arch=self.architecture,
                    ),
                    source="external-ref",
                    reference=pinned,
                    user=USER,
                )
            )
            return prepared
        self._recorded(image)
        return image

    def _recorded(self, image: PreparedTaskImage, user: str | None = None) -> dict[str, object]:
        key = image.input_identity.removeprefix("sha256:")
        record = _read(store_path(self.config) / IMAGES / f"{key}.json")
        if record is None or record.get("image") != image.prepared_identity:
            raise ProviderCapabilityError(
                f"the Podman store holds no image {image.prepared_identity} prepared for it"
            )
        if user is not None and record.get("user") != user:
            raise ProviderCapabilityError(
                f"{image.prepared_identity} was prepared for the account {record.get('user')!r}, "
                f"not {user!r}"
            )
        return record

    async def prepare_recipe(self, recipe: Recipe) -> tuple[PreparedTaskImage, bool]:
        """The image ``recipe`` describes, prepared once per key in the store, as a cluster's
        preparation job prepares it (``worker.framed``), and whether an earlier preparation
        had prepared it."""
        await self._prepared()
        key = recipe.key.removeprefix("sha256:")
        root = self.store.path / IMAGES
        root.mkdir(parents=True, exist_ok=True)
        with (root / f"{key}.lock").open("a") as lock:
            await acquire_lock(lock)
            prepared = _read(root / f"{key}.json")
            reused = prepared is not None and await self._holds(str(prepared["image"]))
            shared = shared_path(self.config)
            if shared is not None:
                prepared, reused = await self._shared_image(
                    recipe, shared / IMAGES, prepared if reused else None
                )
                _write(root / f"{key}.json", prepared)
            elif not reused:
                prepared = await self._frame(recipe) | {"user": recipe.user}
                _write(root / f"{key}.json", prepared)
        assert prepared is not None
        image = str(prepared["image"])
        return (
            PreparedTaskImage(
                kind=ImageKind.CONTAINER,
                source=recipe.source,
                arch=self.architecture,
                input_identity=recipe.key,
                image_source_identity=recipe.source_identity,
                runtime_ref=f"{worker.LOADED_REPOSITORY}:{image.removeprefix('sha256:')[:12]}",
                prepared_identity=image,
                resolved_reference=recipe.reference,
            ),
            reused,
        )

    async def _shared_image(
        self, recipe: Recipe, folder: Path, held: dict[str, object] | None
    ) -> tuple[dict[str, object], bool]:
        """The image ``recipe`` describes as the shared ``folder`` records it, which every
        machine of the setting then uses: loaded from there unless the store holds it, else
        the one the store ``held``, or one prepared here, written out there; what was
        prepared, and whether an earlier preparation had prepared it."""
        key = recipe.key.removeprefix("sha256:")
        archive = folder / f"{key}.tar"
        await asyncio.to_thread(folder.mkdir, mode=0o700, parents=True, exist_ok=True)
        with (folder / f"{key}.lock").open("a") as lock:
            await acquire_lock(lock)
            found = folder / f"{key}.json"
            if (recorded := _read(found) if exists(found) else None) is not None:
                image = str(recorded["image"])
                if not await self._holds(image):
                    image = image.removeprefix("sha256:")
                    tag = f"{worker.LOADED_REPOSITORY}:{image[:12]}"
                    await self.store.worker("import", str(archive), image, tag, timeout=3600)
                return recorded, True
            prepared = held or await self._frame(recipe) | {"user": recipe.user}
            try:
                await self.store.worker(
                    "write-out",
                    str(prepared["image"]).removeprefix("sha256:"),
                    str(archive),
                    timeout=3600,
                )
            except BaseException:
                archive.unlink(missing_ok=True)
                raise
            _write(found, prepared)
            return prepared, held is not None

    async def _holds(self, image: str) -> bool:
        try:
            await self.store.run("image", "exists", image, timeout=60)
        except ProviderStartError:
            return False
        return True

    async def _frame(self, recipe: Recipe) -> dict[str, object]:
        """Pull or build ``recipe``'s image and frame it, in a directory of its own below the
        store; what was prepared."""
        body, tail = container_framework(
            user=recipe.user,
            keep_alive=recipe.keep_alive,
            multinode=recipe.multinode,
            arch=self.architecture,
        )
        work = self.store.path / PREPARING / secrets.token_hex(6)
        work.mkdir(parents=True)
        try:
            context = work / "framework"
            python = await asyncio.to_thread(stage_container_framework, context, self.architecture)
            _write(
                work / "recipe.json",
                dict(
                    key=recipe.key.removeprefix("sha256:"),
                    reference=recipe.reference,
                    **({"build_secrets": recipe.build_secrets} if recipe.build_secrets else {}),
                    architecture=self.architecture.value,
                    framework=dict(context=str(context), python=str(python), body=body, tail=tail),
                ),
            )
            if recipe.context is not None:
                await asyncio.to_thread(
                    shutil.copytree,
                    recipe.context,
                    work / "context",
                    symlinks=True,
                    ignore=recipe.ignore,
                )
            try:
                # Its build's own limit, and time for its base's pull and the framework.
                margin = images.BUILD_MARGIN_MINUTES * 60
                with stage_build_secrets(work, recipe.build_secrets):
                    await self.store.worker("frame", cwd=work, timeout=recipe.timeout_sec + margin)
            except ProviderStartError as error:
                # The Task's own build failing is the Task's; any other step's, the machine's.
                failed = work / "failed"
                build = failed.is_file() and json.loads(failed.read_text()) == "build"
                what = recipe.reference or "the Task's image"
                failure = TaskDefinitionError if build else ProviderStartError
                raise failure(f"podman could not prepare {what}: {error}") from None
            return dict(json.loads((work / "prepared").read_text()))
        finally:
            await asyncio.to_thread(shutil.rmtree, work, True)

    async def create(self, request: SandboxRequest) -> PodmanSandbox:
        await self.accepts(request)
        runtime = await self._prepared()
        store = self.store
        resources = request.resources
        #: What it reserves on each GPU, which it shares; None when it takes them whole.
        shared = resources.gpu_memory_mb if resources.gpus and self.config.share_gpus else None
        candidates: tuple[str, ...] = ()
        if resources.gpus:
            await self._attachable(runtime)
            candidates = gpu_sharing.eligible(
                await self._host_gpus(),
                self.config.gpus,
                resources,
                leaf="Podman",
                margin_mb=self.config.gpu_memory_margin_mb if self.config.share_gpus else 0,
            )
        written = 0
        stacks: dict[str, object] | None = None
        fill: str | None = None
        reads: set[str] = set()
        if request.snapshot is not None:
            snapshot = await self._saved(request.snapshot)
            if snapshot["prepared_identity"] != request.prepared_image.prepared_identity:
                raise ProviderCapabilityError(
                    f"{request.snapshot!r} was not taken from the Task's prepared solver image"
                )
            image = str(snapshot["image"])
            resolved = ResolvedImage(
                kind=ImageKind.CONTAINER,
                prepared_identity=request.prepared_image.prepared_identity,
                observed_identity=image,
                observed_ref=f"{worker.SNAPSHOT_REPOSITORY}:{_snapshot_id(request.snapshot)}",
            )
            stacks = dict(snapshot["volumes"])  # type: ignore[call-overload]
            written = int(snapshot["written"])  # type: ignore[call-overload]
        else:
            self._recorded(request.prepared_image, request.user)
            image = request.prepared_image.prepared_identity
            resolved = ResolvedImage(
                kind=ImageKind.CONTAINER,
                prepared_identity=image,
                observed_identity=image,
                observed_ref=request.prepared_image.runtime_ref,
            )
            if request.volumes_from is not None:
                # A view of a snapshot's volume candidates, over what its image holds there.
                viewed = await self._saved(request.volumes_from)
                stacks = {
                    path: stack
                    for path, stack in dict(viewed["volumes"]).items()  # type: ignore[call-overload]
                    if stack["kind"] == "candidate"
                }
                fill = str(viewed["image"])
        for stack in (stacks or {}).values():
            reads.update(str(layer) for layer in stack["layers"])  # type: ignore[index]
        room = max(0, resources.storage_mb - math.ceil(written / (1 << 20)))
        deviceless = self.config.deviceless
        gateway, listeners, targets = tunnel_plan(request)
        env = dict(request.env)
        env[CONTAINER_VARIABLE] = str(request.desktop_resolution)
        if gateway:
            env["ORBIT_GATEWAY_URL"] = gateway
        runtime_name, runtime_args = gvisor.podman_runtime(resources.container_features)
        if shared is not None:
            # An allocation past it fails as CUDA out of memory; the Sandbox goes on.
            runtime_args.append(f"--runtime-flag={gvisor.GPU_MEMORY_FLAG}={shared << 20}")
        engines = (
            gvisor.ENGINE_STORAGE
            if ContainerFeature.NESTED_CONTAINERS in resources.container_features
            else ()
        )
        # What its commands get, which its snapshot keeps: no proxy of the machine's.
        environment = [
            "--http-proxy=false",
            *(f"--env={name}={value}" for name, value in env.items()),
        ]
        identity = secrets.token_hex(6)
        name = NAME_PREFIX + identity
        record: dict[str, object] = dict(
            id=identity,
            name=name,
            image=image,
            runsc=str(runtime / "runsc"),
            role=request.role.value,
            network=request.network.mode.value,
            episode=request.episode_id,
            environment=environment,
            reads=sorted(reads),
            carried=written,
            runtime=runtime_name,
        )
        record["cpus"] = self._place(record, resources.cpus)
        memory_mb = resources.memory_mb
        spec = dict(
            name=name,
            disk_id=identity,
            image=image.removeprefix("sha256:"),
            runsc=str(runtime / "runsc"),
            ptq=str(runtime / "ptq"),
            environment=environment,
            shm_mb=memory.shm_mb(resources.memory_mb),
            runtime_args=runtime_args,
            memory_mb=memory_mb,
            cpus=record["cpus"],
            asset_mounts=[asset.model_dump() for asset in request.asset_mounts],
            sealed=request.network.mode is not NetworkMode.OPEN,
            deviceless=deviceless,
            disk=dict(
                share=storage.METADATA_SHARE,
                reserve_mb=storage.HOST_RESERVE_MB,
                full=str(storage.host_full("{path}", "{free_mb}")),
                volumes=list(request.volumes),
                engines=list(engines),
                disk_mb=storage.disk_mb(0, room),
                stacks=stacks,
                fill=fill.removeprefix("sha256:") if fill else None,
                deviceless=deviceless,
            ),
        )
        connections = AsyncExitStack()
        try:
            admitted = await self._lease(record, resources, candidates) if resources.gpus else ()
            spec["gpus"] = [device.id for device in admitted]
            ready = json.loads(
                await store.worker(
                    "boot", json.dumps(spec), timeout=START_TIMEOUT_SEC, memory_mb=memory_mb
                )
            )
            record.update(
                mounts=ready["mounts"],
                runtime_flags=ready["runtime_flags"],
                volumes=[each["path"] for each in ready["mounts"] if each["kind"] == "candidate"],
                pid=ready["pid"],
            )
            self.keep_record(record)
            client, file_client, home = await self._connect(record, request.user, connections)
            await gvisor.hold_tasks(client, SANDBOX_PIDS_LIMIT)
            await set_and_prove_elevation(client, request, request.user)
            health = await client.health(timeout_sec=90)
            gpu = (
                await _gpu_allocation(client, admitted, shared, request.user) if admitted else None
            )
            desktop = None
            if health.get("gui") and request.role is not SandboxRole.VERIFIER:
                async with asyncio.timeout(120):
                    while True:
                        try:
                            await client.screenshot()
                            break
                        except MemoryExhaustedError:
                            raise
                        except (GuestUnreachableError, TimeoutError):
                            await asyncio.sleep(1)
                desktop = await require_resolution(
                    client, request.desktop_resolution, container=True
                )
            # Ready, its disk has at least what it may write free, beside what it laid there,
            # which its snapshot does not count as written; Orbit's reserve holds the rest.
            _, used, available = await client.disk_usage("/")
            if available >> 20 < room + RESERVE_MB:
                raise ProviderStartError(
                    f"the Sandbox's disk has {available >> 20} MiB free, short of "
                    f"{room + RESERVE_MB} MiB"
                )
            record["laid"] = used
            free = await client.reserve(room)
            if listeners:
                tunnel = GatewayTunnel(
                    _Exec(store, name, ready["runtime_flags"]),
                    listeners=listeners,
                    targets=targets,
                )
                connections.push_async_callback(tunnel.close)
                await tunnel.start()
            self.keep_record(record)
            sandbox = PodmanSandbox(
                self,
                record,
                client,
                file_client,
                connections,
                request=request,
                resolved_image=resolved,
                allocation=ResourceAllocation(
                    cpus=resources.cpus,
                    memory_mb=resources.memory_mb,
                    storage_mb=free,
                    gpu=gpu,
                    sudo=request.sudo,
                    network_mode=request.network.mode,
                    provider=self.id,
                    leaf=self.id,
                    runtime=runtime_name,
                    node=socket.gethostname(),
                    desktop_resolution=desktop,
                ),
                home=home,
                gateway=gateway,
                sealed=request.network.mode is not NetworkMode.OPEN,
            )
            sandbox.state = SandboxState.READY
            if sandbox._sealed:
                # Sealed as it started: its relay starts now, as a seal's does.
                await sandbox._start_relay()
            return sandbox
        except BaseException:
            await asyncio.shield(connections.aclose())
            # A removal that fails keeps the record, by which it is destroyed later; the
            # failure to start is what this reports.
            with contextlib.suppress(ProviderStartError):
                await asyncio.shield(self.remove(record))
            raise

    def _place(self, record: dict[str, object], cpus: int) -> list[int]:
        """The CPUs a new Sandbox runs on, of Orbit's own: those the fewest Sandboxes of the
        store run on. Its record keeps them, written as they are chosen."""
        own = sorted(os.sched_getaffinity(0))
        if cpus > len(own):
            raise ProviderCapabilityError(f"{self.id} runs on {len(own)} CPUs, fewer than {cpus}")
        folder = self.store.path / SANDBOXES
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / ".place.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            load = dict.fromkeys(own, 0)
            for each in folder.glob("*.json"):
                for cpu in (_read(each) or {}).get("cpus") or ():  # type: ignore[attr-defined]
                    if cpu in load:
                        load[cpu] += 1
            chosen = sorted(sorted(own, key=lambda cpu: load[cpu])[:cpus])
            record["cpus"] = chosen
            self.keep_record(record)
        return chosen

    async def _lease(
        self, record: dict[str, object], resources: Resources, candidates: tuple[str, ...]
    ) -> tuple[GpuDevice, ...]:
        """The GPUs among ``candidates`` a new Sandbox of ``resources`` takes, as nvidia-smi
        reports them now, which its record keeps, written under the store's GPU lock: what
        each Sandbox of the store holds is in its record, and what one that shares its GPUs
        uses there is its Sentry's row in nvidia-smi."""
        folder = self.store.path / SANDBOXES
        folder.mkdir(parents=True, exist_ok=True)
        async with gpu_sharing.locked(folder / GPU_LOCK):
            shared = resources.gpu_memory_mb if self.config.share_gpus else None
            admitted = await gpu_sharing.reserve(
                lambda: self._admit(resources, candidates),
                whole=shared is None,
                candidates=candidates,
            )
            record["gpus"] = [device.id for device in admitted]
            record["gpu_memory_mb"] = shared
            self.keep_record(record)
        return admitted

    async def _admit(
        self, resources: Resources, candidates: tuple[str, ...]
    ) -> tuple[GpuDevice, ...]:
        folder = self.store.path / SANDBOXES
        host = await self._host_gpus(healthy_only=True)
        holders: list[gpu_sharing.Holder] = []
        sentries: dict[int, str] = {}
        for each in folder.glob("*.json"):
            held = _read(each) or {}
            if gpus := held.get("gpus"):
                memory_mb = held.get("gpu_memory_mb")
                holders.append(
                    gpu_sharing.Holder(
                        str(held["id"]),
                        str(held["name"]),
                        tuple(gpus),  # type: ignore[arg-type]
                        int(memory_mb) if memory_mb else None,  # type: ignore[call-overload]
                    )
                )
                if memory_mb and held.get("pid"):
                    sentries[int(held["pid"])] = str(held["id"])  # type: ignore[call-overload]
        shared = resources.gpu_memory_mb if self.config.share_gpus else None
        in_use: Counter[tuple[str, str]] = Counter()
        for pid, used, gpu in await gpu_sharing.compute_apps() if shared and sentries else ():
            if pid in sentries:
                in_use[sentries[pid], gpu] += used
        return gpu_sharing.admit(
            [(index, device) for index, device in sorted(host.items()) if device.id in candidates],
            holders,
            in_use,
            count=resources.gpus,
            memory_mb=shared,
            busy=await gpu_sharing.busy_gpus() if shared is None else frozenset(),
            margin_mb=self.config.gpu_memory_margin_mb,
        )

    def keep_record(self, record: dict[str, object]) -> None:
        _write(self.store.path / SANDBOXES / f"{record['id']}.json", record)

    async def _saved(self, handle: str) -> dict[str, object]:
        """The record of the snapshot ``handle`` names, which the store holds or loads from
        the shared file system."""
        identity = _snapshot_id(handle)
        record = _read(self.store.path / SNAPSHOTS / f"{identity}.json")
        if record is not None and record.get("written_out") and self._destroyed(identity):
            record = None  # destroyed from another machine: its copy here goes when collected
        elif record is None and self._shared_snapshots() is not None:
            record = await self._import(identity)
        if record is None:
            raise ProviderCapabilityError(f"{self.id} holds no snapshot {handle}")
        return record

    def _shared_snapshots(self) -> Path | None:
        shared = shared_path(self.config)
        return None if shared is None else shared / SNAPSHOTS

    def _written_out(self) -> dict[str, dict[str, object]]:
        """The records of the snapshots written out to the shared file system, by id."""
        folder = self._shared_snapshots()
        if folder is None:
            return {}
        try:
            names = sorted(os.listdir(folder))
        except FileNotFoundError:
            return {}
        records: dict[str, dict[str, object]] = {}
        # A record being written has a dot first.
        for name in (name for name in names if name.endswith(".json") and name[0] != "."):
            if (record := _read(folder / name)) is not None:
                records[name.removesuffix(".json")] = record
        return records

    def _destroyed(self, identity: str) -> bool:
        """Whether a snapshot this store wrote out or loaded is gone from the shared file
        system; not known where that is not there, as when it is not mounted."""
        folder = self._shared_snapshots()
        return folder is not None and folder.is_dir() and not exists(folder / f"{identity}.json")

    async def write_out(self, identity: str, record: dict[str, object]) -> None:
        """Write a snapshot of the store to the shared file system, if one is configured: its
        image and its volume layers, each ``<id>.<layer>.tar`` beside it, then its record. The
        store's record of it then says it was written out, which another machine may destroy."""
        folder = self._shared_snapshots()
        if folder is None:
            return
        await asyncio.to_thread(folder.mkdir, mode=0o700, parents=True, exist_ok=True)
        try:
            await self.store.worker(
                "write-out",
                str(record["image"]).removeprefix("sha256:"),
                str(folder / f"{identity}.tar"),
                *sorted(_layers(record)),
                timeout=3600,
            )
            _write(folder / f"{identity}.json", record)
        except BaseException as error:
            for path in folder.glob(f"{identity}.*"):
                path.unlink(missing_ok=True)
            if not isinstance(error, (ProviderStartError, OSError)):
                raise
            raise ProviderStartError(
                f"saved {SNAPSHOT_PREFIX + identity} on this machine, but could not write it "
                f"out to {folder}: {error}"
            ) from None
        _write(self.store.path / SNAPSHOTS / f"{identity}.json", record | {"written_out": True})

    async def _import(self, identity: str) -> dict[str, object] | None:
        """Load a snapshot another machine wrote out into the store: its image, tagged as a
        snapshot saved here is, and the volume layers it does not hold; its record, or
        nothing where the shared file system holds no such snapshot."""
        folder = self._shared_snapshots()
        assert folder is not None
        local = self.store.path / SNAPSHOTS
        local.mkdir(parents=True, exist_ok=True)
        with (local / f".{identity}.lock").open("a") as lock:
            await acquire_lock(lock)
            if (record := _read(local / f"{identity}.json")) is not None:
                return record  # loaded by another process meanwhile
            found = folder / f"{identity}.json"
            if (record := _read(found) if exists(found) else None) is None:
                return None
            record["written_out"] = True
            # Recorded first, so that no collection drops the layers it unpacks.
            _write(local / f"{identity}.json", record)
            archive = folder / f"{identity}.tar"
            try:
                await self.store.worker(
                    "import",
                    str(archive),
                    str(record["image"]).removeprefix("sha256:"),
                    f"{worker.SNAPSHOT_REPOSITORY}:{identity}",
                    *(
                        part
                        for layer in sorted(_layers(record))
                        for part in (layer, str(folder / worker.layer_archive(archive.name, layer)))
                    ),
                    timeout=3600,
                )
            except BaseException:
                (local / f"{identity}.json").unlink(missing_ok=True)
                with contextlib.suppress(ProviderStartError):
                    await asyncio.shield(
                        self.store.run("rmi", f"{worker.SNAPSHOT_REPOSITORY}:{identity}")
                    )
                raise
            return record

    async def _connect(
        self, record: dict[str, object], user: str, connections: AsyncExitStack
    ) -> tuple[GuestClient, GuestClient, str]:
        """This process's sessions with the Sandbox: the Sentry's memory watcher, guestd's
        command and file sessions; and the agent's home, as guestd reports it."""
        store, name = self.store, str(record["name"])
        flags = [str(flag) for flag in record["runtime_flags"]]  # type: ignore[attr-defined]
        execute = store.command(*flags, "exec", "-i", "--user", "0", "--workdir", "/", name)
        watcher = await memory.GuestEvents.start(
            [*execute, guestd.PYTHON["linux"], "-I", "-c", memory.WATCHER, gvisor.OOM_KILLS],
            counter="the Sentry",
        )
        connections.push_async_callback(watcher.close)
        clients = []
        for _ in range(2):
            transport = _Session(
                [
                    *execute,
                    "env",
                    f"ORBIT_AGENT_USER={user}",
                    guestd.PYTHON["linux"],
                    "-I",
                    "/opt/orbit/guestd/main.py",
                    "--stdio",
                ],
                watcher,
            )
            client = GuestClient(transport)
            connections.push_async_callback(client.close)
            await transport.start()
            clients.append(client)
        health = await clients[0].health(timeout_sec=90)
        home = str(health.get("agent_home") or "")
        if not home:
            raise ProviderStartError("podman's guestd did not report an agent home")
        return clients[0], clients[1], home

    async def remove(self, record: dict[str, object]) -> None:
        """Remove a Sandbox's container and its disk, but what a snapshot of it took, then its
        record, and the volume layers nothing keeps any more. A removal that fails keeps the
        record, by which ``orbit sandbox destroy`` tries again."""
        await self.store.worker("remove", str(record["name"]), str(record["id"]))
        (self.store.path / SANDBOXES / f"{record['id']}.json").unlink(missing_ok=True)
        await self._collect()

    async def _collect(self) -> None:
        """Drop the copies of snapshots destroyed from another machine, and the volume layers
        no snapshot keeps and no Sandbox reads or is saving."""
        await self._forget_destroyed()
        layers = self.store.path / worker.LAYERS
        if not layers.is_dir():
            return
        kept: set[str] = set()
        live: set[str] = set()
        for each in (self.store.path / SANDBOXES).glob("*.json"):
            record = _read(each) or {}
            kept.update(record.get("reads") or ())  # type: ignore[arg-type]
            live.add(str(record.get("id")))
        for each in (self.store.path / SNAPSHOTS).glob("*.json"):
            kept.update(_layers(_read(each) or {}))
        dropped = []
        for layer in layers.iterdir():
            name = layer.name.removesuffix(".top")
            parts = name.rsplit(".", 2)
            # A layer being unpacked is named with a dot first until it is whole.
            if name in kept or name.startswith(".") or (len(parts) == 3 and parts[1] in live):
                continue
            dropped.append(str(layer))
        if dropped:
            await self.store.run(
                "unshare", "rm", "-rf", "--one-file-system", "--", *dropped, timeout=3600
            )

    async def _forget_destroyed(self) -> None:
        """Drop the store's copy of each snapshot it wrote out or loaded that was destroyed
        from another machine, but one a Sandbox still runs on."""
        for each in sorted((self.store.path / SNAPSHOTS).glob("*.json")):
            record = _read(each) or {}
            if not record.get("written_out") or not self._destroyed(each.stem):
                continue
            try:
                await self.store.run("rmi", f"{worker.SNAPSHOT_REPOSITORY}:{each.stem}")
            except ProviderStartError as error:
                if "image not known" not in str(error):
                    continue  # a Sandbox booted from it still runs
            each.unlink(missing_ok=True)
            each.with_name(f".{each.stem}.lock").unlink(missing_ok=True)

    async def list_retained(self) -> list[dict[str, object]]:
        """Every Sandbox the store holds, kept or left by a process that ended without
        destroying it, and every snapshot, the store's and those written out to the shared
        file system."""
        found = store_path(self.config)
        sandboxes = sorted((found / SANDBOXES).glob("*.json"))
        if sandboxes:
            await self._configured()
        listed: list[dict[str, object]] = []
        for each in sandboxes:
            record = _read(each)
            if record is None:
                continue  # destroyed by another process as this one listed it
            handle = _handle(str(record["name"]))
            running = False
            with contextlib.suppress(ProviderStartError):
                running = (
                    await self.store.run(
                        "inspect", "-f", "{{.State.Running}}", str(record["name"]), timeout=30
                    )
                    == "true"
                )
            listed.append(
                _listing(handle, record, ",".join(record.get("roles") or ()), running)  # type: ignore[arg-type]
            )
        snapshots = {each.stem: _read(each) or {} for each in (found / SNAPSHOTS).glob("*.json")}
        # The store's copy of one written out is listed as the shared file system lists it.
        snapshots = {
            identity: record
            for identity, record in snapshots.items()
            if not record.get("written_out")
        } | self._written_out()
        for identity, record in sorted(snapshots.items()):
            handle = SNAPSHOT_PREFIX + identity
            listed.append(_listing(handle, record, ",".join(record.get("roles") or ()), False))  # type: ignore[arg-type]
        return listed

    async def destroy_retained(self, handle: str) -> None:
        if handle.startswith(SNAPSHOT_PREFIX):
            identity = _snapshot_id(handle)
            local = store_path(self.config) / SNAPSHOTS / f"{identity}.json"
            shared = self._shared_snapshots()
            there = shared is not None and exists(shared / f"{identity}.json")
            held = local.is_file()
            if not held and not there:
                raise ProviderCapabilityError(f"{self.id} holds no snapshot {handle}")
            if held:
                # Not forced: a Sandbox booted from the snapshot still runs on its image.
                await self._configured()
                try:
                    await self.store.run("rmi", f"{worker.SNAPSHOT_REPOSITORY}:{identity}")
                except ProviderStartError as error:
                    if "in use by a container" in str(error):
                        raise ProviderStartError(
                            f"could not destroy {handle}: a Sandbox booted from it still runs, "
                            "which is destroyed first"
                        ) from None
                    if "image not known" not in str(error):
                        raise ProviderStartError(f"could not destroy {handle}: {error}") from None
                local.unlink(missing_ok=True)
                local.with_name(f".{identity}.lock").unlink(missing_ok=True)
            if shared is not None and there:
                # Its record first: no machine loads a snapshot whose archives go.
                (shared / f"{identity}.json").unlink(missing_ok=True)
                for path in shared.glob(f"{identity}.*"):
                    path.unlink(missing_ok=True)
            if held:
                await self._collect()
            return
        await self._destroy(handle, retained=True)

    async def discard(self, handle: str) -> None:
        await self._destroy(handle, retained=False)

    async def _destroy(self, handle: str, *, retained: bool) -> None:
        """Remove a Sandbox by its handle, kept or left behind. ``retained`` requires one the
        store holds; otherwise one that is already gone needs nothing."""
        name = _named(handle)
        found = store_path(self.config) / SANDBOXES / f"{name.removeprefix(NAME_PREFIX)}.json"
        record = _read(found)
        if record is None:
            if retained:
                raise ProviderStartError(f"sandbox {handle!r} does not exist in {self.id}'s store")
            return
        await self._configured()
        await self.remove(record)

    async def attach_retained(
        self,
        handle: str,
        request: SandboxRequest,
        allocation: ResourceAllocation,
        image: ResolvedImage,
    ) -> PodmanSandbox:
        return await self._attach(handle, request, allocation, image, retained=True)

    async def reattach(
        self,
        handle: str,
        request: SandboxRequest,
        allocation: ResourceAllocation,
        image: ResolvedImage,
    ) -> PodmanSandbox:
        return await self._attach(handle, request, allocation, image, retained=False)

    async def _attach(
        self,
        handle: str,
        request: SandboxRequest,
        allocation: ResourceAllocation,
        image: ResolvedImage,
        *,
        retained: bool,
    ) -> PodmanSandbox:
        """A running Sandbox of the store as a Sandbox of this process, with its sessions
        and its Gateway tunnel to this process's Gateway; ``retained`` requires a kept
        solver. Its record, not this run's request, says how its network was confined."""
        name = _named(handle)
        await self._configured()
        record = _read(self.store.path / SANDBOXES / f"{name.removeprefix(NAME_PREFIX)}.json")
        if record is None:
            raise ProviderStartError(f"sandbox {handle!r} does not exist")
        role = str(record.get("role"))
        if retained and (
            not record.get("retained")
            or role not in {SandboxRole.SOLVER.value, SandboxRole.SHARED.value}
        ):
            raise ProviderCapabilityError(f"{handle!r} is not a retained Orbit solver sandbox")
        try:
            running = await self.store.run("inspect", "-f", "{{.State.Running}}", name, timeout=30)
        except ProviderStartError as error:
            raise ProviderStartError(f"sandbox {handle!r} does not exist: {error}") from None
        if running != "true":
            raise ProviderStartError(f"sandbox {handle!r} is not running")
        if record.get("image") != image.observed_identity:
            raise ProviderCapabilityError(f"{handle!r} does not use the expected image")
        mode = NetworkMode(str(record["network"]))
        request = request.model_copy(
            update={
                "network": request.network.model_copy(update={"mode": mode}),
                "role": SandboxRole(role),
            }
        )
        sealed = mode is not NetworkMode.OPEN and json.loads(
            await self.store.worker("network", name, "state")
        )
        gateway, listeners, targets = tunnel_plan(request)
        connections = AsyncExitStack()
        try:
            client, file_client, home = await self._connect(record, request.user, connections)
            if listeners:
                tunnel = GatewayTunnel(
                    _Exec(self.store, name, record["runtime_flags"]),  # type: ignore[arg-type]
                    listeners=listeners,
                    targets=targets,
                )
                connections.push_async_callback(tunnel.close)
                await tunnel.start()
            sandbox = PodmanSandbox(
                self,
                record,
                client,
                file_client,
                connections,
                request=request,
                resolved_image=image,
                allocation=allocation,
                home=home,
                gateway=gateway,
                sealed=sealed,
            )
            sandbox.state = SandboxState.READY
            if sealed:
                # This run's proxy and token, through a guestd session of this run's own.
                await sandbox._start_relay()
        except BaseException:
            await connections.aclose()
            raise
        return sandbox


def _layers(record: dict[str, object]) -> set[str]:
    """The volume layers a snapshot's record names."""
    return {
        str(layer)
        for stack in dict(record.get("volumes") or {}).values()  # type: ignore[call-overload]
        for layer in stack["layers"]
    }


async def _gpu_allocation(
    client: GuestClient, admitted: tuple[GpuDevice, ...], shared: int | None, user: str
) -> GpuAllocation:
    """The Sandbox's GPUs, once it shows exactly ``admitted``, by UUID, the driver's libraries
    registered: nvproxy reports no PCI address to nvidia-smi in it, so each is recorded as the
    machine reported it when it was admitted."""
    code, _, err, _ = await client.exec(["ldconfig"], timeout_sec=120)
    if code:
        raise ProviderStartError(f"could not register the GPU driver libraries: {err.strip()}")
    code, out, err, _ = await client.exec(
        ["nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader"], timeout_sec=120
    )
    ids = tuple(device.id for device in admitted)
    shown = [line.strip() for line in out.splitlines() if line.strip()]
    if code or sorted(map(str.lower, shown)) != sorted(map(str.lower, ids)):
        raise ProviderStartError(
            f"the Sandbox leased the GPUs {', '.join(ids)} and shows {', '.join(shown) or 'none'}"
            + (f": {err.strip()}" if err.strip() else "")
        )
    await check_cuda(client, admitted, user)
    return GpuAllocation(
        requested_count=len(admitted),
        provider_addresses=ids,
        lease_keys=ids,
        observed_devices=admitted,
        runtime_identity="runsc" + gvisor.BUILD,
        hold=GpuHold.WHOLE if shared is None else GpuHold.LIMIT,
        memory_mb=shared,
    )


def _listing(handle: str, record: dict[str, object], role: str, running: bool) -> dict[str, object]:
    return {
        "provider": "podman",
        "handle": handle,
        "episode": record.get("episode", ""),
        "role": role,
        "image": record.get("image", ""),
        "gpus": tuple(record.get("gpus") or ()),  # type: ignore[call-overload]
        "running": running,
        "cleanup_command": f"orbit sandbox destroy {handle}",
    }
