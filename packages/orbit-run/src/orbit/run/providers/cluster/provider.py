"""Rootless gVisor Sandboxes in the batch job each episode runs in, on a cluster whose login
node shares Orbit's cache with every compute node.

On the login node the Provider sizes an episode's job (:meth:`ClusterProvider.episode_job`)
for its solver and, one at a time, every verifier booted from its snapshots and a separate
one, and prepares the episode's images on the cluster ([`images`](images.py)). In the
job, Orbit runs the episode whole, and the Provider holds the job itself as the allocation
of every one of its Sandboxes (:class:`~orbit.run.providers.cluster.job.CurrentAllocation`):
each starts from its nodes' own stores. A snapshot needed beyond the job is written out
below the cache, and the episode goes on in its next job, which boots from that
(:class:`~orbit.core.errors.SandboxHandOff`).

Each node has a disk of its own (:func:`worker.lay_disk`). A snapshot pins its
prepared image and keeps a filesystem checkpoint of all its writable overlays.
Restoring that state on a new disk charges the data once and lets the Sandbox
reclaim it. A separate verifier mounts only candidate volumes as read-only lowers
for its own overlays. An inner engine gets a plain copy of its storage.

A Sandbox that spans several nodes runs on the job's first nodes, one container on each:
node 0 is where commands and files go, and every node gets the same network, its Gateway
and egress relay, the others on a network of their own, which ssh reaches, and a shared
directory of the cluster's file system at ``/shared``, which no node's ``storage_mb``
holds. A snapshot keeps every node's disk and the shared directory: node ``k`` of a Sandbox
booted from it starts from its node ``k``; a verifier booted from it sees the shared
directory as it was, read-only, and any other Sandbox a copy of its own.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import re
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from orbit.core.capability import (
    CapabilityProfile,
    GpuModel,
    SandboxNeeds,
    accepts_model,
    unmet,
)
from orbit.core.config import ClusterPartition, ClusterProviderConfig, KubernetesProviderConfig
from orbit.core.errors import (
    GuestUnreachableError,
    MemoryExhaustedError,
    ProviderCapabilityError,
    ProviderCapacityError,
    ProviderStartError,
    SandboxHandOff,
)
from orbit.core.sandbox import (
    SANDBOX_PIDS_LIMIT,
    GpuAllocation,
    ImageKind,
    ImageRef,
    PreparedTaskImage,
    Provider,
    ResolvedImage,
    ResourceAllocation,
    RetainedSandbox,
    SandboxRequest,
    SandboxRole,
    SandboxState,
)
from orbit.core.task import Task
from orbit.core.taskspec import ContainerFeature, NetworkMode, OperatingSystem, Resources
from orbit.run import guestd, image_recipes
from orbit.run.gpu import cuda_probe
from orbit.run.guestd import nodes as ssh
from orbit.run.image_recipes import Recipe
from orbit.run.providers import memory, relay, storage
from orbit.run.providers.cluster import images, managers, worker
from orbit.run.providers.cluster.job import (
    ENGINE_CPUS,
    ENGINE_OVERHEAD_MB,
    SHARED,
    SNAPSHOTS,
    Allocation,
    CurrentAllocation,
    JobReady,
    JobTransport,
    SandboxSteps,
    StepReady,
    cache,
    write,
)
from orbit.run.providers.desktop import CONTAINER_VARIABLE, require_resolution
from orbit.run.providers.docker import gvisor
from orbit.run.providers.privileges import set_and_prove_elevation
from orbit.run.providers.tunnel import PROXY_PORT, GatewayTunnel, TunneledSandbox, tunnel_plan
from orbit.run.transport import GuestClient

#: The worker, Podman's namespace and the control commands of every Sandbox in the job.
JOB_OVERHEAD_MB = 512
#: How long a Sandbox's step may take to start once the job's worker runs.
START_TIMEOUT_SEC = 900
#: How long copying a snapshot's shared directory for a Sandbox booted from it may take.
COPY_TIMEOUT_SEC = 4 * 3600
#: How long before the job's deadline a Sandbox that names no duration still starts: a
#: solver, which is saved and goes on in the episode's next job as the deadline comes.
MIN_LEFT_SEC = 300
#: The account an image named by its reference alone is prepared for.
USER = "user"


def _profiles(
    partition: ClusterPartition, config: ClusterProviderConfig
) -> tuple[CapabilityProfile, ...]:
    deviceless = isinstance(config, KubernetesProviderConfig) and config.deviceless
    return tuple(
        CapabilityProfile(
            provider=config.workload_manager,
            kind=ImageKind.CONTAINER,
            os=OperatingSystem.LINUX,
            arch=config.architecture,
            gui=True,
            network_modes=frozenset(NetworkMode),
            snapshot=True,
            gpus=partition.gpu_model is not None,
            gpu_models=(partition.gpu_model,) if partition.gpu_model else (),
            max_cpus=max(1, partition.max_cpus - ENGINE_CPUS),
            max_memory_mb=max(
                1,
                partition.max_memory_mb
                - ENGINE_OVERHEAD_MB
                - (0 if isinstance(config, KubernetesProviderConfig) else JOB_OVERHEAD_MB),
            ),
            max_nodes=partition.max_nodes,
            container_features=features,
            volumes=not deviceless,
            # A job's wall time, less what it keeps to drain.
            max_duration_sec=(config.walltime_minutes - config.drain_minutes) * 60,
        )
        for features in gvisor.podman_features(deviceless=deviceless)
    )


def _engines(resources: Resources) -> tuple[str, ...]:
    """Where a Sandbox's container engine keeps its storage, each path a volume of its own on
    its disk, kept whole: gVisor mounts no overlay over its own root, which Docker's
    containerd image store needs (AGENTS.md)."""
    if ContainerFeature.NESTED_CONTAINERS in resources.container_features:
        return gvisor.ENGINE_STORAGE
    return ()


def _container_size(resources: Resources) -> tuple[int, int, int, int]:
    return (*_size(resources), resources.nodes)


def _size(resources: Resources) -> tuple[int, int, int]:
    """CPUs, step memory and GPUs a Sandbox of ``resources`` holds on each of its nodes."""
    return resources.cpus, resources.memory_mb, resources.gpus


def _booted(needs: SandboxNeeds) -> list[Resources]:
    """The resources of a Sandbox and of each verifier booted from its snapshots."""
    booted = [needs.resources]
    verifier = needs.verifier
    while verifier is not None:
        booted.append(verifier.resources)
        verifier = verifier.verifier
    return booted


def _capacity(needs: SandboxNeeds, separate: Sequence[Resources] = ()) -> tuple[int, int, int, int]:
    """The allocation that holds a Sandbox and, one at a time, each verifier booted from its
    snapshot and each ``separate`` verifier: each node's CPUs, step memory and GPUs, and its
    nodes."""
    sizes = [(*_size(each), each.nodes) for each in (*_booted(needs), *separate)]
    cpus, memory_mb, gpus, nodes = zip(*sizes, strict=True)
    return max(cpus), max(memory_mb), max(gpus), max(nodes)


def _handle(job: Allocation, index: str) -> str:
    return f"{job.workload_manager}:{job.name}/{index}"


def _parse(handle: str, provider: str = "slurm") -> tuple[str, str]:
    match = re.fullmatch(re.escape(provider) + r":(orbit-[A-Za-z0-9]+)/([0-9]+)", handle)
    if match is None:
        raise ProviderCapabilityError(f"{handle!r} is no {provider} snapshot handle")
    return match[1], match[2]


def _resolved(
    config: ClusterProviderConfig, image: PreparedTaskImage, user: str | None = None
) -> ResolvedImage:
    """An image prepared on the cluster, which the cache holds as it was prepared, with the
    framework for ``user`` where one is asked for."""
    record = images.recorded(config, image) if image.kind is ImageKind.CONTAINER else None
    if record is None:
        raise ProviderCapabilityError(
            f"the cluster cache holds no image {image.prepared_identity} prepared for the cluster"
        )
    if user is not None and record.get("user") != user:
        raise ProviderCapabilityError(
            f"{image.prepared_identity} was prepared for the account {record.get('user')!r}, "
            f"not {user!r}"
        )
    return ResolvedImage(
        kind=ImageKind.CONTAINER,
        prepared_identity=image.prepared_identity,
        observed_identity=image.prepared_identity,
        observed_ref=image.runtime_ref,
    )


@dataclass(eq=False)
class _Snapshot:
    index: str
    """The Sandbox's index in the job that saved it."""
    images: tuple[str, ...]
    """Each node's original image, by its number in the Sandbox, in its store."""
    prepared_identity: str
    episode_id: str
    roles: tuple[Literal["solver", "verifier"], ...]
    reason: str
    prepared: PreparedTaskImage | None = None
    """Available on a local save. Imported snapshots already have their own archives."""
    volumes: tuple[dict[str, dict[str, object]], ...] = ()
    """By node and path, the root filesystem checkpoint, its mount plan and
    any extra layers serving individual candidates and nested engines."""
    archives: tuple[str, ...] = ()
    """Below the cache, each node's, once it was written out for a later job to boot from."""
    written: tuple[int, ...] = ()
    """Live bytes on each node's disk above its initial boot baseline."""
    shared: str | None = None
    """The Sandbox's shared directory, below the cache, which no one changes any more."""

    def layers_of(self, rank: int) -> set[str]:
        """The volume layers of node ``rank``, which its node's store holds."""
        stacks = self.volumes[rank] if rank < len(self.volumes) else {}
        return {str(layer) for stack in stacks.values() for layer in stack["layers"]}  # type: ignore[attr-defined]


@dataclass(eq=False)
class _Chain:
    """The job's allocation, what runs in it and what its stores hold."""

    job: Allocation
    ready: JobReady
    seeds: tuple[str, ...]
    """The image each node of the job loaded first, by the ID Podman gives it."""
    cpus: int
    memory_mb: int
    gpus: int
    """Each node's, for its Sandboxes: the job's less what its worker and Orbit hold."""
    running: dict[str, tuple[int, int, int, int]] = field(default_factory=dict)
    """Each running Sandbox's CPUs, step memory and GPUs on each of the nodes it spans, and
    how many it spans, from the first."""
    images: set[str] = field(default_factory=set)
    """The images loaded since on every node, a separate verifier's, by the ID Podman gives
    them."""
    deadline: datetime | None = None
    """When Orbit must begin to save what runs here, before the job's wall time ends it,
    which leaves the drain to save it and write it out."""
    count: int = 0
    closed: bool = False

    @property
    def nodes(self) -> tuple[str, ...]:
        return self.ready.nodes

    def reserve(self, resources: Resources) -> str | None:
        """A new Sandbox's index in the job, if it fits beside what runs on each of the
        nodes it spans."""
        size, count = _size(resources), resources.nodes
        if isinstance(self.job.config, KubernetesProviderConfig) and not self.fits(resources):
            return None
        capacity = (self.cpus, self.memory_mb, self.gpus)
        if self.closed or count > len(self.nodes):
            return None
        for node in range(count):
            # Every Sandbox spans the job's first nodes.
            used = [
                sum(held[part] for held in self.running.values() if held[3] > node)
                for part in range(3)
            ]
            if any(u + s > c for u, s, c in zip(used, size, capacity, strict=True)):
                return None
        self.count += 1
        index = str(self.count)
        self.running[index] = (*size, count)
        return index

    def fits(self, resources: Resources) -> bool:
        """Whether a Sandbox of ``resources`` fits the job with nothing beside it."""
        size = _size(resources)
        capacity = (self.cpus, self.memory_mb, self.gpus)
        if isinstance(self.job.config, KubernetesProviderConfig):
            return _container_size(resources) == (*capacity, len(self.nodes))
        return resources.nodes <= len(self.nodes) and all(
            s <= c for s, c in zip(size, capacity, strict=True)
        )

    def left(self) -> float | None:
        """How many seconds the job's deadline leaves; None without one."""
        if self.deadline is None:
            return None
        return (self.deadline - datetime.now(UTC)).total_seconds()

    def lasts(self, seconds: float) -> bool:
        """Whether the job's deadline leaves ``seconds`` more."""
        left = self.left()
        return left is None or left >= seconds


async def _guest(
    steps: SandboxSteps,
    ready: StepReady,
    user: str,
    watchers: Sequence[memory.GuestEvents],
    stack: AsyncExitStack,
) -> GuestClient:
    transport = JobTransport(
        steps.step(
            "exec",
            "env",
            f"ORBIT_AGENT_USER={user}",
            guestd.PYTHON["linux"],
            "-I",
            "/opt/orbit/guestd/main.py",
            "--stdio",
        ),
        steps,
        ready,
        watchers,
    )
    client = GuestClient(transport)
    stack.push_async_callback(client.close)
    await transport.start()
    return client


async def _gpu_allocation(
    clients: Sequence[GuestClient],
    readies: Sequence[StepReady],
    resources: Resources,
    chain: _Chain,
    model: GpuModel | None,
) -> GpuAllocation | None:
    """Check each node's GPUs, as the step and the guest see them, against the Task's and,
    where the job's queue is known, the ``model`` it offers, and register the driver's
    libraries there; every node's, as one allocation."""
    if not resources.gpus:
        return None
    for client, ready in zip(clients, readies, strict=True):
        ids = tuple(device.id for device in ready.devices)
        for device in ready.devices:
            least = max((model.memory_mb or 0) if model else 0, resources.gpu_memory_mb or 0)
            if (
                (model is not None and not accepts_model((model.name,), device.model))
                or not accepts_model(resources.gpu_types, device.model)
                or (device.memory_total_mb or 0) < least
            ):
                raise ProviderCapabilityError(
                    f"{chain.job.workload_manager} allocated an incompatible GPU on {ready.node}: "
                    f"{device}"
                )
        code, _, err, _ = await client.exec(["ldconfig"])
        if code:
            raise ProviderStartError(f"could not register the GPU driver libraries: {err}")
        code, out, err, _ = await client.exec(
            ["nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader"]
        )
        if code or set(out.split()) != set(ids) or len(set(ids)) != resources.gpus:
            raise ProviderStartError(
                f"{chain.job.workload_manager} GPU allocation does not match guest devices "
                f"on {ready.node}: {out} {err}"
            )
        code, _, err, timed_out = await client.exec(cuda_probe(resources.gpus), timeout_sec=120)
        if code != 0 or timed_out:
            detail = "timed out" if timed_out else err.strip()[-2000:] or f"exit code {code}"
            raise ProviderStartError(f"CUDA preflight failed on {ready.node}: {detail}")
    devices = tuple(device for ready in readies for device in ready.devices)
    ids = tuple(device.id for device in devices)
    return GpuAllocation(
        requested_count=resources.gpus * len(readies),
        provider_addresses=ids,
        lease_keys=ids,
        observed_devices=devices,
        runtime_identity=chain.ready.runtime,
    )


class ClusterSandbox(TunneledSandbox):
    """A Sandbox on one or more nodes of the job. Commands and files go to node 0; the seal,
    the egress relay and the proxy variables apply on every node."""

    def __init__(
        self,
        provider: ClusterProvider,
        chain: _Chain,
        nodes: Sequence[SandboxSteps],
        clients: Sequence[GuestClient],
        connections: AsyncExitStack,
        file_client: GuestClient,
        *,
        request: SandboxRequest,
        resolved_image: ResolvedImage,
        allocation: ResourceAllocation,
        home: str,
        gateway: str | None,
        laid: Sequence[int] = (),
        variables: Sequence[dict[str, str]] = (),
    ) -> None:
        super().__init__(
            sandbox_id=f"{chain.job.id}.{nodes[0].index}",
            request=request,
            resolved_image=resolved_image,
            allocation=allocation,
            agent_user=request.user,
            agent_home=home,
        )
        self.provider = provider
        self.chain = chain
        self.steps = nodes[0]
        self.nodes = tuple(nodes)
        self.connections = connections
        self._clients = tuple(clients)
        self._client, self._file_client = clients[0], file_client
        self._local_gateway = gateway
        self._relay = None
        self._sealed = request.network.mode is not NetworkMode.OPEN
        if len(nodes) > 1:
            self._peers = (
                *(f"node{rank}" for rank in range(len(nodes))),
                worker.GROUP + "0/24",
            )
        #: Each node's group variables, which node 0's commands get from here and every
        #: node's ssh sessions from its sshd.
        self._node_variables = tuple(variables)
        if variables:
            self._variables = variables[0]
        #: Each node's disk usage on the first boot, before the agent ran.
        self.laid = tuple(laid) + (0,) * (len(nodes) - len(laid))
        #: The nodes' ssh keys (``guestd/nodes.py``), new for each Sandbox of several.
        self.keys: dict[str, list[str]] = {}
        #: Its shared directory, below the cache.
        self.shared: str | None = None

    async def _network(self, mode: str) -> None:
        await self.chain.job.control(
            mode, self.steps.index, nodes=[node.node for node in self.nodes]
        )

    async def join(self, relays: Sequence[str | None]) -> None:
        """Join the nodes of a Sandbox of several with ssh, again as what a command takes
        changes: each node's sessions get what guestd's commands get on node 0, the node's
        group variables and, while the Sandbox is sealed, the proxy variables of its node's
        relay (``guestd/nodes.py``)."""
        count = len(self.nodes)
        if count < 2:
            return
        for rank, (client, address, own) in enumerate(
            zip(self._clients, relays, self._node_variables, strict=True)
        ):
            proxied = relay.variables(address, "127.0.0.1", self._peers) if address else {}
            config = dict(
                rank=rank,
                names=[f"node{each}" for each in range(count)],
                addresses=[f"{worker.GROUP}{each + 1}" for each in range(count)],
                account=self.request.user,
                keys=self.keys,
                variables=own | proxied,
            )
            # The keys go by a root process's environment, never a command line.
            code, _, error, _ = await client.exec(
                [guestd.PYTHON["linux"], "-I", "/opt/orbit/guestd/nodes.py", "join"],
                env={ssh.VARIABLE: json.dumps(config)},
            )
            if code:
                raise ProviderStartError(f"could not join node {rank} with ssh: {error.strip()}")

    async def open_egress(self) -> None:
        if self._sealed:
            for client in self._clients:
                await relay.stop(client, self.request)
            await self.join([None] * len(self._clients))
            await self._network("open")
            self._relay = None
            self._sealed = False

    async def close_egress(self) -> None:
        if self.request.network.mode is NetworkMode.OPEN:
            return
        if not self._sealed:
            await self._network("block")
        self._sealed = True
        relays = [
            await relay.start(
                client,
                self.request,
                self.allocation,
                proxy=f"http://127.0.0.1:{PROXY_PORT}",
                host="127.0.0.1",
                peers=self._peers,
            )
            for client in self._clients
        ]
        self._relay = relays[0]
        await self.join(relays)

    def requires_handoff(self, resources: Resources) -> bool:
        return isinstance(self.provider.config, KubernetesProviderConfig) and not self.chain.fits(
            resources
        )

    async def export_snapshot(self, handle: str) -> None:
        snapshot = self.provider.snapshots[handle]
        if not snapshot.archives:
            await self.provider.write_out(self.chain, snapshot)

    async def snapshot(
        self, *, roles: tuple[Literal["solver", "verifier"], ...], reason: str
    ) -> RetainedSandbox:
        """Checkpoint each node over its original image. New state is published
        only after all nodes finish, retaining the initial disk baseline."""
        written = []
        for client, laid in zip(self._clients, self.laid, strict=True):
            await client.release_reserve()
            written.append(await storage.settled(client, laid, self.request.resources.storage_mb))
        # The relay and the guest's sessions end before the container stops.
        for client in self._clients:
            await relay.stop(client, self.request)
        self._relay = None
        await self.connections.aclose()
        saved = await self.chain.job.save(self.steps.index, nodes=len(self.nodes))
        for (_, volumes), baseline in zip(saved, self.laid, strict=True):
            volumes["/"]["baseline"] = baseline
        snapshot = _Snapshot(
            index=self.steps.index,
            images=tuple(image for image, _ in saved),
            volumes=tuple(volumes for _, volumes in saved),
            prepared_identity=self.request.prepared_image.prepared_identity,
            prepared=self.request.prepared_image,
            episode_id=self.request.episode_id,
            roles=roles,
            reason=reason,
            written=tuple(written),
            shared=self.shared,
        )
        handle = _handle(self.chain.job, self.steps.index)
        self.provider.snapshots[handle] = snapshot
        # The final save its retention keeps: as asked, or as a moved solver's, which booted
        # from a snapshot and is kept as one in place of running.
        kept = self.request.retention == "snapshot" or (
            self.request.retention == "keep" and self.request.snapshot is not None
        )
        if kept and not self.request.planned_saves:
            await self.provider.write_out(self.chain, snapshot)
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
        try:
            await self.connections.aclose()
        finally:
            try:
                await self.provider.release(self.chain, self.steps.index)
            finally:
                if self.shared is not None:
                    shared, self.shared = self.shared, None
                    self.provider.shared_users[shared] -= 1
                    await self.provider.release_shared(shared)
        self.state = SandboxState.DESTROYED


@dataclass(frozen=True)
class EpisodeJob:
    """The job one episode runs in, as the login node submits it."""

    partition: ClusterPartition
    cpus: int
    memory_mb: int
    gpus: int
    """Each node's."""
    nodes: int
    storage_mb: int
    """What its images and its Sandboxes' disks may take of a node's own disk, where its
    workload manager schedules disk; else 0."""
    alternatives: tuple[ClusterPartition, ...] = ()


class ClusterProvider(Provider):
    """A cluster's Sandboxes, whatever its workload manager, whose name is the Provider's.
    On the login node, ``current`` none: the cluster's profiles, its episode jobs' sizes, its
    images and the snapshots written out to its cache. In an episode's job, ``current`` that
    job: the episode's Sandboxes, all in it."""

    supports_asset_mounts = True

    def __init__(
        self, config: ClusterProviderConfig, current: CurrentAllocation | None = None
    ) -> None:
        self.config = config
        self.name = config.workload_manager
        self.architecture = config.architecture
        self.current = current
        self.builder: images.Builder | None = None
        #: The partition the job runs in.
        self.partition = (
            next((part for part in config.partitions if part.name == current.partition), None)
            if current is not None
            else None
        )
        #: The job's allocation, once its first Sandbox opened it.
        self.chain: _Chain | None = None
        self._opening = asyncio.Lock()
        #: The snapshots the job's stores hold, by handle: those saved here, and those an
        #: earlier job wrote out that a Sandbox here booted from.
        self.snapshots: dict[str, _Snapshot] = {}
        #: How many running Sandboxes use each shared directory, below the cache.
        self.shared_users: dict[str, int] = {}
        #: The volume layers each Sandbox in the job reads, a view's lowers or what it copied,
        #: by its index, on each of its nodes; and, on each node of the job, the layers of
        #: destroyed snapshots that one of them still reads, dropped once none does.
        self.lowers: dict[str, tuple[set[str], ...]] = {}
        self.dropping: dict[int, set[str]] = {}

    async def profiles(self) -> tuple[CapabilityProfile, ...]:
        return tuple(
            profile for p in self.config.partitions for profile in _profiles(p, self.config)
        )

    def check_asset_paths(self, task: Task) -> None:
        """Pods only see the submitter's files under the configured claim mount.
        Batch nodes can also share other filesystems. Each worker checks its own paths.
        """
        if not isinstance(self.config, KubernetesProviderConfig) or task.folder is None:
            return
        root = cache(self.config)
        for path in (task.folder.root, *task.shared_inputs.values()):
            if not path.resolve().is_relative_to(root):
                raise ProviderCapabilityError(
                    f"{task.spec.name}: Kubernetes cannot see {path}. Download the Task and "
                    f"its adjacent cache under shared_fs_dir ({root}) on the shared volume."
                )

    def select_images(self, tasks: Sequence[Task]) -> None:
        """Standalone preparation targets this cluster's native container architecture.
        Only a Run needs queues that can host the eventual Sandboxes.
        """
        for task in tasks:
            if task.spec.os is not OperatingSystem.LINUX or any(
                image.kind is not ImageKind.CONTAINER for image in task.spec.images
            ):
                raise ProviderCapabilityError(
                    f"{task.spec.name}: {self.name} prepares Linux container images only"
                )
            task.provider = task.verifier_provider = self.name

    def _partitions(
        self, needs: SandboxNeeds, *, separate: Sequence[Resources] = (), placing: bool = True
    ) -> tuple[ClusterPartition, ...]:
        """All eligible queues that can share a single scheduler request."""
        dedicated = isinstance(self.config, KubernetesProviderConfig)
        if dedicated:
            cpus, memory_mb, gpus, nodes = _container_size(needs.resources)
            needs = needs.model_copy(update={"verifier": None})
        else:
            cpus, memory_mb, gpus, nodes = _capacity(needs, separate)
            memory_mb += JOB_OVERHEAD_MB
        eligible = []
        for part in self.config.partitions:
            if (
                (placing and not gpus and not managers.allows_cpu(self.config, part))
                or gpus > part.max_gpus
                or cpus + ENGINE_CPUS > part.max_cpus
                or memory_mb + ENGINE_OVERHEAD_MB > part.max_memory_mb
                or (dedicated and gpus < part.min_gpus)
                or nodes > part.max_nodes
            ):
                continue
            if any(not unmet(profile, needs) for profile in _profiles(part, self.config)):
                eligible.append(part)
        return managers.compatible(eligible, gpus)

    def episode_job(
        self,
        needs: SandboxNeeds,
        separate: Sequence[Resources] = (),
        prepared: Sequence[PreparedTaskImage] = (),
    ) -> EpisodeJob | None:
        """The job an episode runs in: on compatible queues, of as many nodes as
        the most its solver or a verifier spans, each with room for the largest of them, one
        at a time, the solver, every verifier booted from its snapshots and each ``separate``
        verifier, beside the worker and Orbit's own process; None where no queue serves it.
        Where the workload manager schedules disk, it asks for room on each node's own for
        its ``prepared`` images, the solver's and its snapshot verifiers' ``storage_mb`` and
        the largest separate verifier's, with room for overlapping saves and staging."""
        parts = self._partitions(needs, separate=separate)
        if not parts:
            return None
        cpus, memory_mb, gpus, nodes = _capacity(needs, separate)
        storage_mb = 0
        if managers.schedules_disk(self.config):
            storage_mb = (
                sum(each.storage_mb for each in _booted(needs))
                + max((each.storage_mb for each in separate), default=0)
                + sum(images.loaded_mb(self.config, each) for each in prepared)
            )
        if isinstance(self.config, KubernetesProviderConfig):
            # At most the previous and next saves coexist. Each can also hold
            # exported volume contents for a separate verifier on a FUSE worker.
            saves = min(2, max(needs.saves, int(needs.snapshot)))
            copies = 1 if self.config.deviceless else 2
            storage_mb += saves * copies * needs.resources.storage_mb
            storage_mb += (storage_mb + 4) // 5  # 20% for staging and filesystem overhead.
            return EpisodeJob(parts[0], *_container_size(needs.resources), storage_mb, parts[1:])
        return EpisodeJob(
            partition=parts[0],
            alternatives=parts[1:],
            cpus=cpus + ENGINE_CPUS,
            memory_mb=memory_mb + JOB_OVERHEAD_MB + ENGINE_OVERHEAD_MB,
            gpus=gpus,
            nodes=nodes,
            storage_mb=storage_mb,
        )

    def refusals(self, needs: SandboxNeeds, *, user: str, role: SandboxRole) -> tuple[str, ...]:
        if self.current is not None:
            # The job was sized for its episode: each Sandbox is admitted by what it holds.
            return ()
        if not self._partitions(
            needs,
            placing=role is SandboxRole.SOLVER or isinstance(self.config, KubernetesProviderConfig),
        ):
            return (
                f"no configured {self.name} queue serves that episode's job"
                + (" with the verifier booted from its snapshot" if needs.verifier else ""),
            )
        return ()

    async def preflight(self, needs: Sequence[SandboxNeeds] = ()) -> None:
        if self.current is not None:
            managers.ALLOCATIONS[type(self.config)].check(self.current.nodes[0])
            return
        partitions = (
            self.config.partitions
            if not needs
            else tuple(part for need in needs for part in self._partitions(need))
        )
        # Images are prepared in a job of the build partition's.
        names = {part.name for part in partitions} | {
            p.name for p in images.build_partitions(self.config)
        }
        await managers.preflight(
            self.config, [part for part in self.config.partitions if part.name in names]
        )

    async def prepare_image(self, image: ImageRef | PreparedTaskImage) -> PreparedTaskImage:
        """Check an image prepared for the cluster: one a Task names is prepared there from
        its recipe (:meth:`prepare_recipe`), as no container runtime runs here."""
        if isinstance(image, ImageRef):
            if image.kind is not ImageKind.CONTAINER:
                raise ProviderCapabilityError(f"{self.name} requires a Linux container image")
            # For the account Orbit's images run their agent as. No Task says whether one of
            # its Sandboxes spans several nodes, so the image carries the nodes' OpenSSH.
            multinode = managers.spans_nodes(self.config)
            pinned = await image_recipes.pin(image.reference)
            prepared, _ = await self.prepare_recipe(
                Recipe(
                    key=image_recipes.key(
                        "external-ref",
                        reference=pinned,
                        context=None,
                        user=USER,
                        keep_alive=False,
                        multinode=multinode,
                        arch=self.architecture,
                    ),
                    source="external-ref",
                    reference=pinned,
                    user=USER,
                    multinode=multinode,
                )
            )
            return prepared
        _resolved(self.config, image)
        return image

    @asynccontextmanager
    async def build_images(self) -> AsyncIterator[None]:
        """Reuse the builder until the CLI finishes preparing this set of Tasks."""
        async with images.Builder(self.config) as builder:
            self.builder = builder
            try:
                yield
            finally:
                self.builder = None

    async def prepare_recipe(self, recipe: Recipe) -> tuple[PreparedTaskImage, bool]:
        """Prepare an image on the cluster, once per key; return it and whether an earlier
        preparation had."""
        return await images.prepare(self.config, recipe, self.builder)

    async def create(self, request: SandboxRequest) -> ClusterSandbox:
        if self.current is None:
            raise ProviderCapabilityError(
                f"{self.name} starts Sandboxes only in the cluster's episode jobs, each of "
                "which runs one episode whole: Orbit submits them from the login node"
            )
        await self.accepts(request)
        if self.chain is not None:
            self.chain.job.ensure_running()
        count = request.resources.nodes
        # A solver names no duration: it is saved as the deadline comes.
        lasting = request.duration_sec or MIN_LEFT_SEC
        shared: str | None = None
        written: tuple[int, ...] = ()
        if request.snapshot is None:
            resolved = _resolved(self.config, request.prepared_image, request.user)
            chain = await self._chain(
                [_seed(request.prepared_image.runtime_ref, resolved.observed_identity)]
            )
            if not chain.lasts(lasting):
                raise ProviderCapabilityError(self._too_late(chain, lasting))
            index = self._reserve(chain, request.resources)
            stacks: list[dict[str, dict[str, object]] | None] = [None] * count
            fills: list[str] = []
            try:
                loaded = [await self._load(chain, request.prepared_image)] * count
                if request.volumes_from is not None:
                    stacks, fills = await self._views(chain, request.volumes_from, count)
            except BaseException:
                chain.running.pop(index, None)
                raise
        else:
            shared, written = self._snapshot_state(request.snapshot)
            chain, index, resolved, loaded, stacks = await self._boot(request, lasting)
            fills = []
        # What its views and copies read, which stays as long as it does.
        self.lowers[index] = tuple(
            {str(layer) for stack in (each or {}).values() for layer in stack["layers"]}  # type: ignore[attr-defined]
            for each in stacks
        )
        readonly = shared is not None
        try:
            if shared is None and count > 1:
                shared, readonly = f"{SHARED}/{chain.job.name}-{index}", False
                (cache(self.config) / shared).mkdir(mode=0o700, parents=True)
            elif shared is not None and request.role is not SandboxRole.VERIFIER:
                # The snapshot's stays as it is, for whatever else boots from it.
                source, shared, readonly = shared, f"{SHARED}/{chain.job.name}-{index}", False
                await chain.job.control(
                    "copy", source, shared, nodes=(chain.nodes[0],), timeout=COPY_TIMEOUT_SEC
                )
            return await self._start(
                chain,
                index,
                request,
                resolved,
                loaded,
                stacks,
                fills=fills,
                shared=(shared, readonly) if shared is not None else None,
                written=written,
            )
        except BaseException:
            await asyncio.shield(self.release(chain, index))
            await asyncio.shield(self.release_shared(shared))
            raise

    def _snapshot_state(self, handle: str) -> tuple[str | None, tuple[int, ...]]:
        """The shared directory a snapshot keeps, and what each of its nodes held."""
        found = self.snapshots.get(handle)
        if found is not None:
            return found.shared, found.written
        name, index = _parse(handle, self.name)
        try:
            saved = json.loads(
                (cache(self.config) / SNAPSHOTS / f"{name}-{index}.json").read_text()
            )
            return saved.get("shared"), tuple(int(each) for each in saved.get("written") or ())
        except (OSError, ValueError, TypeError, AttributeError):
            return None, ()  # Its boot says why.

    async def release_shared(self, path: str | None) -> None:
        """Remove a shared directory, below the cache, once no running Sandbox uses it and no
        snapshot keeps it, the job's or one written out."""
        if path is None or self.shared_users.get(path):
            return
        if any(snapshot.shared == path for snapshot in self.snapshots.values()):
            return
        for record in (cache(self.config) / SNAPSHOTS).glob("*.json"):
            with suppress(OSError, ValueError, AttributeError):
                if json.loads(record.read_text()).get("shared") == path:
                    return
        await asyncio.to_thread(worker.remove_tree, str(cache(self.config) / path))

    async def _boot(
        self, request: SandboxRequest, lasting: float
    ) -> tuple[_Chain, str, ResolvedImage, list[str], list[dict[str, dict[str, object]] | None]]:
        """Where a Sandbox booted from a snapshot runs: in the job, from the snapshot its stores
        hold, saved here or loaded from what an earlier job wrote out. Node ``k`` boots from
        the snapshot's node ``k``, with its volumes' stacks. A snapshot saved here that the job
        would not last the Sandbox ``lasting`` seconds is written out instead, for the
        episode's next job (:class:`SandboxHandOff`)."""
        handle = request.snapshot
        assert handle is not None
        name, index = _parse(handle, self.name)
        snapshot = self.snapshots.get(handle)
        held = snapshot is not None
        if snapshot is None:
            snapshot = self._written_out(handle, name, index)
        count = request.resources.nodes
        if count > len(snapshot.images):
            raise ProviderCapabilityError(
                f"{handle!r} keeps {len(snapshot.images)} node(s), fewer than the {count} the "
                "Sandbox booted from it spans"
            )
        if snapshot.prepared_identity != request.prepared_image.prepared_identity:
            raise ProviderCapabilityError(
                f"{handle!r} was not taken from the Task's prepared solver image"
            )
        resolved = ResolvedImage(
            kind=ImageKind.CONTAINER,
            prepared_identity=snapshot.prepared_identity,
            observed_identity=snapshot.images[0],
            observed_ref=snapshot.images[0],
        )
        if held:
            chain = self.chain
            assert chain is not None, "the job's stores hold every snapshot booted here"
        else:
            seeds = [
                _seed(snapshot.archives[rank], image, _layer_archives(snapshot, rank))
                for rank, image in enumerate(snapshot.images)
            ]
            chain = await self._chain(seeds, snapshot=(handle, snapshot))
            if self.snapshots.get(handle) is not snapshot:
                # The job's stores were opened for another Sandbox.
                await self._import(chain, handle, snapshot)
        if not chain.lasts(lasting):
            if held and name == chain.job.name:
                if not snapshot.archives:
                    await self.write_out(chain, snapshot)
                raise SandboxHandOff(handle)
            # One an earlier job wrote out would not last a later one either.
            raise ProviderCapabilityError(self._too_late(chain, lasting))
        booted = self._reserve(chain, request.resources)
        stacks: list[dict[str, dict[str, object]] | None] = [
            snapshot.volumes[rank] if rank < len(snapshot.volumes) else {} for rank in range(count)
        ]
        return chain, booted, resolved, list(snapshot.images[:count]), stacks

    async def _views(
        self, chain: _Chain, handle: str, count: int
    ) -> tuple[list[dict[str, dict[str, object]] | None], list[str]]:
        """The stacks of a snapshot's volume candidates, by node, which a Sandbox of another
        image, a separate verifier, mounts views of, and each node's image, which holds what
        lies below them: from the job's stores, which load one an earlier job wrote out. Never
        a ``VOLUME`` or an engine's storage, which are its image's own."""
        snapshot = self.snapshots.get(handle)
        if snapshot is None:
            snapshot = self._written_out(handle, *_parse(handle, self.name))
            await self._import(chain, handle, snapshot)
        stacks: list[dict[str, dict[str, object]] | None] = [
            {
                path: stack
                for path, stack in (
                    snapshot.volumes[rank] if rank < len(snapshot.volumes) else {}
                ).items()
                if stack["kind"] == "candidate"
            }
            for rank in range(count)
        ]
        return stacks, [image.removeprefix("sha256:") for image in snapshot.images[:count]]

    def _written_out(self, handle: str, name: str, index: str) -> _Snapshot:
        """The snapshot ``handle`` names, as the record an earlier job wrote out says."""
        try:
            saved = json.loads(
                (cache(self.config) / SNAPSHOTS / f"{name}-{index}.json").read_text()
            )
        except FileNotFoundError:
            raise ProviderCapabilityError(f"{self.name} holds no snapshot {handle}") from None
        except (OSError, ValueError):
            saved = None
        try:
            assert isinstance(saved, dict)
            images = tuple(str(image) for image in saved["images"])
            return _Snapshot(
                index=index,
                images=images,
                prepared_identity=str(saved["prepared_identity"]),
                episode_id=str(saved["episode"]),
                roles=tuple(saved["roles"]),
                reason=str(saved["reason"]),
                volumes=tuple(dict(each) for each in saved.get("volumes") or ()),
                archives=tuple(_archive(name, index, rank) for rank in range(len(images))),
                written=tuple(int(each) for each in saved.get("written") or ()),
                shared=saved.get("shared"),
            )
        except (AssertionError, KeyError, TypeError, ValueError):
            raise ProviderCapabilityError(
                f"{handle!r} was written out by an engine that records snapshots otherwise"
            ) from None

    async def _import(self, chain: _Chain, handle: str, snapshot: _Snapshot) -> None:
        """Load a snapshot an earlier job wrote out into the job's running stores: each node's
        image and volume layers into the store of the job's node of its number, at once."""
        ranks = range(min(len(snapshot.images), len(chain.nodes)))
        loaded = await asyncio.gather(
            *(
                chain.job.control(
                    "load",
                    snapshot.archives[rank],
                    snapshot.images[rank].removeprefix("sha256:"),
                    *itertools.chain.from_iterable(_layer_archives(snapshot, rank).items()),
                    nodes=(chain.nodes[rank],),
                    timeout=3600,
                )
                for rank in ranks
            ),
            return_exceptions=True,
        )
        if failed := next((each for each in loaded if isinstance(each, BaseException)), None):
            raise failed
        self.snapshots[handle] = snapshot

    async def _load(self, chain: _Chain, image: PreparedTaskImage) -> str:
        """Load an image prepared for the cluster into the job's stores, on each node that
        does not hold it; return the ID Podman gives it."""
        loaded = image.prepared_identity
        lacking = [
            node for node, seed in zip(chain.nodes, chain.seeds, strict=True) if seed != loaded
        ]
        if lacking and loaded not in chain.images:
            await chain.job.control(
                "load",
                image.runtime_ref,
                loaded.removeprefix("sha256:"),
                nodes=lacking,
                timeout=3600,
            )
            chain.images.add(loaded)
        return loaded

    async def _chain(
        self,
        seeds: Sequence[dict[str, object]],
        *,
        snapshot: tuple[str, _Snapshot] | None = None,
    ) -> _Chain:
        """The job's allocation, which its first Sandbox opens, each of whose nodes is seeded
        with an image from its archive below the cache: an image prepared for the cluster,
        or a node of a written-out ``snapshot``, with that node's volume layers; the job's
        nodes past ``seeds`` take the first's image alone."""
        async with self._opening:
            if self.chain is None:
                self.chain = await self._open(seeds)
                if snapshot is not None:
                    self.snapshots[snapshot[0]] = snapshot[1]
            return self.chain

    async def _open(self, seeds: Sequence[dict[str, object]]) -> _Chain:
        current = self.current
        assert current is not None
        each = [
            seeds[rank] if rank < len(seeds) else {**seeds[0], "layers": {}}
            for rank in range(len(current.nodes))
        ]
        job = managers.create_allocation(self.config, current)
        try:
            ready = await job.open(
                dict(
                    seeds=each,
                    version=gvisor.VERSION,
                    build=gvisor.BUILD_ID,
                    gpus=current.gpus,
                    architecture=self.architecture.value,
                )
            )
            if tuple(ready.nodes) != current.nodes:
                raise ProviderStartError(
                    f"{self.name} job {job.id}'s worker found the nodes {list(ready.nodes)}, "
                    f"not {list(current.nodes)}"
                )
        except BaseException:
            try:
                await asyncio.shield(job.close())
            except ProviderStartError as error:
                logging.getLogger("orbit.execution").warning(
                    "a job's worker that did not start did not end cleanly",
                    extra={"orbit_data": {"job": job.id, "error": str(error)}},
                )
            raise
        dedicated = isinstance(self.config, KubernetesProviderConfig)
        return _Chain(
            job=job,
            ready=ready,
            seeds=tuple("sha256:" + str(seed["image"]) for seed in each),
            cpus=current.cpus if dedicated else current.cpus - ENGINE_CPUS,
            memory_mb=current.memory_mb
            if dedicated
            else current.memory_mb - JOB_OVERHEAD_MB - ENGINE_OVERHEAD_MB,
            gpus=current.gpus,
            deadline=current.deadline,
        )

    def _reserve(self, chain: _Chain, resources: Resources) -> str:
        """A Sandbox's index in the job; a refusal where it never fits there, and a wait for
        room where only what runs beside it holds what it needs."""
        index = chain.reserve(resources)
        if index is not None:
            return index
        cpus, memory_mb, gpus = _size(resources)
        if chain.fits(resources):
            raise ProviderCapacityError(
                f"{self.name} job {chain.job.id}'s other Sandboxes hold what this one needs"
            )
        raise ProviderCapabilityError(
            f"{self.name} job {chain.job.id} holds {chain.cpus} CPUs, {chain.memory_mb} MiB "
            f"and {chain.gpus} GPUs of each of its {len(chain.nodes)} node(s) for Sandboxes, "
            f"too few for one of {cpus}, {memory_mb} and {gpus} on {resources.nodes}"
        )

    def _too_late(self, chain: _Chain, lasting: float) -> str:
        return (
            f"{self.name} job {chain.job.id}'s deadline leaves {chain.left() or 0:.0f} s, "
            f"fewer than the {lasting:.0f} s the Sandbox needs"
        )

    async def _start(
        self,
        chain: _Chain,
        index: str,
        request: SandboxRequest,
        resolved: ResolvedImage,
        loaded: Sequence[str],
        stacks: Sequence[dict[str, dict[str, object]] | None],
        *,
        fills: Sequence[str] = (),
        shared: tuple[str, bool] | None = None,
        written: Sequence[int] = (),
    ) -> ClusterSandbox:
        """Start a Sandbox in ``chain`` on its first nodes, node ``k`` from the image Podman
        holds there as ``loaded[k]``, with the views and copies of the snapshot's volume
        ``stacks[k]`` over what its image ``fills[k]`` holds, its own where none is named, or
        volumes of its own where None, the ``shared`` directory below the
        cache, read-only or not, and a disk for what its ``storage_mb`` leaves beside what the
        snapshot it boots from held on that node, ``written[k]``."""
        gateway, listeners, targets = tunnel_plan(request)
        resources = request.resources
        count = resources.nodes
        rooms = _rooms(resources, written)
        try:
            baselines = [worker.baseline(each) for each in stacks] if request.snapshot else None
        except ValueError as error:
            raise ProviderStartError(str(error)) from error
        env = dict(request.env)
        env[CONTAINER_VARIABLE] = str(request.desktop_resolution)
        if gateway:
            env["ORBIT_GATEWAY_URL"] = gateway
        runtime, args = gvisor.podman_runtime(resources.container_features)
        sealed = request.network.mode is not NetworkMode.OPEN
        nodes = [SandboxSteps(chain.job, index, node) for node in chain.nodes[:count]]
        # What the worker sizes each node's disk by and lays on it (worker.lay_disk).
        disk = dict(
            share=storage.METADATA_SHARE,
            reserve_mb=storage.HOST_RESERVE_MB,
            full=str(storage.host_full("{path}", "{free_mb}")),
            volumes=list(request.volumes),
            engines=list(_engines(resources)),
        )
        spec: dict[str, object] = dict(
            nodes=[
                dict(
                    image=loaded[rank].removeprefix("sha256:"),
                    asset_mounts=[asset.model_dump() for asset in request.asset_mounts],
                    disk=dict(
                        disk,
                        disk_mb=storage.disk_mb(0, resources.storage_mb),
                        restore_mb=resources.storage_mb - rooms[rank],
                        stacks=stacks[rank],
                        fill=fills[rank] if rank < len(fills) else None,
                    ),
                )
                for rank in range(count)
            ],
            runtime_args=args,
            gpus=resources.gpus,
            cpus=resources.cpus,
            memory_mb=resources.memory_mb,
            shm_mb=memory.shm_mb(resources.memory_mb),
            env=env,
            sealed=sealed,
            # What ends its processes as it is saved, as a Docker leaf's do.
            python=guestd.PYTHON["linux"],
            end_processes=gvisor.END_PROCESSES,
        )
        if shared is not None:
            spec["shared"] = dict(path=shared[0], readonly=shared[1], account=request.user)
        stack = AsyncExitStack()
        try:
            timeout = gvisor.EXPORT_SEC if request.snapshot else START_TIMEOUT_SEC
            readies = await chain.job.start(index, spec, nodes=count, timeout=timeout)
            if [ready.node for ready in readies] != [node.node for node in nodes]:
                raise ProviderStartError(
                    f"{self.name} ran Sandbox {index} on {[r.node for r in readies]}, not its nodes"
                )
            watchers: list[memory.GuestEvents] = []
            for node in nodes:
                watcher = await memory.GuestEvents.start(
                    node.step(
                        "exec", guestd.PYTHON["linux"], "-I", "-c", memory.WATCHER, gvisor.OOM_KILLS
                    ),
                    counter="the Sentry",
                )
                stack.push_async_callback(watcher.close)
                watchers.append(watcher)
            clients = [
                await _guest(node, ready, request.user, watchers, stack)
                for node, ready in zip(nodes, readies, strict=True)
            ]
            file_client = await _guest(nodes[0], readies[0], request.user, watchers, stack)
            healths = await asyncio.gather(
                *(client.health(timeout_sec=90) for client in (*clients, file_client))
            )
            home = str(healths[0].get("agent_home") or "")
            if not home:
                raise ProviderStartError(f"{self.name} guestd did not report an agent home")
            for client in clients:
                await gvisor.hold_tasks(client, SANDBOX_PIDS_LIMIT)
                await set_and_prove_elevation(client, request, request.user)
            gpu = await _gpu_allocation(
                clients,
                readies,
                resources,
                chain,
                self.partition.gpu_model if self.partition is not None else None,
            )
            desktop = None
            if healths[0].get("gui") and request.role is not SandboxRole.VERIFIER:
                async with asyncio.timeout(120):
                    while True:
                        try:
                            await clients[0].screenshot()
                            break
                        except MemoryExhaustedError:
                            raise
                        except (GuestUnreachableError, TimeoutError):
                            await asyncio.sleep(1)
                desktop = await require_resolution(
                    clients[0], request.desktop_resolution, container=True
                )
            # The disk already holds each restored file in its writable layer.
            # Measure against the original baseline, never a moving one.
            free, laid = [], []
            for rank, client in enumerate(clients):
                baseline = baselines[rank] if baselines is not None else None
                original, remaining = await storage.reserve_overlay(
                    client, resources.storage_mb, baseline, rank=rank
                )
                laid.append(original)
                free.append(remaining)
            variables = _group_variables(readies)
            if listeners:
                # Every node reaches the Gateway and the egress proxy, as node 0 does.
                for node in nodes:
                    tunnel = GatewayTunnel(node, listeners=listeners, targets=targets)
                    stack.push_async_callback(tunnel.close)
                    await tunnel.start()
            sandbox = ClusterSandbox(
                self,
                chain,
                nodes,
                clients,
                stack,
                file_client,
                request=request,
                resolved_image=resolved,
                allocation=ResourceAllocation(
                    cpus=resources.cpus,
                    memory_mb=resources.memory_mb,
                    memory_limited=chain.job.sandbox_memory_limited,
                    storage_mb=min(free),
                    gpu=gpu,
                    sudo=request.sudo,
                    network_mode=request.network.mode,
                    provider=self.name,
                    leaf=self.name,
                    runtime=runtime,
                    node=readies[0].node,
                    nodes=tuple(ready.node for ready in readies) if count > 1 else (),
                    desktop_resolution=desktop,
                ),
                home=home,
                gateway=gateway,
                laid=laid,
                variables=variables,
            )
            sandbox.volumes = tuple(readies[0].volumes)
            sandbox.deadline = chain.deadline
            sandbox.state = SandboxState.READY
            if count > 1:
                sandbox.keys = await _keys(clients[0])
            if sealed:
                await sandbox.close_egress()
            else:
                await sandbox.join([None] * count)
            if shared is not None:
                sandbox.shared = shared[0]
                self.shared_users[shared[0]] = self.shared_users.get(shared[0], 0) + 1
            return sandbox
        except BaseException:
            await stack.aclose()
            raise

    async def release(self, chain: _Chain, index: str) -> None:
        """End a Sandbox's step; the job's stores keep what boots after it, and drop what only
        it still read."""
        try:
            await chain.job.end(index)
        finally:
            chain.running.pop(index, None)
            self.lowers.pop(index, None)
        await self._collect(chain)

    async def _collect(self, chain: _Chain) -> None:
        """Drop, from the node that holds it, each layer of a destroyed snapshot that no other
        snapshot keeps and no Sandbox in the job reads: a view's lowers stay as long as its
        Sandbox, a held verifier's included."""
        if not chain.job.running:
            return
        for rank, layers in self.dropping.items():
            used = {layer for each in self.snapshots.values() for layer in each.layers_of(rank)}
            used.update(
                layer for held in self.lowers.values() if rank < len(held) for layer in held[rank]
            )
            if dropped := sorted(layers - used):
                await chain.job.control("drop", *dropped, nodes=(chain.nodes[rank],), timeout=600)
                layers.difference_update(dropped)

    async def write_out(self, chain: _Chain, snapshot: _Snapshot) -> tuple[str, ...]:
        """Write a snapshot to the cluster's shared file system, each node's from that node at
        once, from which a later job loads it, and return where each node's is below the
        cache."""
        name = f"{chain.job.name}-{snapshot.index}"
        archives = tuple(
            _archive(chain.job.name, snapshot.index, rank) for rank in range(len(snapshot.images))
        )
        root = cache(self.config)
        # Keep every rank private until the last export and the record succeed.
        with worker.staged_export(root / SNAPSHOTS / f"{name}.json") as staged:

            async def export(rank: int, image: str) -> None:
                target = staged.parent / Path(archives[rank]).name
                prepared = snapshot.prepared
                linked = (
                    prepared is not None
                    and prepared.prepared_identity == image
                    and images.link_archive(self.config, prepared, target)
                )
                await chain.job.control(
                    "export",
                    "" if linked else image.removeprefix("sha256:"),
                    str(target.relative_to(root)),
                    *sorted(snapshot.layers_of(rank)),
                    nodes=(chain.nodes[rank],),
                    timeout=3600,
                )

            # Every node's at once, each to its end before a failure is raised.
            exported = await asyncio.gather(
                *(export(rank, image) for rank, image in enumerate(snapshot.images)),
                return_exceptions=True,
            )
            if failed := next((each for each in exported if isinstance(each, BaseException)), None):
                raise failed
            record = dict(
                handle=_handle(chain.job, snapshot.index),
                images=list(snapshot.images),
                prepared_identity=snapshot.prepared_identity,
                episode=snapshot.episode_id,
                roles=list(snapshot.roles),
                reason=snapshot.reason,
                volumes=list(snapshot.volumes),
                written=list(snapshot.written),
                shared=snapshot.shared,
            )
            write(staged, json.dumps(record).encode())
        snapshot.archives = archives
        return archives

    async def list_retained(self) -> list[dict[str, object]]:
        records: dict[str, dict[str, object]] = {}
        for path in sorted((cache(self.config) / SNAPSHOTS).glob("*.json")):
            try:
                saved = json.loads(path.read_text())
                if not saved["handle"].startswith(self.name + ":"):
                    continue
                record = _record(
                    saved["handle"], saved["episode"], saved["roles"], saved["images"][0]
                )
            except (OSError, ValueError, KeyError, IndexError):
                # Unreadable, or written by an engine that recorded it otherwise.
                continue
            records[saved["handle"]] = record
        for handle, snapshot in self.snapshots.items():
            records[handle] = _record(
                handle, snapshot.episode_id, snapshot.roles, snapshot.images[0]
            )
        return sorted(records.values(), key=lambda item: str(item["handle"]))

    async def destroy_retained(self, handle: str) -> None:
        name, index = _parse(handle, self.name)
        shared, _ = self._snapshot_state(handle)
        snapshot = self.snapshots.get(handle)
        chain = self.chain
        if snapshot is not None and chain is not None and chain.job.running:
            if name == chain.job.name:
                # Not forced: a Sandbox booted from the snapshot still uses its layers. One
                # an earlier job wrote out stays loaded until the job's stores go.
                await chain.job.control(
                    "rmi", snapshot.index, nodes=chain.nodes[: len(snapshot.images)]
                )
            self.snapshots.pop(handle, None)
            for rank in range(min(len(snapshot.volumes), len(chain.nodes))):
                self.dropping.setdefault(rank, set()).update(snapshot.layers_of(rank))
            await self._collect(chain)
        self.snapshots.pop(handle, None)
        stem = f"{name}-{index}"
        for path in (cache(self.config) / SNAPSHOTS).glob(f"{stem}.*"):
            path.unlink(missing_ok=True)
        await self.release_shared(shared)

    async def close(self) -> None:
        """End the job's allocation: stop its worker, which ends what runs and removes every
        node's store, with each snapshot saved there alone and its shared directory, and
        its directory. A snapshot written out stays below the cache, for the episode's next
        job or the Run that keeps it; the job itself goes on, as Orbit runs in it.
        Idempotent."""
        chain, self.chain = self.chain, None
        if chain is None:
            return
        chain.closed = True
        lost = [snapshot for snapshot in self.snapshots.values() if not snapshot.archives]
        self.snapshots.clear()
        self.lowers.clear()
        self.dropping.clear()
        try:
            await chain.job.close()
        finally:
            for snapshot in lost:
                await self.release_shared(snapshot.shared)


async def _keys(client: GuestClient) -> dict[str, list[str]]:
    """New ssh keys for a Sandbox of several nodes, made on its node 0."""
    code, out, error, _ = await client.exec(
        [guestd.PYTHON["linux"], "-I", "/opt/orbit/guestd/nodes.py", "keys"]
    )
    if code:
        raise ProviderStartError(f"could not make the Sandbox's ssh keys: {error.strip()}")
    return dict(json.loads(out))


def _group_variables(readies: Sequence[StepReady]) -> list[dict[str, str]]:
    """What every command on each node of a Sandbox that spans several gets, below its own
    variables: the nodes, its own number, the nodes' interface for NCCL's and Gloo's sockets
    and, where every node has InfiniBand, NCCL on it alone, so that a fallback to sockets is
    an error rather than a slow job. None for one node."""
    if len(readies) < 2:
        return []
    common = {
        "ORBIT_NODES": ",".join(f"node{rank}" for rank in range(len(readies))),
        "NCCL_SOCKET_IFNAME": worker.GROUP_INTERFACE,
        "GLOO_SOCKET_IFNAME": worker.GROUP_INTERFACE,
    }
    if all(ready.hcas for ready in readies):
        common["NCCL_NET"] = "IB"
    return [common | {"ORBIT_NODE_RANK": str(rank)} for rank in range(len(readies))]


def _seed(archive: str, image: str, layers: dict[str, str] | None = None) -> dict[str, object]:
    """What a node of the job loads as its worker starts: an image's archive below the cache,
    the ID Podman gives the image, and volume layers' archives, by layer."""
    return dict(archive=archive, image=image.removeprefix("sha256:"), layers=layers or {})


def _layer_archives(snapshot: _Snapshot, rank: int) -> dict[str, str]:
    """Where node ``rank`` of a written-out snapshot's volume layers are, below the cache, by
    layer."""
    image = Path(snapshot.archives[rank]).name
    return {
        layer: f"{SNAPSHOTS}/{worker.layer_archive(image, layer)}"
        for layer in sorted(snapshot.layers_of(rank))
    }


def _rooms(resources: Resources, written: Sequence[int]) -> list[int]:
    """What a Sandbox of ``resources`` may write on each of its nodes, in MiB: its
    ``storage_mb``, less what the snapshot it boots from held there, ``written``, in bytes:
    nothing where that holds it all, as on the disk the snapshot filled."""
    rooms = []
    for rank in range(resources.nodes):
        held = -(-(written[rank] if rank < len(written) else 0) >> 20)
        rooms.append(storage.room_mb(resources.storage_mb, held, rank=rank))
    return rooms


def _archive(name: str, index: str, rank: int) -> str:
    """Where node ``rank`` of snapshot ``index`` of the job's allocation ``name`` is written
    out, below the cache."""
    return f"{SNAPSHOTS}/{name}-{index}.{rank}.tar"


def _record(handle: str, episode: str, roles: Sequence[str], image: str) -> dict[str, object]:
    return {
        "provider": handle.partition(":")[0],
        "handle": handle,
        "episode": episode,
        "role": ",".join(roles),
        "image": image,
        "gpus": (),
        "running": False,
        "cleanup_command": f"orbit sandbox destroy {handle}",
    }
