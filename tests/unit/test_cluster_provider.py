"""The cluster Provider, on Slurm: an episode's job sized on the login node, and that job,
inside it, as the one allocation of the episode's Sandboxes."""

import asyncio
import fcntl
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from orbit.core.capability import SandboxNeeds
from orbit.core.config import (
    KubernetesProviderConfig,
    RunConfig,
    SlurmPartition,
    SlurmProviderConfig,
)
from orbit.core.errors import (
    ProviderCapabilityError,
    ProviderCapacityError,
    ProviderStartError,
    SandboxHandOff,
    TaskDefinitionError,
)
from orbit.core.sandbox import (
    SANDBOX_PIDS_LIMIT,
    ImageKind,
    ImageRef,
    PreparedTaskImage,
    ResolvedImage,
    SandboxRequest,
    SandboxRole,
    snapshot_verifier_needs,
    verifiers_needs,
)
from orbit.core.taskspec import (
    ContainerFeature,
    NetworkMode,
    NetworkPolicy,
    OperatingSystem,
    Resources,
)
from orbit.run import image_recipes
from orbit.run.image_recipes import Recipe
from orbit.run.oci import Reference, api, qualified
from orbit.run.providers import ProviderRegistry
from orbit.run.providers.cluster import images, managers, worker
from orbit.run.providers.cluster import job as job_module
from orbit.run.providers.cluster import slurm as slurm_module
from orbit.run.providers.cluster.job import Allocation, CurrentAllocation, JobReady
from orbit.run.providers.cluster.provider import (
    ENGINE_CPUS,
    ENGINE_OVERHEAD_MB,
    JOB_OVERHEAD_MB,
    MIN_LEFT_SEC,
    ClusterProvider,
    EpisodeJob,
    _capacity,
    _Chain,
    _handle,
    _parse,
    _profiles,
    _rooms,
    _Snapshot,
)
from orbit.run.providers.docker import gvisor

pytestmark = pytest.mark.unit

#: Orbit's directory on the cluster by default, below the home.
CACHE = ".cache/orbit/slurm"


def provider(max_nodes=1):
    partitions = [
        dict(name="cpu", max_cpus=64, max_memory_mb=32768),
        dict(
            name="small",
            max_cpus=4,
            max_memory_mb=16384,
            max_gpus=2,
            gpu_model=dict(name="NVIDIA H100 80GB HBM3", memory_mb=81559),
            max_nodes=max_nodes,
        ),
        dict(
            name="large",
            max_cpus=16,
            max_memory_mb=32768,
            max_gpus=1,
            gpu_model=dict(name="NVIDIA B200", memory_mb=183359),
        ),
    ]
    config = RunConfig.model_validate(
        {"sandbox": {"providers": ["slurm"], "slurm": {"partitions": partitions}}}
    )
    return ProviderRegistry(config).get("slurm")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("resources", "served"),
    [
        # A Sandbox leaves the job's Orbit a CPU of its own.
        (Resources(cpus=63), True),
        (Resources(cpus=64), False),
        (Resources(gpus=2, gpu_types=("H100",)), True),
        (Resources(gpus=1, gpu_memory_mb=100000), True),
        (Resources(gpus=2, gpu_memory_mb=100000), False),
        (Resources(cpus=8, gpus=1, gpu_types=("H100",)), False),
        (Resources(gpus=3), False),
        (Resources(storage_mb=1000), True),
        (Resources(container_features=("nested_containers", "raw_sockets")), False),
        (Resources(container_features=("nested_containers", "mount", "fuse")), True),
        (Resources(nodes=2), False),
    ],
)
async def test_selection(resources, served):
    needs = SandboxNeeds(
        kind="container", os="linux", arch="x86_64", network_mode="block", resources=resources
    )
    why = await provider().unserved(needs, user="user", role=SandboxRole.SOLVER)
    assert (not why) is served


def needs(resources, *, verifier=None, saves=0):
    return SandboxNeeds(
        kind="container",
        os="linux",
        arch="x86_64",
        network_mode="block",
        resources=resources,
        snapshot=bool(saves),
        saves=saves,
        verifier=None
        if verifier is None
        else snapshot_verifier_needs(
            ImageKind.CONTAINER, OperatingSystem.LINUX, verifier, NetworkMode.OPEN
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("solver", "verifier", "served"),
    [
        # One job holds the solver and, after it, the verifier booted from its snapshot:
        # each dimension is the larger of the two, beside Orbit's own CPU.
        (Resources(gpus=1, gpu_types=("H100",)), Resources(cpus=3, gpus=2), True),
        (Resources(gpus=1, gpu_types=("H100",)), Resources(cpus=8, gpus=2), False),
        # A solver without GPUs runs on a GPU partition when its verifier needs one.
        (Resources(cpus=2), Resources(gpus=1, gpu_types=("H100",)), True),
        (Resources(cpus=2), Resources(memory_mb=40000), False),
    ],
)
async def test_a_solver_and_its_snapshot_verifier_share_one_partition(solver, verifier, served):
    why = await provider().unserved(
        needs(solver, verifier=verifier, saves=1), user="user", role=SandboxRole.SOLVER
    )
    assert (not why) is served, why


@pytest.mark.asyncio
async def test_any_number_of_snapshots_is_saved_in_a_row_container_engine_or_not():
    """Each writable checkpoint is independent of its predecessors."""
    slurm = provider()
    for feature in (None, "raw_sockets", "nested_containers"):
        resources = Resources(container_features=(feature,) if feature else ())
        saved = needs(resources, saves=2000)
        assert not await slurm.unserved(saved, user="user", role=SandboxRole.SOLVER)


def test_a_job_is_sized_for_every_verifier_it_may_hold_in_turn():
    """The snapshot verifier, a validation round's, and the separate one: each dimension is
    the largest."""
    verifiers = verifiers_needs(
        ImageKind.CONTAINER,
        OperatingSystem.LINUX,
        (
            (Resources(cpus=3, memory_mb=1024), NetworkMode.OPEN),
            (Resources(cpus=1, memory_mb=6144), NetworkMode.OPEN),
        ),
    )
    solver = needs(Resources(cpus=2, memory_mb=2048)).model_copy(update={"verifier": verifiers})
    assert _capacity(solver) == (3, 6144, 0, 1)
    assert _capacity(solver, (Resources(cpus=1, memory_mb=1024, gpus=1, nodes=2),)) == (
        3,
        6144,
        1,
        2,
    )


def test_a_cluster_mounts_volumes_and_its_runtime_leaves_each_root_its_own_overlay():
    """Its volumes are on each node's disk, beside the root, which gVisor's own overlay holds
    there, so the runtime's registered --overlay2=none goes."""
    config = SlurmProviderConfig(partitions=[dict(name="cpu", max_cpus=8, max_memory_mb=8192)])
    assert all(profile.volumes for profile in _profiles(config.partitions[0], config))
    for features in ((), ("raw_sockets",), ("nested_containers",)):
        _, args = gvisor.podman_runtime(features)
        assert not [arg for arg in args if "overlay2" in arg], args
        assert "--runtime-flag=allow-suid" in args


def test_only_a_ptq_disk_can_bound_a_nested_engine_in_a_pod(tmp_path):
    config = KubernetesProviderConfig(
        namespace="orbit",
        shared_claim="shared",
        shared_fs_dir=str(tmp_path),
        partitions=[dict(name="cpu", max_cpus=8, max_memory_mb=8192)],
    )
    for deviceless in (False, True):
        config.deviceless = deviceless
        profiles = _profiles(config.partitions[0], config)
        features = set().union(*(profile.container_features for profile in profiles))
        assert ContainerFeature.RAW_SOCKETS in features
        assert (ContainerFeature.NESTED_CONTAINERS in features) is not config.deviceless
        assert all(profile.volumes is not deviceless for profile in profiles)


def test_each_node_may_write_its_storage_less_what_its_snapshot_holds_there():
    resources = Resources(storage_mb=4096, nodes=2)
    assert _rooms(resources, ()) == [4096, 4096]
    # Rounded up to the MiB, node by node.
    assert _rooms(resources, [100 << 20, (1 << 20) + 1]) == [3996, 4094]
    assert _rooms(resources, [0, 4096 << 20]) == [4096, 0]
    with pytest.raises(ProviderStartError, match="node 1 requires 5000 MiB"):
        _rooms(resources, [0, 5000 << 20])


def test_the_largest_sandbox_a_profile_declares_fits_its_partition_beside_orbit():
    for part in provider().config.partitions:
        for profile in _profiles(part, provider().config):
            assert profile.max_memory_mb is not None
            held = JOB_OVERHEAD_MB + ENGINE_OVERHEAD_MB
            assert profile.max_memory_mb + held <= part.max_memory_mb
            assert profile.max_memory_mb + 1 + held > part.max_memory_mb
            assert profile.max_cpus == part.max_cpus - ENGINE_CPUS


def test_an_episodes_job_holds_its_largest_sandbox_the_worker_and_orbit():
    slurm = provider()
    solver = needs(Resources(cpus=2, memory_mb=2048, storage_mb=8192))
    assert slurm.episode_job(solver) == EpisodeJob(
        partition=slurm.config.partitions[0],
        cpus=2 + ENGINE_CPUS,
        memory_mb=2048 + JOB_OVERHEAD_MB + ENGINE_OVERHEAD_MB,
        gpus=0,
        nodes=1,
        storage_mb=0,
    )
    # A separate verifier of a GPU makes it a job of a GPU queue, sized for both, and for
    # each dimension of every separate verifier, one at a time.
    separate = (
        Resources(cpus=3, memory_mb=1024, gpus=1),
        Resources(cpus=1, memory_mb=4096, gpus=0),
    )
    verified = slurm.episode_job(solver, separate)
    assert verified is not None and verified.partition.name == "small"
    assert (verified.cpus, verified.gpus) == (3 + ENGINE_CPUS, 1)
    assert verified.memory_mb == 4096 + JOB_OVERHEAD_MB + ENGINE_OVERHEAD_MB
    assert slurm.episode_job(needs(Resources(cpus=64))) is None


async def test_only_a_job_that_asks_for_disk_needs_its_images_sizes(tmp_path, monkeypatch):
    """Slurm asks for no disk, so an image whose record, made before its size was recorded,
    lacks it serves as it is; a Kubernetes Job asks for its images and its Sandboxes' disks,
    so that image is prepared again, with its size."""
    monkeypatch.setenv("HOME", str(tmp_path))
    sizes = iter((None, 3 << 30))

    async def run_job(config, recipe):
        (tmp_path / CACHE / images.archive(recipe.key)).write_bytes(b"image")
        record = {"image": OTHER, "base": PREPARED, "repo_digests": []}
        size = next(sizes)
        return record if size is None else record | {"size": size}

    monkeypatch.setattr(images, "_prepare", run_job)
    recipe = Recipe(key=PREPARED, source="external-ref", reference="ghcr.io/a/b@sha256:" + "4" * 64)
    slurm = provider()
    old, _ = await images.prepare(slurm.config, recipe)
    solver = needs(Resources(cpus=2, memory_mb=2048, storage_mb=4096))
    assert slurm.episode_job(solver, (), [old]).storage_mb == 0
    assert (await images.prepare(slurm.config, recipe))[1]
    kubernetes = ClusterProvider(
        KubernetesProviderConfig(
            namespace="orbit",
            shared_claim="orbit-shared",
            shared_fs_dir=str(tmp_path / CACHE),
            partitions=(dict(name="cpu", max_cpus=64, max_memory_mb=32768),),
        )
    )
    again, reused = await images.prepare(kubernetes.config, recipe)
    assert not reused
    held = kubernetes.episode_job(solver, (Resources(storage_mb=1024),), [again, again])
    assert held.storage_mb == 13517  # (4096 + 1024 + 2 * 3072) plus 20%.


@pytest.mark.parametrize("deviceless, copies", [(True, 1), (False, 2)])
@pytest.mark.parametrize("saves, peak", [(1, 1), (2, 2), (2000, 2)])
def test_kubernetes_schedules_overlapping_saves_without_changing_the_quota(
    tmp_path, deviceless, copies, saves, peak
):
    cluster = ClusterProvider(
        KubernetesProviderConfig(
            namespace="orbit",
            shared_claim="orbit-shared",
            shared_fs_dir=str(tmp_path / CACHE),
            partitions=(dict(name="cpu", max_cpus=64, max_memory_mb=32768),),
            deviceless=deviceless,
        )
    )
    solver = needs(Resources(storage_mb=10000), saves=saves)
    assert cluster.episode_job(solver).storage_mb == (1 + peak * copies) * 12000
    assert solver.resources.storage_mb == 10000


@pytest.mark.asyncio
async def test_a_job_without_gpus_takes_a_partition_without_them_where_the_cluster_has_one():
    """A CPU-only episode's job goes to a partition without GPUs where the cluster has one,
    and to a GPU partition only on a cluster of those alone; a verifier is no job's own, and
    runs in its solver's whatever partition it would take alone."""
    full = provider()
    cpu_only = needs(Resources(cpus=2))
    placed = full.episode_job(cpu_only)
    assert placed is not None and placed.partition.name == "cpu"
    gpu_only = ClusterProvider(
        full.config.model_copy(update={"partitions": full.config.partitions[1:]})
    )
    assert gpu_only.refusals(cpu_only, user="user", role=SandboxRole.VERIFIER) == ()
    assert gpu_only.refusals(cpu_only, user="user", role=SandboxRole.SOLVER) == ()
    placed = gpu_only.episode_job(cpu_only)
    assert placed is not None and placed.partition.name == "small" and placed.gpus == 0


PREPARED, OTHER, SAVED = ("sha256:" + digit * 64 for digit in "123")


def current(nodes=1, *, cpus=8, memory_mb=65536, gpus=2, deadline=None, partition="small"):
    return CurrentAllocation(
        job_id="77",
        nodes=tuple(f"n{rank}" for rank in range(nodes)),
        cpus=cpus,
        memory_mb=memory_mb,
        gpus=gpus,
        deadline=deadline,
        partition=partition,
    )


def in_job(max_nodes=1, **job):
    """The Provider in an episode's job of the cluster ``provider`` configures."""
    return ClusterProvider(provider(max_nodes=max_nodes).config, current(max_nodes, **job))


def chain(cpus=4, memory_mb=8192, gpus=2, nodes=1, *, held_by=None):
    """The job's allocation, its worker running, for its Sandboxes' ``cpus``, ``memory_mb``
    and ``gpus`` on each of its ``nodes``; ``held_by`` a Provider in the job, which holds
    it."""
    job = slurm_module.SlurmAllocation(provider(max_nodes=nodes).config, current(nodes))
    job._worker = SimpleNamespace(returncode=None)
    held = _Chain(
        job=job,
        ready=JobReady(runtime="runsc", node=job.nodes[0], nodes=job.nodes),
        seeds=(SAVED,) * nodes,
        cpus=cpus,
        memory_mb=memory_mb,
        gpus=gpus,
    )
    if held_by is not None:
        held_by.chain = held
    return held


def test_the_job_starts_sandboxes_while_they_fit_beside_what_runs():
    held = chain(memory_mb=2 * 2048)
    first = held.reserve(Resources(cpus=2, memory_mb=2048, gpus=1))
    second = held.reserve(Resources(cpus=2, memory_mb=2048, gpus=1))
    assert (first, second) == ("1", "2")
    assert held.reserve(Resources(cpus=1, memory_mb=512)) is None
    held.running.pop(first)
    assert held.reserve(Resources(cpus=2, memory_mb=2048, gpus=2)) is None
    assert held.reserve(Resources(cpus=2, memory_mb=2048, gpus=1)) == "3"


def test_a_snapshot_handle_names_its_allocation_and_sandbox():
    held = chain()
    assert _parse(_handle(held.job, "3")) == (held.job.name, "3")
    for wrong in ("slurm:orbit-1", "slurm:x/1", "slurm:orbit-1/x", "docker:orbit-1/1"):
        with pytest.raises(ProviderCapabilityError):
            _parse(wrong)


def _image(identity=PREPARED, ref="images/solver.tar.gz"):
    return PreparedTaskImage(
        kind=ImageKind.CONTAINER,
        source="external-ref",
        input_identity=PREPARED,
        runtime_ref=ref,
        resolved_reference="ref",
        prepared_identity=identity,
    )


#: A snapshot node's volumes: a candidate's stack of two layers over its image's, a VOLUME's
#: of one, and an engine's storage, kept whole.
VOLUMES = {
    "/out": {"kind": "candidate", "layers": ["x.1.0.0", "x.0.0.0"], "fill": True},
    "/srv/vol": {"kind": "volume", "layers": ["x.1.0.2"], "fill": False},
    "/var/lib/docker": {"kind": "engine", "layers": ["x.1.0.1"], "fill": False},
}


def _saved(slurm, held, *, index="1", written=(), volumes=()):
    """A snapshot the job saved, which its stores hold."""
    snapshot = _Snapshot(
        index=index,
        images=(SAVED,),
        prepared_identity=PREPARED,
        episode_id="e",
        roles=("solver",),
        reason="r",
        volumes=volumes,
        written=written,
    )
    handle = _handle(held.job, index)
    slurm.snapshots[handle] = snapshot
    return handle, snapshot


def _snapshot_request(handle, **update):
    update.setdefault("resources", Resources(cpus=2, memory_mb=4096, gpus=1))
    return SandboxRequest(
        episode_id="e",
        prepared_image=_image(),
        snapshot=handle,
        network=NetworkPolicy(mode=NetworkMode.BLOCK),
        **update,
    )


@pytest.mark.asyncio
async def test_a_snapshot_boots_in_the_job_from_its_store_while_it_has_room(monkeypatch):
    slurm = in_job()
    held = chain(cpus=2, memory_mb=4096, gpus=1, held_by=slurm)
    handle, _ = _saved(slurm, held)
    booted, index, resolved, seed, stacks = await slurm._boot(
        _snapshot_request(handle), MIN_LEFT_SEC
    )
    assert (booted, index, resolved.observed_identity, seed) == (held, "1", SAVED, [SAVED])
    # A snapshot that kept no volumes gives a Sandbox none of its own either.
    assert stacks == [{}]
    # Beside what runs, nothing fits: a wait for room, never another allocation.
    with pytest.raises(ProviderCapacityError, match="other Sandboxes"):
        await slurm._boot(_snapshot_request(handle), MIN_LEFT_SEC)
    held.running.clear()
    # One the job never holds is refused.
    with pytest.raises(ProviderCapabilityError, match="too few"):
        await slurm._boot(_snapshot_request(handle, resources=Resources(cpus=8)), 300)
    with pytest.raises(ProviderCapabilityError, match="prepared solver image"):
        await slurm._boot(
            _snapshot_request(handle).model_copy(update={"prepared_image": _image(OTHER)}),
            MIN_LEFT_SEC,
        )
    assert not held.running


@pytest.mark.asyncio
async def test_a_separate_verifier_views_a_snapshots_candidates_and_keeps_their_layers(
    monkeypatch,
):
    """A Sandbox of another image mounts views of the snapshot's candidates over the
    snapshot's image, never of its VOLUMEs or engine's storage, which are its own image's; the
    layers it reads stay while it runs, however soon the snapshot goes, and go once it does."""
    slurm = in_job()
    held = chain(cpus=4, memory_mb=2 * 4096, gpus=2, held_by=slurm)
    handle, _ = _saved(slurm, held, volumes=(VOLUMES,))
    started, ran = [], []

    async def start(chain, index, request, resolved, loaded, stacks, **given):
        started.append((stacks, given["fills"]))
        return SimpleNamespace()

    async def control(job, *args, nodes, timeout=60):
        ran.append((args, tuple(nodes)))

    monkeypatch.setattr(slurm, "_start", start)
    monkeypatch.setattr(Allocation, "control", control)
    monkeypatch.setattr(Allocation, "end", lambda job, index: asyncio.sleep(0))
    monkeypatch.setattr(images, "recorded", lambda config, image: {"user": "user"})
    held.seeds = (OTHER,)
    viewer = _snapshot_request(None, resources=Resources(cpus=2, memory_mb=4096, gpus=1))
    await slurm.create(
        viewer.model_copy(update={"prepared_image": _image(OTHER), "volumes_from": handle})
    )
    assert started == [([{"/out": VOLUMES["/out"]}], [SAVED.removeprefix("sha256:")])]
    assert slurm.lowers["1"] == ({"x.1.0.0", "x.0.0.0"},)
    await slurm.destroy_retained(handle)
    assert ran == [(("rmi", "1"), ("n0",)), (("drop", "x.1.0.1", "x.1.0.2"), ("n0",))]
    ran.clear()
    await slurm.release(held, "1")
    assert ran == [(("drop", "x.0.0.0", "x.1.0.0"), ("n0",))] and not slurm.lowers


@pytest.mark.asyncio
async def test_a_snapshot_the_job_would_not_last_is_written_out_and_handed_off(monkeypatch):
    """The only hand-off: the job's own snapshot, which the episode's next job boots from."""
    slurm = in_job()
    held = chain(cpus=2, memory_mb=4096, gpus=1, held_by=slurm)
    held.deadline = datetime.now(UTC) + timedelta(seconds=600)
    handle, snapshot = _saved(slurm, held)
    written = []

    async def write_out(chain, saved):
        written.append(saved)
        saved.archives = ("snapshots/out.0.tar",)
        return saved.archives

    monkeypatch.setattr(slurm, "write_out", write_out)
    booted, *_ = await slurm._boot(_snapshot_request(handle, duration_sec=500), 500)
    assert booted is held and not written
    held.running.clear()
    with pytest.raises(SandboxHandOff) as handed:
        await slurm._boot(_snapshot_request(handle, duration_sec=900), 900)
    assert handed.value.handle == handle and written == [snapshot]
    # It stays the job's, written out once, and nothing was reserved for it.
    assert slurm.snapshots[handle] is snapshot and not held.running and not held.closed
    with pytest.raises(SandboxHandOff):
        await slurm._boot(_snapshot_request(handle, duration_sec=900), 900)
    assert written == [snapshot]


@pytest.mark.asyncio
async def test_a_fresh_sandbox_the_job_would_not_last_is_refused(monkeypatch):
    slurm = in_job()
    held = chain(cpus=2, memory_mb=4096, gpus=1, held_by=slurm)
    held.deadline = datetime.now(UTC) + timedelta(seconds=60)
    monkeypatch.setattr(images, "recorded", lambda config, image: {"user": "user"})
    request = _snapshot_request(None)
    with pytest.raises(ProviderCapabilityError, match="deadline leaves"):
        await slurm.create(request)
    assert not held.running


@pytest.mark.asyncio
async def test_the_job_holds_for_its_sandboxes_what_its_worker_and_orbit_leave(monkeypatch):
    """Each node seeded, those past the first Sandbox's with its image alone, by the gVisor
    build this engine runs, until the job's own deadline."""
    deadline = datetime.now(UTC) + timedelta(hours=1)
    slurm = in_job(max_nodes=2, cpus=8, memory_mb=65536, gpus=2, deadline=deadline)
    staged = []

    async def open_(job, spec):
        staged.append(spec)
        return JobReady(runtime="runsc", node="n0", nodes=("n0", "n1"))

    monkeypatch.setattr(Allocation, "open", open_)
    seed = dict(archive="snapshots/s.0.tar", image="a" * 64, layers={"L": "snapshots/s.0.L.tar"})
    held = await slurm._open([seed])
    assert (held.cpus, held.memory_mb, held.gpus) == (
        8 - ENGINE_CPUS,
        65536 - JOB_OVERHEAD_MB - ENGINE_OVERHEAD_MB,
        2,
    )
    assert held.deadline == deadline and held.seeds == (A, A) and held.job.id == "77"
    (spec,) = staged
    assert spec["seeds"] == [seed, {**seed, "layers": {}}] and spec["gpus"] == 2
    assert (spec["version"], spec["build"]) == (gvisor.VERSION, gvisor.BUILD_ID)
    closed = []

    async def wrong(job, spec):
        return JobReady(runtime="runsc", node="n0", nodes=("n0", "n9"))

    async def close(job):
        closed.append(job)

    monkeypatch.setattr(Allocation, "open", wrong)
    monkeypatch.setattr(Allocation, "close", close)
    with pytest.raises(ProviderStartError, match="found the nodes"):
        await slurm._open([seed])
    assert len(closed) == 1


@pytest.mark.asyncio
async def test_the_login_node_starts_no_sandbox():
    with pytest.raises(ProviderCapabilityError, match="episode jobs"):
        await provider().create(_snapshot_request(None))


@pytest.mark.asyncio
async def test_every_sandbox_of_the_episode_shares_the_one_job_its_first_opened(monkeypatch):
    """The first Sandbox opens the job's allocation with its image; a later one of another
    image loads that image into it."""
    slurm = in_job()
    opened, ran, started = [], [], []

    async def open_(seeds):
        opened.append(list(seeds))
        return chain(cpus=4, memory_mb=2 * 4096, gpus=2)

    async def control(job, *args, nodes, timeout=60):
        ran.append((args, tuple(nodes)))

    async def start(chain, index, request, resolved, loaded, engines, **_):
        started.append((chain, index, loaded))
        return SimpleNamespace()

    monkeypatch.setattr(slurm, "_open", open_)
    monkeypatch.setattr(slurm, "_start", start)
    monkeypatch.setattr(Allocation, "control", control)
    monkeypatch.setattr(images, "recorded", lambda config, image: {"user": "user"})
    fresh = _snapshot_request(None, resources=Resources(cpus=2, memory_mb=4096, gpus=1))
    await slurm.create(fresh.model_copy(update={"prepared_image": _image(SAVED)}))
    await slurm.create(fresh.model_copy(update={"prepared_image": _image(OTHER, "images/v")}))
    assert len(opened) == 1
    assert opened[0] == [dict(archive="images/solver.tar.gz", image="3" * 64, layers={})]
    (first, one, loaded_first), (second, two, loaded_second) = started
    assert first is second is slurm.chain and (one, two) == ("1", "2")
    assert (loaded_first, loaded_second) == ([SAVED], [OTHER])
    assert ran == [(("load", "images/v", "2" * 64), ("n0",))]


def _written_out(tmp_path, name="orbit-old", index="2", **record):
    files = tmp_path / CACHE / "snapshots"
    files.mkdir(parents=True, exist_ok=True)
    record = (
        dict(
            handle=f"slurm:{name}/{index}",
            images=[A],
            prepared_identity=PREPARED,
            episode="e",
            roles=["solver"],
            reason="moved",
            volumes=[{"/var/lib/docker": {"kind": "engine", "layers": ["o.2.0"], "fill": False}}],
            written=[5],
            shared=None,
        )
        | record
    )
    (files / f"{name}-{index}.json").write_text(json.dumps(record))
    return record["handle"]


@pytest.mark.asyncio
async def test_a_new_job_boots_from_a_snapshot_an_earlier_one_wrote_out(tmp_path, monkeypatch):
    """The episode's next job, a Provider of its own: its first Sandbox opens the job with
    the snapshot's image and volume layers, which its stores then hold, and gets the
    snapshot's stacks; once the job runs, one is loaded into it, image and layers alike."""
    monkeypatch.setenv("HOME", str(tmp_path))
    handle = _written_out(tmp_path)
    slurm = in_job()
    opened = []

    async def open_(seeds):
        opened.append(list(seeds))
        return chain(cpus=2, memory_mb=4096, gpus=1)

    monkeypatch.setattr(slurm, "_open", open_)
    booted, _, resolved, loaded, stacks = await slurm._boot(_snapshot_request(handle), MIN_LEFT_SEC)
    layers = {"o.2.0": "snapshots/orbit-old-2.0.o.2.0.tar"}
    assert opened == [[dict(archive="snapshots/orbit-old-2.0.tar", image="a" * 64, layers=layers)]]
    assert booted is slurm.chain and loaded == [A] and resolved.observed_identity == A
    assert stacks == [{"/var/lib/docker": {"kind": "engine", "layers": ["o.2.0"], "fill": False}}]
    assert slurm.snapshots[handle].archives
    assert slurm._snapshot_state(handle) == (None, (5,))
    # Again: from the job's stores, with nothing loaded.
    booted.running.clear()
    await slurm._boot(_snapshot_request(handle), MIN_LEFT_SEC)
    assert len(opened) == 1

    # Into a job a Sandbox of the prepared image opened.
    other = in_job()
    held = chain(cpus=2, memory_mb=4096, gpus=1, held_by=other)
    ran = []

    async def control(job, *args, nodes, timeout=60):
        ran.append((args, tuple(nodes)))

    monkeypatch.setattr(Allocation, "control", control)
    booted, *_ = await other._boot(_snapshot_request(handle), MIN_LEFT_SEC)
    assert booted is held and handle in other.snapshots
    assert ran == [
        (
            ("load", "snapshots/orbit-old-2.0.tar", "a" * 64, "o.2.0", layers["o.2.0"]),
            ("n0",),
        )
    ]
    # Written out by an earlier job, it would not last a later one either: no hand-off.
    held.running.clear()
    held.deadline = datetime.now(UTC) + timedelta(seconds=60)
    with pytest.raises(ProviderCapabilityError, match="deadline leaves"):
        await other._boot(_snapshot_request(handle), MIN_LEFT_SEC)


def _held_from_record(slurm, handle):
    name, index = _parse(handle)
    slurm.snapshots[handle] = slurm._written_out(handle, name, index)


@pytest.mark.asyncio
async def test_a_snapshot_is_destroyed_with_its_store_layers_and_files(tmp_path, monkeypatch):
    """Its image untagged and its volume layers dropped from the job's stores, where no other
    snapshot keeps them, and its files below the cache removed; a login node removes the
    files."""
    monkeypatch.setenv("HOME", str(tmp_path))
    slurm = in_job()
    held = chain(held_by=slurm)
    handle, _ = _saved(slurm, held, volumes=(VOLUMES,))
    # A later snapshot's view stacks the first one's candidate layer.
    later = {
        "/out": {"kind": "candidate", "layers": ["x.2.0.0", "x.1.0.0", "x.0.0.0"], "fill": True}
    }
    _saved(slurm, held, index="2", volumes=(later,))
    files = tmp_path / CACHE / "snapshots"
    files.mkdir(parents=True)
    for name in ("0.tar", "json", "0.x.1.0.1.tar"):
        (files / f"{held.job.name}-1.{name}").write_text("")
    (files / f"{held.job.name}-10.json").write_text("{}")
    ran = []

    async def control(job, *args, nodes, timeout=60):
        ran.append((args, tuple(nodes)))

    monkeypatch.setattr(Allocation, "control", control)
    await slurm.destroy_retained(handle)
    assert ran == [(("rmi", "1"), ("n0",)), (("drop", "x.1.0.1", "x.1.0.2"), ("n0",))]
    assert [path.name for path in files.iterdir()] == [f"{held.job.name}-10.json"]
    assert handle not in slurm.snapshots
    # One an earlier job wrote out is no tag of this job's.
    imported = _written_out(tmp_path)
    _held_from_record(slurm, imported)
    ran.clear()
    await slurm.destroy_retained(imported)
    assert ran == [(("drop", "o.2.0"), ("n0",))]
    assert not list(files.glob("orbit-old-2.*"))
    # From the login node, the files alone.
    login = provider()
    leftover = _written_out(tmp_path, index="3")
    await login.destroy_retained(leftover)
    assert not list(files.glob("orbit-old-3.*"))


@pytest.mark.asyncio
async def test_a_sandbox_whose_guest_went_is_explained_by_the_oom_kill_it_counted(tmp_path):
    from orbit.core.errors import GuestUnreachableError, MemoryExhaustedError

    class Watcher:
        async def settled(self, seconds):
            return None

        def oom_killed(self):
            return "1 OOM kill in the Sentry"

    held = chain()
    transport = job_module.JobTransport(
        [],
        job_module.SandboxSteps(held.job, "1", "n0"),
        job_module.StepReady(image="i", devices=(), step="0", node="n0"),
        [Watcher()],
    )
    explained = await transport.explain(GuestUnreachableError("guest went away"))
    assert isinstance(explained, MemoryExhaustedError) and "OOM kill" in str(explained)


@pytest.mark.asyncio
async def test_a_job_whose_worker_ended_starts_nothing_more(monkeypatch):
    """Its stores went with it, and every snapshot they held."""
    slurm = in_job()
    held = chain(held_by=slurm)
    held.job._worker = SimpleNamespace(returncode=1)
    with pytest.raises(ProviderStartError, match="worker ended"):
        await slurm.create(_snapshot_request(_saved(slurm, held)[0]))


def test_recovery_waits_for_a_killed_steps_disk_helper(tmp_path, monkeypatch):
    """A step's foreground command keeps its lock where it is killed itself while a process
    it started still changes the store, as Podman's in its namespace does."""
    disk = tmp_path / worker.DISKS / "1.0"
    sibling = tmp_path / worker.DISKS / "2.0"
    sibling.mkdir(parents=True)
    lock = str(worker.step_lock(str(tmp_path), "1"))
    started, finish = tmp_path / "started", tmp_path / "finish"
    lay = (
        f"(touch {started}; while [ ! -e {finish} ]; do sleep 0.05; done; "
        f"mkdir {disk}; echo partial > {disk}/data) & wait"
    )
    command = [sys.executable, "-I", worker.__file__, "step-command", lock]
    laying = subprocess.Popen([*command, "sh", "-c", lay])
    deadline = time.monotonic() + 10
    while not started.exists():
        assert time.monotonic() < deadline and laying.poll() is None
        time.sleep(0.05)
    laying.kill()
    laying.wait()
    removed, detached = [], []

    def unshare(command, mode, directory, name):
        assert mode == "unlay"
        worker.unlay(directory, name)

    monkeypatch.setattr(worker, "podman", lambda directory: ["podman"])
    monkeypatch.setattr(
        worker, "remove_container", lambda command, name, **kwargs: removed.append(name)
    )
    monkeypatch.setattr(worker, "in_namespace", unshare)
    monkeypatch.setattr(worker, "unmount_below", detached.append)
    with ThreadPoolExecutor(1) as pool:
        removal = pool.submit(worker.remove_step, str(tmp_path), "1")
        time.sleep(0.5)
        assert not removal.done() and not removed
        finish.touch()
        removal.result(timeout=10)
    assert removed == ["sandbox-1"]
    assert detached == [disk] and not disk.exists() and sibling.exists()
    late = subprocess.run([*command, "touch", str(tmp_path / "late")], check=False)
    assert late.returncode and not (tmp_path / "late").exists()


@pytest.mark.parametrize("status", [0, 1])
@pytest.mark.parametrize("job_cgroup", [True, False])
def test_job_step_release_depends_on_cleanup_and_the_store_is_always_released(
    tmp_path, monkeypatch, status, job_cgroup
):
    monkeypatch.chdir(tmp_path)
    box = tmp_path / worker.SANDBOXES / "1"
    box.mkdir(parents=True)
    (box / "request.json").write_text("{}")
    Path("allocation.json").write_text('{"gpus": 0}')
    Path("memory.events").write_text("oom_kill 0")
    if not job_cgroup:
        # A deviceless step's link can outlive even a private step cgroup.
        worker.step_lock(str(tmp_path), "1").touch()
    step = SimpleNamespace(
        poll=lambda: -9, returncode=-9, terminate=lambda: None, wait=lambda **kw: -9
    )
    released = []

    cleared = Event()

    def end(index, counters):
        assert cleared.is_set()
        released.append("step")
        Path("stop").write_text("1")

    allocation = SimpleNamespace(
        launch=lambda *a: step, end=end, group=tmp_path, close=lambda: released.append("allocation")
    )
    monkeypatch.setattr(
        worker,
        "delegated",
        SimpleNamespace(
            node="node",
            gpu_count=0,
            allocation=allocation,
            sandboxes_in_job_cgroup=job_cgroup,
            open=lambda gpus: None,
            runtime_available=lambda cmd: None,
        ),
    )
    monkeypatch.setattr(worker, "store", lambda spec: (str(tmp_path), ["podman"], tmp_path))
    monkeypatch.setattr(worker, "hold_namespace", lambda *a: None)
    monkeypatch.setattr(worker, "set_up", lambda *a: "runsc")

    def removal(argv, **kwargs):
        assert argv[-3:] == ["remove-step", str(tmp_path), "1"]
        pending = iter([None])

        def poll():
            result = next(pending, status)
            if result is not None:
                cleared.set()
            return result

        return SimpleNamespace(poll=poll)

    monkeypatch.setattr(worker.subprocess, "Popen", removal)
    monkeypatch.setattr(worker.time, "sleep", lambda delay: None)
    monkeypatch.setattr(worker, "clean", lambda *a: released.append("store"))
    if status:
        with pytest.raises(RuntimeError, match="could not clean up Sandbox 1"):
            worker.supervise()
        assert released == ["store", "allocation"]
        assert not (box / "done").exists()
    else:
        worker.supervise()
        assert released == ["step", "store", "allocation"]
        assert (box / "done").read_text() == "-9"


def test_job_cleanup_requires_a_definitive_container_lookup(monkeypatch):
    monkeypatch.setattr(
        subprocess, "run", lambda argv, **kwargs: subprocess.CompletedProcess(argv, 125)
    )
    detached = []
    monkeypatch.setattr(worker, "in_namespace", lambda *args: detached.append(args[-1]))
    with pytest.raises(RuntimeError, match="could not remove"):
        worker.remove(["podman"], "/store", "sandbox", "disk", check_lookup=True)
    assert not detached
    worker.remove(["podman"], "/store", "sandbox", "disk")
    assert detached == ["disk"]


def test_a_job_removes_only_the_stores_of_jobs_that_ended(tmp_path, monkeypatch):
    running = {"7"}
    for name, job in (("ours", "5"), ("running", "7"), ("ended", "9"), ("unmarked", None)):
        store = tmp_path / f"{worker.STORE_PREFIX}{name}"
        store.mkdir()
        if job is not None:
            (store / worker.OWNER).write_text(job)
    (tmp_path / "unrelated").mkdir()

    def squeue(argv, **_):
        listed = "RUNNING" if argv[3] in running else ""
        return subprocess.CompletedProcess(argv, 0 if listed else 1, stdout=listed, stderr="")

    monkeypatch.setenv("SLURM_JOB_ID", "5")
    monkeypatch.setattr(worker.subprocess, "run", squeue)
    assert worker.stale_stores(tmp_path) == [tmp_path / f"{worker.STORE_PREFIX}ended"]


def test_a_stores_runtime_state_stays_in_it_by_a_short_name_made_again_when_gone(
    tmp_path, monkeypatch
):
    store = tmp_path / "store"
    (store / "run").mkdir(parents=True)
    (store / "run" / "storage.lock").touch()
    # Podman's database records the runroot it was given and compares it through links: a
    # store an earlier Orbit made, whose database names its run, keeps it.
    link = Path(worker.runroot(str(store)))
    assert link.resolve() == store / "run" and (link / "storage.lock").exists()
    link.unlink()
    assert Path(worker.runroot(str(store))).resolve() == store / "run"
    # What a Podman command made at its name while the link was gone gives way to it.
    link.unlink()
    (link / "overlay-layers").mkdir(parents=True)
    assert Path(worker.runroot(str(store))).resolve() == store / "run"
    uid = os.getuid()
    with monkeypatch.context() as other:
        other.setattr(worker.os, "getuid", lambda: uid + 1)
        with pytest.raises(RuntimeError, match="belongs to another account"):
            worker.runroot(str(store))
        worker.forget_runroot(str(store))
        assert link.is_symlink()
    worker.forget_runroot(str(store))
    assert not os.path.lexists(link)


@pytest.mark.parametrize(
    ("membership", "version"),
    [
        ("0::/slurm/job_4/step_1", "6.2.1"),
        ("4:memory:/slurm/uid_1000/job_4/step_1", "5.8.11"),
        ("0::/user.slice\n4:memory:/slurm/uid_1000/job_4/step_1", "5.8.11"),
    ],
)
def test_slurm_workers_choose_podman_on_the_compute_node(
    tmp_path, monkeypatch, membership, version
):
    config = SlurmProviderConfig(shared_fs_dir=str(tmp_path))
    job = tmp_path / "job"
    job_module.stage(config, job, name="recipe.json")
    original = Path.read_text
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda path: membership if path == Path("/proc/self/cgroup") else original(path),
    )
    env = os.environ.copy()
    monkeypatch.setattr(worker.os, "environ", env)
    worker.configure_podman(job)
    program = Path(worker.podman_program())
    assert (
        program == tmp_path / "podman" / version / "x86_64/podman-linux-amd64/usr/local/bin/podman"
    )
    assert str(program.parent) in Path(env["CONTAINERS_CONF"]).read_text()
    if version.startswith("5."):
        home = Path(env["ORBIT_PODMAN_HOME"])
        assert (home / ".config/containers/policy.json").is_file()
        assert f"HOME={home}" in worker.podman(str(job))
    else:
        assert "ORBIT_PODMAN_HOME" not in env
    site = tmp_path / "site"
    job_module.stage(config.model_copy(update={"podman": "/opt/site/podman"}), site, name="spec")
    worker.configure_podman(site)
    assert worker.podman_program() == "/opt/site/podman"
    assert "ORBIT_PODMAN_HOME" not in env


def test_slurm_v2_uses_the_nearest_limited_parent(tmp_path, monkeypatch):
    step = tmp_path / "job_4/step_1"
    task = step / "user/task_0"
    task.mkdir(parents=True)
    (task / "memory.max").write_text("max")
    (step / "memory.max").write_text("1073741824")
    (step / "memory.events").write_text("oom_kill 0")
    monkeypatch.setattr(worker, "memory_group", lambda: (task, False))
    assert worker.limit_cgroup() == (step, False)
    assert worker.memory_events(step) == "oom_kill 0"


def test_slurm_v1_rejects_a_job_limit_without_a_step(tmp_path, monkeypatch):
    monkeypatch.setenv("SLURM_JOB_ID", "4")
    monkeypatch.setenv("SLURM_STEP_ID", "1")
    monkeypatch.setattr(worker, "memory_group", lambda: (tmp_path / "job_4", True))
    with pytest.raises(RuntimeError, match="private"):
        worker.limit_cgroup()
    monkeypatch.setattr(worker, "memory_group", lambda pid: (tmp_path, True))
    with pytest.raises(RuntimeError, match="job_4"):
        worker.job_cgroup()


@pytest.mark.parametrize("nested", [False, True])
def test_slurm_v1_keeps_the_live_step_counters_and_rejects_weaker_limits(
    tmp_path, monkeypatch, nested
):
    monkeypatch.setattr(worker, "CGROUP_ROOT", tmp_path)
    step = tmp_path / "memory/slurm_node/uid_1000/job_4/step_1"
    task = step / "task_0" if nested else step
    task.mkdir(parents=True)
    if nested:
        (task / "memory.limit_in_bytes").write_text("9223372036854771712")
        (step / "memory.use_hierarchy").write_text("1")
    monkeypatch.setenv("SLURM_JOB_ID", "4")
    monkeypatch.setenv("SLURM_STEP_ID", "1")
    monkeypatch.setattr(
        worker, "memory_group", lambda pid="self": (task if pid == "self" else step.parent, True)
    )
    assert worker.limit_cgroup() == (step, True)
    assert worker.job_cgroup() == step.parent
    with pytest.raises(RuntimeError, match="left"):
        worker.within(23, step)
    monkeypatch.setenv("SLURM_STEP_ID", "2")
    with pytest.raises(RuntimeError, match="private"):
        worker.limit_cgroup()
    (step / "memory.oom_control").write_text("oom_kill_disable 0\nunder_oom 0\noom_kill 1\n")
    (step / "memory.limit_in_bytes").write_text(str(1024 << 20))
    (step / "memory.usage_in_bytes").write_text("32768")
    stats = "active_file 1024\nhierarchical_memory_limit 1073741824\n"
    (task / "memory.stat").write_text(stats)
    assert "oom_kill 1" in worker.memory_events(step)
    meminfo = "SwapTotal: 0 kB\n"
    original = Path.read_text
    monkeypatch.setattr(
        Path, "read_text", lambda path: meminfo if path == Path("/proc/meminfo") else original(path)
    )
    monitor = worker.legacy_monitor(step, 1024, str(tmp_path))
    assert (monitor / "memory.max").read_text() == str(1024 << 20)
    assert (monitor / "memory.stat").read_text() == stats
    assert (monitor / "memory.current").read_text() == "32768"
    (step / "memory.usage_in_bytes").write_text("65536")
    assert (monitor / "memory.current").read_text() == "65536"
    with pytest.raises(RuntimeError, match="512 MiB"):
        worker.legacy_monitor(step, 512, str(tmp_path))
    (task / "memory.stat").write_text("hierarchical_memory_limit 536870912")
    with pytest.raises(RuntimeError, match="1024 MiB"):
        worker.legacy_monitor(step, 1024, str(tmp_path))
    (task / "memory.stat").write_text(stats)
    if nested:
        (step / "memory.use_hierarchy").write_text("0")
        with pytest.raises(RuntimeError, match="1024 MiB"):
            worker.legacy_monitor(step, 1024, str(tmp_path))
        (step / "memory.use_hierarchy").write_text("1")
    meminfo = "SwapTotal: 2048 kB\n"
    combined = step / "memory.memsw.limit_in_bytes"
    usage = step / "memory.memsw.usage_in_bytes"
    with pytest.raises(RuntimeError, match=r"RAM \+ swap accounting"):
        worker.legacy_monitor(step, 1024, str(tmp_path))
    combined.write_text(str(1024 << 20))
    (task / "memory.stat").write_text(stats + "hierarchical_memsw_limit 1073741824\n")
    with pytest.raises(RuntimeError, match=r"RAM \+ swap accounting"):
        worker.legacy_monitor(step, 1024, str(tmp_path))
    for invalid in ("-1", "unavailable"):
        usage.write_text(invalid)
        with pytest.raises(RuntimeError, match=r"RAM \+ swap accounting"):
            worker.legacy_monitor(step, 1024, str(tmp_path))
    usage.write_text("131072")
    monitor = worker.legacy_monitor(step, 1024, str(tmp_path))
    assert (monitor / "memory.max").resolve() == combined
    assert (monitor / "memory.current").read_text() == "131072"
    # Pages move from RAM to swap. The total charge stays unchanged.
    (step / "memory.usage_in_bytes").write_text("16384")
    assert (monitor / "memory.current").read_text() == "131072"
    usage.write_text("196608")
    assert (monitor / "memory.current").read_text() == "196608"


@pytest.mark.parametrize(
    ("local", "effective"),
    [(2048, 1024), (1024, 512), (1024, None), (1024, 2048)],
)
def test_slurm_v1_requires_both_combined_limits_on_swap_hosts(
    tmp_path, monkeypatch, local, effective
):
    step = tmp_path / "step_1"
    task = step / "task_0"
    task.mkdir(parents=True)
    monkeypatch.setattr(worker, "own_cgroup", lambda: task)
    (step / "memory.limit_in_bytes").write_text(str(1024 << 20))
    (step / "memory.use_hierarchy").write_text("1")
    (step / "memory.memsw.limit_in_bytes").write_text(str(local << 20))
    (step / "memory.memsw.usage_in_bytes").write_text("0")
    stats = "hierarchical_memory_limit 1073741824\n"
    if effective is not None:
        stats += f"hierarchical_memsw_limit {effective << 20}\n"
    (task / "memory.stat").write_text(stats)
    original = Path.read_text
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda path: "SwapTotal: 4096 kB" if path == Path("/proc/meminfo") else original(path),
    )
    with pytest.raises(RuntimeError, match=r"limit RAM \+ swap to 1024 MiB"):
        worker.legacy_monitor(step, 1024, str(tmp_path))


def test_a_cached_v2_build_still_works_if_the_legacy_download_fails(tmp_path, monkeypatch, caplog):
    def build(root, arch, version):
        if version == "5.8.11":
            raise ProviderStartError("offline")

    monkeypatch.setattr(job_module.static_podman, "build", build)
    job_module.fetch_podman(SlurmProviderConfig(shared_fs_dir=str(tmp_path)))
    assert "5.8.11" in caplog.text and "offline" in caplog.text


def test_a_job_runs_orbits_static_podman_unless_the_site_names_its_own(tmp_path, monkeypatch):
    """Every Podman command of the job reads Orbit's configuration, never the site's; a
    site's override of it, which the job's environment may name, is dropped. A Pod runs its
    worker image's Podman as the image configures it."""
    config = SlurmProviderConfig(shared_fs_dir=str(tmp_path), architecture="arm64")
    job_module.stage(config, tmp_path / "job", name="recipe.json")
    given = json.loads((tmp_path / "job" / "podman.json").read_text())
    tree = tmp_path / "podman" / "6.2.1" / "arm64" / "podman-linux-arm64"
    assert given["program"] == str(tree / "usr/local/bin/podman")
    containers = tmp_path / "job" / "containers"
    assert given["environment"] == {
        "CONTAINERS_CONF": str(containers / "containers.conf"),
        "CONTAINERS_STORAGE_CONF": str(containers / "storage.conf"),
        "CONTAINERS_REGISTRIES_CONF": str(containers / "registries.conf"),
        "XDG_CONFIG_HOME": str(tmp_path / "job"),
    }
    engine = tomllib.loads((containers / "containers.conf").read_text())["engine"]
    assert engine["conmon_path"] == [str(tree / "usr/local/lib/podman/conmon")]
    assert engine["runtimes"]["crun"] == [str(tree / "usr/local/bin/crun")]
    assert engine["lock_type"] == "file" and (containers / "policy.json").is_file()
    monkeypatch.setenv("CONTAINERS_CONF_OVERRIDE", "/site/containers.conf")
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.delenv("ORBIT_PODMAN", raising=False)
    for name in given["environment"]:
        monkeypatch.delenv(name, raising=False)
    worker.use_podman(given)
    assert "CONTAINERS_CONF_OVERRIDE" not in os.environ
    assert os.environ["CONTAINERS_CONF"] == str(containers / "containers.conf")
    assert os.environ["PATH"] == f"{tree / 'usr/local/bin'}:/usr/bin"
    (tmp_path / "store").mkdir()
    assert given["program"] in worker.podman(str(tmp_path / "store"))
    site = config.model_copy(update={"podman": "/opt/site/bin/podman"})
    job_module.stage(site, tmp_path / "site", name="recipe.json")
    given = json.loads((tmp_path / "site" / "podman.json").read_text())
    assert given["program"] == "/opt/site/bin/podman"
    engine = tomllib.loads((tmp_path / "site" / "containers" / "containers.conf").read_text())
    assert "conmon_path" not in engine["engine"] and engine["engine"]["lock_type"] == "file"
    pod = KubernetesProviderConfig(
        namespace="orbit", shared_claim="orbit-shared", shared_fs_dir=str(tmp_path)
    )
    job_module.stage(pod, tmp_path / "pod", name="recipe.json")
    assert not (tmp_path / "pod" / "podman.json").exists()
    assert not (tmp_path / "pod" / "containers").exists()


@pytest.mark.parametrize(
    ("uids", "gids", "by_uid"),
    [
        ("1001", "1001", True),
        ("me", "me", False),
        ("1001 me", "1001 me", False),
        ("1001", "me", False),
        ("1001", None, False),
        ("10010", "10010", False),
    ],
)
def test_the_jobs_podman_can_find_an_sssd_accounts_numeric_ranges(
    tmp_path, monkeypatch, uids, gids, by_uid
):
    tables = {"/etc/subuid": tmp_path / "subuid", "/etc/subgid": tmp_path / "subgid"}
    for table, owners in (("/etc/subuid", uids), ("/etc/subgid", gids)):
        if owners is not None:
            tables[table].write_text("".join(f"{owner}:200000:65536\n" for owner in owners.split()))
    monkeypatch.setattr(worker, "Path", lambda path: tables.get(path, Path(path)))
    monkeypatch.setattr(worker.os, "getuid", lambda: 1001)
    monkeypatch.setattr(worker.os, "environ", {"USER": "me", "SLURM_JOB_ID": "7"})
    monkeypatch.setattr(worker.signal, "signal", lambda *_: None)
    monkeypatch.setattr(worker, "check_block_map", lambda path: None)
    monkeypatch.setattr(worker, "RUNROOT_LINKS", str(tmp_path))
    worker.use_podman({"program": "/bin/podman", "environment": {}})
    _, command, scratch = worker.store({"node_local_dir": str(tmp_path / "$USER")})
    assert scratch == tmp_path / "me"
    assert os.environ["USER"] == "me"
    assert worker.podman_program() == "/bin/podman"
    assert command[: command.index("/bin/podman")] == (["env", "USER=1001"] if by_uid else [])


@pytest.mark.asyncio
async def test_concurrent_engine_preparation_publishes_once_and_retries_failure(
    tmp_path, monkeypatch
):
    from orbit.run.providers.cluster import engine as engine_module

    python = tmp_path / "source"
    (python / "bin").mkdir(parents=True)
    (python / "bin/python3").write_text("interpreter")
    config = KubernetesProviderConfig(
        namespace="orbit", shared_claim="claim", shared_fs_dir=str(tmp_path / "cache")
    )
    installs = []

    async def install(site, arch):
        assert not site.is_relative_to(tmp_path / "cache")
        installs.append(site)
        if len(installs) == 1:
            raise RuntimeError("interrupted install")

    monkeypatch.setattr(engine_module, "identity", lambda arch: "sha256:" + "a" * 64)
    monkeypatch.setattr(engine_module, "linux_python", lambda arch: python)
    monkeypatch.setattr(engine_module, "_install", install)
    with pytest.raises(RuntimeError, match="interrupted install"):
        await engine_module.engine(config)
    assert not list((tmp_path / "cache/engine").glob("*/runtime.tar.gz"))
    first, second = await asyncio.gather(engine_module.engine(config), engine_module.engine(config))
    assert first == second and os.access(first, os.X_OK)
    assert len(installs) == 2 and all(not site.parents[2].exists() for site in installs)
    assert not (first.parents[1] / "lib").exists()
    extracted = tmp_path / "out"
    extracted.mkdir()
    worker.unpack(first.parents[2], extracted)
    assert (extracted / "python/bin/python3").read_text() == "interpreter"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux compute node entry point")
def test_engine_runs_under_the_unpacked_interpreter_and_cleans_up_after_failure(tmp_path):
    from orbit.run.providers.cluster import engine as engine_module

    config = KubernetesProviderConfig(
        namespace="orbit",
        shared_claim="claim",
        shared_fs_dir=str(tmp_path),
        node_local_dir=str(tmp_path / "local disk"),
    )
    job = tmp_path / "job"
    job_module.stage(config, job, {}, name="stage.json")
    source = tmp_path / "source"
    (source / "bin").mkdir(parents=True)
    (source / "bin/python3").symlink_to(sys.executable)
    bundle = tmp_path / "engine"
    engine_module.publish(bundle, {"python": source}, launcher=True)
    command = [str(bundle / "python/bin/python3"), "-I", "-m", "json.tool"]
    for payload, expected in [(b"{}", 0), (b"invalid", 1)]:
        result = subprocess.run(command, cwd=job, input=payload, capture_output=True)
        assert result.returncode == expected, result.stderr
        if not expected:
            assert result.stdout.strip() == b"{}"
        assert not list(Path(config.node_local_dir).iterdir())


def test_builder_shares_one_verified_framework_even_with_parallel_builds(tmp_path):
    inputs, bundle, store = (tmp_path / name for name in ("inputs", "keys.bundle", "store"))
    inputs.mkdir()
    store.mkdir()
    (inputs / "setup").write_text("payload")
    images.publish(bundle, {"context": inputs})
    archive = bundle / "runtime.tar.gz"
    original = archive.read_bytes()
    archive.write_bytes(original[:-1])
    with pytest.raises(RuntimeError, match="corrupt cluster runtime"):
        worker.framework_inputs(bundle, store)
    assert not (store / bundle.name).exists()
    archive.write_bytes(original)
    with ThreadPoolExecutor(4) as pool:
        paths = list(pool.map(lambda _: worker.framework_inputs(bundle, store), range(4)))
    assert paths == [store / bundle.name] * 4
    archive.unlink()
    assert (worker.framework_inputs(bundle, store) / "context/setup").read_text() == "payload"


@pytest.mark.asyncio
async def test_the_login_node_puts_orbits_podman_in_the_cache_with_the_engine(
    tmp_path, monkeypatch
):
    from orbit.run.providers.cluster import engine as engine_module

    built = []
    python = tmp_path / "python"
    (python / "bin").mkdir(parents=True)
    (python / "bin" / "python3").touch()

    async def install(site, arch):
        return None

    monkeypatch.setattr(engine_module, "identity", lambda arch: "sha256:" + "a" * 64)
    monkeypatch.setattr(engine_module, "linux_python", lambda arch: python)
    monkeypatch.setattr(engine_module, "_install", install)
    monkeypatch.setattr(
        job_module.static_podman,
        "build",
        lambda root, arch, version: built.append((root, arch, version)),
    )
    config = SlurmProviderConfig(shared_fs_dir=str(tmp_path / "cache"))
    await engine_module.engine(config)
    assert built == [
        (tmp_path / "cache" / "podman", config.architecture, version)
        for version in ("6.2.1", "5.8.11")
    ]
    await engine_module.engine(config.model_copy(update={"podman": "/opt/site/bin/podman"}))
    pod = KubernetesProviderConfig(
        namespace="orbit", shared_claim="orbit-shared", shared_fs_dir=str(tmp_path / "cache")
    )
    await engine_module.engine(pod)
    assert len(built) == 2


@pytest.mark.parametrize("first", ["failed to reexec: Permission denied", ""])
def test_the_namespace_is_made_again_once_after_apparmor_refuses_it(tmp_path, monkeypatch, first):
    results = iter([(1, first), (0, ""), (1, "failed to reexec: Permission denied")])
    made = []

    def run(argv, **_):
        made.append(argv)
        code, error = next(results)
        return subprocess.CompletedProcess(argv, code, b"", error.encode())

    monkeypatch.setattr(worker.subprocess, "run", run)
    monkeypatch.setattr(worker, "subids", lambda command: None)
    monkeypatch.setattr(worker, "stale_stores", lambda node_local_dir: [])
    if first:
        worker.hold_namespace(["podman"], tmp_path)
        assert made == [["podman", "unshare", "true"]] * 2
    else:
        with pytest.raises(RuntimeError, match="could not make its user namespace"):
            worker.hold_namespace(["podman"], tmp_path)
        assert len(made) == 1


def test_a_node_whose_podman_maps_the_account_alone_is_refused(monkeypatch):
    monkeypatch.setattr(worker.subprocess, "check_output", lambda *a, **kw: "0 1000 1\n")
    with pytest.raises(RuntimeError, match="subordinate UID"):
        worker.subids(["podman"])


def test_a_store_a_job_removes_takes_its_runtime_states_name_with_it(tmp_path, monkeypatch):
    ended, ours = (tmp_path / f"{worker.STORE_PREFIX}{name}" for name in ("ended", "ours"))
    for store in (ended, ours):
        worker.runroot(str(store))
    monkeypatch.setattr(
        worker.subprocess, "run", lambda argv, **_: subprocess.CompletedProcess(argv, 0, b"", b"")
    )
    monkeypatch.setattr(worker, "subids", lambda command: None)
    monkeypatch.setattr(worker, "stale_stores", lambda node_local_dir: [ended])
    worker.hold_namespace(["podman"], tmp_path)
    assert not os.path.lexists(worker.runroot_link(str(ended)))
    worker.release(["podman"], str(ours))
    assert not os.path.lexists(worker.runroot_link(str(ours)))


def clear_proxies(monkeypatch):
    for name in worker.PROXIES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)


@pytest.mark.parametrize(
    ("proxies", "enabled"),
    [
        ({}, True),
        ({"https_proxy": "http://proxy.site:3128", "NO_PROXY": "localhost,10.0.0.0/8"}, True),
        ({"https_proxy": "proxy:3128", "HTTP_PROXY": "http://me:secret@proxy.site:3128"}, False),
        ({"ftp_proxy": "me@proxy.site:21"}, False),
        ({"HTTPS_PROXY": "//me:secret@proxy.site:3128"}, False),
    ],
)
def test_builds_get_the_nodes_proxy_only_without_credentials(monkeypatch, capsys, proxies, enabled):
    clear_proxies(monkeypatch)
    for name, value in proxies.items():
        monkeypatch.setenv(name, value)
    assert worker.build_proxy() == ["--http-proxy=true" if enabled else "--http-proxy=false"]
    notice = capsys.readouterr().err
    assert ("credentials" in notice) == (not enabled) and "secret" not in notice


@pytest.mark.parametrize(
    ("proxy", "flag"),
    [
        ("http://proxy.site:3128", "--http-proxy=true"),
        ("http://me:secret@proxy.site:3128", "--http-proxy=false"),
    ],
)
def test_both_builds_use_node_local_contexts_and_only_safe_proxies(
    tmp_path, monkeypatch, proxy, flag
):
    clear_proxies(monkeypatch)
    job, store = tmp_path / "job" / "recipe", tmp_path / "store"
    task, layer, python = job / "context", tmp_path / "layer", tmp_path / "python"
    for directory in (store, task, layer, python):
        directory.mkdir(parents=True)
    (task / "Dockerfile").write_text("FROM scratch")
    (task / ".dockerignore").write_text("ignored")
    (layer / "setup.sh").touch(mode=0o755)
    (python / "python3").symlink_to("python3.12")
    monkeypatch.chdir(job)
    bundle = tmp_path / "inputs.bundle"
    images.publish(bundle, {"context": layer, "python": python})
    framework = {"body": [], "tail": [], "bundle": str(bundle)}
    monkeypatch.setenv("SLURM_JOB_ID", "5")
    monkeypatch.setenv("https_proxy", proxy)
    monkeypatch.setattr(worker, "output", lambda *_: "")
    builds = []
    real_run = subprocess.run

    def run(argv, **kwargs):
        if argv[0] == "tar":
            return real_run(argv, **kwargs)
        if argv[1] == "build":
            context = Path(argv[-1])
            assert context.is_relative_to(store)
            if "--build-context" in argv:
                name, path = argv[argv.index("--build-context") + 1].split("=", 1)
                assert name == "python" and Path(path).is_relative_to(store)
                assert (Path(path) / "python3").readlink() == Path("python3.12")
                assert (context / "setup.sh").stat().st_mode & stat.S_IXUSR
                assert not Path(builds[0][-1]).exists()
            else:
                assert Path(argv[argv.index("--file") + 1]) == context / "Dockerfile"
                assert (context / "Dockerfile").read_text() == "FROM scratch"
                assert (context / ".dockerignore").read_text() == "ignored"
            builds.append(argv)
            Path(argv[argv.index("--iidfile") + 1]).write_text("sha256:" + "0" * 64)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(worker.subprocess, "run", run)
    worker.framed(["podman"], {"framework": framework}, directory=str(store))
    assert [argv[2] for argv in builds] == [flag, flag]
    assert not list(store.glob("context-*"))
    assert Path(builds[1][-1]) == store / bundle.name / "context"


@pytest.mark.parametrize("fail", [False, True])
def test_only_the_task_build_gets_the_secret_and_its_output_stays_private(
    tmp_path, monkeypatch, fail
):
    monkeypatch.chdir(tmp_path)
    secret = Path("build-secrets/hf_token")
    secret.parent.mkdir(mode=0o700)
    secret.write_text("fake-token")
    recipe = {
        "build_secrets": ["hf_token"],
        "framework": {"body": [], "tail": [], "python": "python", "context": "layer"},
    }

    def run(argv, **kwargs):
        assert "fake-token" not in str(argv)
        if "built" in argv:
            assert argv[argv.index("--secret") + 1] == f"id=hf_token,src={secret}"
            assert secret.read_text() == "fake-token"
            assert kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL
            if fail:
                raise subprocess.CalledProcessError(125, argv, stderr="fake-token")
        else:
            assert "--secret" not in argv and not secret.exists()
        if "--iidfile" in argv:
            Path(argv[argv.index("--iidfile") + 1]).write_text("a")

    monkeypatch.setattr(worker.subprocess, "run", run)
    monkeypatch.setattr(worker, "output", lambda *_: "")
    if fail:
        with pytest.raises(RuntimeError, match=r"125.*output withheld") as caught:
            worker.framed(["podman"], recipe)
        assert "fake-token" not in str(caught.value)
        assert json.loads(Path("failed").read_text()) == "build"
    else:
        assert worker.framed(["podman"], recipe)["image"] == "sha256:a"
    assert not secret.exists()


@pytest.mark.parametrize("name", ["../private", "x,src=private", "link", "missing"])
def test_a_secret_must_name_a_staged_file(tmp_path, monkeypatch, name):
    monkeypatch.chdir(tmp_path)
    Path("private").write_text("private")
    Path("build-secrets").mkdir()
    Path("build-secrets/link").symlink_to("../private")
    with (
        pytest.raises(ValueError, match="build secret"),
        worker.build_secrets({"build_secrets": [name]}),
    ):
        pytest.fail("accepted an invalid secret file")
    assert Path("private").read_text() == "private"


@pytest.mark.parametrize("missing", [True, False])
def test_a_context_copy_failure_is_not_a_task_build_failure(tmp_path, monkeypatch, missing):
    store = tmp_path / "store"
    store.mkdir()
    monkeypatch.chdir(tmp_path)
    if not missing:
        Path("context").mkdir()

    def fail(argv, **_):
        raise subprocess.CalledProcessError(125, argv)

    monkeypatch.setattr(worker.subprocess, "run", fail)
    with pytest.raises(FileNotFoundError if missing else subprocess.CalledProcessError):
        worker.framed(["podman"], {"framework": {}}, directory=str(store))
    assert json.loads(Path("failed").read_text()) == ("context" if missing else "build")
    assert not list(store.iterdir())


def test_a_volume_candidate_is_a_directory_with_no_link_on_its_way(tmp_path):
    (tmp_path / "home/user/work").mkdir(parents=True)
    (tmp_path / "data").mkdir()
    (tmp_path / "link").symlink_to("data")
    (tmp_path / "file").write_text("")
    paths = ["/home/user/work", "/link", "/link/x", "/file", "/missing", "/data"]
    assert worker.directories_in(str(tmp_path), paths) == ["/home/user/work", "/data"]


def test_a_name_without_a_registry_is_docker_hubs():
    assert qualified("python:3.12") == "docker.io/library/python:3.12"
    assert qualified("owner/name") == "docker.io/owner/name"
    for named in ("ghcr.io/a/b:1", "localhost/a", "host:5000/a"):
        assert qualified(named) == named
    assert api(Reference.parse("docker.io/library/python")).registry == "registry-1.docker.io"
    assert api(Reference.parse("ghcr.io/a/b")).registry == "ghcr.io"


@pytest.mark.asyncio
async def test_a_reference_pinned_by_digest_needs_no_registry():
    digest = "sha256:" + "a" * 64
    assert await image_recipes.pin(f"python:3.12@{digest}") == f"docker.io/library/python@{digest}"


@pytest.mark.asyncio
async def test_an_image_is_prepared_on_the_cluster_once_per_key(tmp_path, monkeypatch):
    """The cache keeps what a preparation job saved; one whose archive is gone is prepared
    again."""
    monkeypatch.setenv("HOME", str(tmp_path))
    prepared = []

    async def run_job(config, recipe):
        prepared.append(recipe.key)
        (tmp_path / CACHE / images.archive(recipe.key)).write_bytes(b"image")
        return {"image": OTHER, "base": PREPARED, "repo_digests": []}

    monkeypatch.setattr(images, "_prepare", run_job)
    config = provider().config
    recipe = Recipe(key=PREPARED, source="external-ref", reference="ghcr.io/a/b@sha256:" + "4" * 64)
    first, reused = await images.prepare(config, recipe)
    assert not reused and first.prepared_identity == OTHER
    assert first.runtime_ref == images.archive(PREPARED) and images.recorded(
        provider().config, first
    )
    again, reused = await images.prepare(config, recipe)
    assert reused and again == first and prepared == [PREPARED]
    (tmp_path / CACHE / first.runtime_ref).unlink()
    assert not images.recorded(provider().config, first)
    _, reused = await images.prepare(config, recipe)
    assert not reused and prepared == [PREPARED, PREPARED]
    # Images are prepared where no GPU is held.
    assert images.build_partitions(config)[0].name == "cpu"


def test_the_job_takes_a_sandbox_only_while_it_lasts_long_enough():
    held = chain()
    held.deadline = datetime.now(UTC) + timedelta(seconds=600)
    assert held.lasts(300) and not held.lasts(900)
    held.deadline = None
    assert held.lasts(10**9)


def _slurm_job(monkeypatch, **variables):
    for name in ("SLURM_JOB_END_TIME", "SLURM_JOB_ID", "SLURM_JOB_PARTITION", "SLURMD_NODENAME"):
        monkeypatch.delenv(name, raising=False)
    defaults = dict(
        SLURM_JOB_ID="77",
        SLURM_JOB_PARTITION="small",
        SLURM_JOB_NODELIST="n[0-1]",
        SLURMD_NODENAME="n0",
    )
    for name, value in (defaults | variables).items():
        if value is not None:
            monkeypatch.setenv(name, value)
    monkeypatch.setattr(slurm_module, "_hostnames", lambda nodelist: ("n0", "n1"))


def test_the_jobs_deadline_is_its_end_less_its_drain_with_no_scheduler_asked(monkeypatch):
    """Slurm's own end where it states one, else the wall time from the job's start."""
    config = provider(max_nodes=2).config
    started = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
    end = started + timedelta(minutes=50)
    _slurm_job(monkeypatch, SLURM_JOB_END_TIME=str(int(end.timestamp())))
    job = dict(cpus=3, memory_mb=4096, gpus=1, walltime_minutes=60, started_at=started)
    found = managers.current_allocation(config, **job)
    drain = timedelta(minutes=config.drain_minutes)
    assert found == CurrentAllocation(
        job_id="77",
        nodes=("n0", "n1"),
        cpus=3,
        memory_mb=4096,
        gpus=1,
        deadline=end - drain,
        partition="small",
    )
    _slurm_job(monkeypatch)
    assert managers.current_allocation(config, **job).deadline == (
        started + timedelta(minutes=60) - drain
    )
    _slurm_job(monkeypatch, SLURMD_NODENAME="n1")
    with pytest.raises(ProviderStartError, match="not on the first node"):
        managers.current_allocation(config, **job)
    _slurm_job(monkeypatch, SLURM_JOB_PARTITION="other")
    with pytest.raises(ProviderStartError, match="the configuration lacks"):
        managers.current_allocation(config, **job)
    _slurm_job(monkeypatch, SLURM_JOB_ID=None)
    with pytest.raises(ProviderStartError, match="no SLURM_JOB_ID"):
        managers.current_allocation(config, **job)


def test_a_pbs_job_holds_what_its_queue_grants(monkeypatch):
    from orbit.core.config import PBSProviderConfig

    queue = dict(name="whole", max_cpus=16, max_memory_mb=65536, max_gpus=4)
    queue |= dict(gpu_model={"name": "GB200"}, chunk_resources=["ngpus"])
    config = PBSProviderConfig(shared_fs_dir="/shared", partitions=(queue,))
    monkeypatch.setenv("PBS_JOBID", "5.server")
    monkeypatch.setenv("PBS_QUEUE", "whole")
    monkeypatch.setenv("SLURM_JOB_END_TIME", "1")  # no PBS job's
    started = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
    found = managers.current_allocation(
        config, cpus=2, memory_mb=4096, gpus=1, walltime_minutes=30, started_at=started
    )
    assert (found.job_id, found.cpus, found.memory_mb, found.gpus) == (
        "5.server",
        16,
        65536,
        1,
    )
    assert found.nodes == (job_module.socket.gethostname(),)
    assert found.deadline == started + timedelta(minutes=30 - config.drain_minutes)


def test_the_worker_runs_on_orbits_node_by_command_and_on_others_by_step(monkeypatch, tmp_path):
    """Without the Host's credentials either way, and in the job's directory, which neither
    Orbit's process nor the caller's command changes to."""
    monkeypatch.setenv("ORBIT_TEST_API_KEY", "secret-value")
    unset = [option for name in sorted(job_module.host_credentials()) for option in ("-u", name)]
    assert "ORBIT_TEST_API_KEY" in unset[1::2]
    config = SlurmProviderConfig(
        partitions=(SlurmPartition(name="p", max_cpus=8, max_memory_mb=8192, max_nodes=2),),
        shared_fs_dir=str(tmp_path),
    )
    job = slurm_module.SlurmAllocation(config, current(2, partition="p"))
    here = job.step("exec", "1", "true", node="n0")
    assert here == [
        "env", "-C", str(job.directory), *unset, sys.executable, "-I", "worker.py",
        "exec", "1", "true",
    ]  # fmt: skip
    there = job.step("exec", "1", "true", node="n1")
    assert there[: 1 + len(unset)] == ["env", *unset]
    assert there[1 + len(unset) :] == [
        "srun", "--unbuffered", "--overlap", "--nodes=1", "--ntasks=1", "--nodelist=n1",
        "--jobid=77", f"--chdir={job.directory}", "python3", "-I", "worker.py",
        "exec", "1", "true",
    ]  # fmt: skip
    assert "secret-value" not in " ".join(here + there)


@pytest.mark.asyncio
async def test_a_command_on_several_nodes_runs_on_each_its_own_way(monkeypatch, tmp_path):
    ran = []

    async def run(*argv, timeout, **_):
        ran.append(argv)
        return (1, "", "no such container") if "srun" in argv else (0, "", "")

    monkeypatch.setattr(job_module, "run", run)
    config = SlurmProviderConfig(
        partitions=(SlurmPartition(name="p", max_cpus=8, max_memory_mb=8192, max_nodes=2),),
        shared_fs_dir=str(tmp_path),
    )
    job = slurm_module.SlurmAllocation(config, current(2, partition="p"))
    with pytest.raises(ProviderStartError, match="could not block on n1: no such container"):
        await job.control("block", "1", nodes=("n0", "n1"))
    assert [argv[argv.index("worker.py") + 1 :] for argv in ran] == [("block", "1")] * 2
    assert sum("srun" in argv for argv in ran) == 1


#: A worker that records what it was given, says it is ready and ends once stopped.
_WORKER = """
import json, os, sys, time
from pathlib import Path
Path("given.json").write_text(json.dumps(dict(argv=sys.argv, env=dict(os.environ))))
Path("ready").write_text(json.dumps(dict(runtime="runsc", node="n0", nodes=["n0"])))
while not Path("stop").read_text().strip():
    time.sleep(0.05)
if os.environ.get("ORBIT_TEST_CLEANUP_FAILS"):
    Path("cleanup-error").write_text("store busy")
"""


@pytest.mark.asyncio
async def test_the_jobs_worker_is_orbits_child_until_orbit_closes_the_job(monkeypatch, tmp_path):
    """It gets none of the Host's credentials; closing stops it and removes the directory,
    and only that: the job goes on."""
    monkeypatch.setenv("ORBIT_TEST_API_KEY", "secret-value")
    config = SlurmProviderConfig(
        partitions=(SlurmPartition(name="p", max_cpus=8, max_memory_mb=8192),),
        shared_fs_dir=str(tmp_path),
    )
    stopped = []

    async def scheduler(*argv, **_):
        stopped.append(argv)

    monkeypatch.setattr(slurm_module, "slurm", scheduler)

    def stage(self, spec):
        job_module.stage(self.config, self.directory, spec, name="allocation.json")
        (self.directory / "worker.py").write_text(_WORKER)

    monkeypatch.setattr(Allocation, "stage", stage)
    job = slurm_module.SlurmAllocation(config, current(partition="p"))
    ready = await job.open({"seeds": []})
    assert ready.nodes == ("n0",) and job.running
    given = json.loads((job.directory / "given.json").read_text())
    assert given["argv"][1:] == ["supervise"]
    assert "ORBIT_TEST_API_KEY" not in given["env"]
    assert json.loads((job.directory / "allocation.json").read_text())["seeds"] == []
    await job.close()
    assert not job.running and not job.directory.exists() and not stopped
    await job.close()  # once is enough
    # Cleanup that fails keeps the directory, for what it says.
    monkeypatch.setenv("ORBIT_TEST_CLEANUP_FAILS", "1")
    failing = slurm_module.SlurmAllocation(config, current(partition="p"))
    await failing.open({"seeds": []})
    with pytest.raises(ProviderStartError, match="store busy"):
        await failing.close()
    assert failing.directory.exists()
    # A job never opened closes as well.
    await slurm_module.SlurmAllocation(config, current(partition="p")).close()


@pytest.mark.asyncio
async def test_closing_the_job_keeps_only_the_snapshots_written_out(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    slurm = in_job()
    await slurm.close()  # nothing opened yet
    held = chain(held_by=slurm)
    closed = []

    async def close(job):
        closed.append(job)

    monkeypatch.setattr(Allocation, "close", close)
    shared = tmp_path / CACHE / "shared"
    for name in ("kept", "lost"):
        (shared / name).mkdir(parents=True)
    kept_handle, kept = _saved(slurm, held)
    kept.archives, kept.shared = ("snapshots/k.0.tar",), "shared/kept"
    (tmp_path / CACHE / "snapshots").mkdir()
    record = tmp_path / CACHE / "snapshots" / f"{held.job.name}-1.json"
    record.write_text(json.dumps(dict(handle=kept_handle, shared="shared/kept")))
    _, lost = _saved(slurm, held, index="2")
    lost.shared = "shared/lost"
    await slurm.close()
    assert closed == [held.job] and held.closed and slurm.chain is None and not slurm.snapshots
    assert record.exists() and (shared / "kept").exists() and not (shared / "lost").exists()
    await slurm.close()
    assert closed == [held.job]


@pytest.mark.asyncio
async def test_a_verifier_needed_longer_than_an_allocation_lasts_is_refused_at_selection():
    """Before anything is prepared or run: a job holds a Sandbox for its wall time less its
    drain."""
    slurm = provider()
    usable = (slurm.config.walltime_minutes - slurm.config.drain_minutes) * 60
    fits = needs(Resources(cpus=2)).model_copy(update={"duration_sec": usable})
    assert not await slurm.unserved(fits, user="user", role=SandboxRole.SOLVER)
    longer = fits.model_copy(update={"duration_sec": usable + 1})
    why = await slurm.unserved(longer, user="user", role=SandboxRole.SOLVER)
    assert why and "a verifier may take" in " ".join(why)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("resources", "served"),
    [
        (Resources(cpus=3, gpus=2, nodes=2), True),
        (Resources(cpus=3, gpus=2, nodes=3), False),
        # Without GPUs it takes a partition without them, which here spans one node.
        (Resources(cpus=2, nodes=2), False),
    ],
)
async def test_a_sandbox_spans_as_many_nodes_as_its_partition_allows(resources, served):
    needs = SandboxNeeds(
        kind="container", os="linux", arch="x86_64", network_mode="block", resources=resources
    )
    why = await provider(max_nodes=2).unserved(needs, user="user", role=SandboxRole.SOLVER)
    assert (not why) is served, why


def test_a_job_of_several_nodes_holds_each_sandbox_on_its_first_nodes():
    held = chain(cpus=4, memory_mb=4096, gpus=2, nodes=2)
    assert held.reserve(Resources(cpus=1, memory_mb=512, nodes=3)) is None
    group = held.reserve(Resources(cpus=4, memory_mb=4096, gpus=2, nodes=2))
    assert group == "1"
    # Node 0 is full, so nothing more starts until the group ends.
    assert held.reserve(Resources(cpus=1, memory_mb=512)) is None
    held.running.pop(group)
    single = held.reserve(Resources(cpus=4, memory_mb=4096, gpus=2))
    # A single-node Sandbox holds node 0 alone: a two-node one does not fit beside it.
    assert held.reserve(Resources(cpus=1, memory_mb=512, nodes=2)) is None
    held.running.pop(single)
    assert held.reserve(Resources(cpus=1, memory_mb=512, nodes=2)) == "3"


A, B = ("sha256:" + digit * 64 for digit in "ab")


def _group_snapshot(slurm, held):
    snapshot = _Snapshot(
        index="1",
        images=(A, B),
        prepared_identity=PREPARED,
        episode_id="e",
        roles=("solver",),
        reason="r",
        volumes=tuple(
            {"/var/lib/docker": {"kind": "engine", "layers": [f"x.1.{rank}.0"], "fill": False}}
            for rank in range(2)
        ),
        written=(5 << 20, 7 << 20),
    )
    handle = _handle(held.job, "1")
    slurm.snapshots[handle] = snapshot
    return handle, snapshot


@pytest.mark.asyncio
async def test_each_node_of_a_sandbox_boots_from_the_same_node_of_its_snapshot(
    tmp_path, monkeypatch
):
    """Each node's disk is for what its storage_mb leaves beside what the snapshot holds on
    that node, with that node's volumes."""
    monkeypatch.setenv("HOME", str(tmp_path))
    slurm = in_job(max_nodes=2)
    held = chain(cpus=2, memory_mb=4096, gpus=1, nodes=2, held_by=slurm)
    handle, snapshot = _group_snapshot(slurm, held)
    started = []

    async def start(chain, index, request, resolved, loaded, stacks, **given):
        started.append((chain, loaded, resolved.observed_identity, stacks, given["written"]))
        return SimpleNamespace()

    monkeypatch.setattr(slurm, "_start", start)
    group = _snapshot_request(
        handle,
        resources=Resources(
            cpus=2, memory_mb=4096, nodes=2, container_features=("nested_containers",)
        ),
    )
    await slurm.create(group)
    # Node k gets what node k kept.
    assert started == [(held, [A, B], A, list(snapshot.volumes), (5 << 20, 7 << 20))]
    held.running.clear()
    # A snapshot verifier of one node boots from node 0 alone.
    one = Resources(cpus=2, memory_mb=4096)
    _, _, _, loaded, stacks = await slurm._boot(
        _snapshot_request(handle, resources=one), MIN_LEFT_SEC
    )
    assert loaded == [A] and stacks == [snapshot.volumes[0]]
    held.running.clear()
    # It never spans nodes the snapshot does not keep.
    three = Resources(cpus=1, memory_mb=512, nodes=3)
    with pytest.raises(ProviderCapabilityError, match="keeps 2 node"):
        await slurm._boot(_snapshot_request(handle, resources=three), MIN_LEFT_SEC)


@pytest.mark.asyncio
async def test_an_aborted_save_reclaims_only_ranks_that_finished_before_teardown(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("HOME", str(tmp_path))
    job = chain(nodes=2).job
    box = job.directory / "sandboxes" / "1"
    box.mkdir(parents=True)
    (box / "request.json").write_text("{}")
    (box / "error").write_text("disk full")
    calls = []

    async def control(*args, nodes, timeout=60):
        calls.append((args, nodes))

    monkeypatch.setattr(job, "control", control)
    with pytest.raises(ProviderStartError, match="disk full"):
        await job.save("1", nodes=2)
    # The other rank completes only after Orbit has heard the error.
    node = box / "nodes" / "1"
    node.mkdir(parents=True)
    volumes = {"/": {"layers": ["root"]}, "/out": {"layers": ["view"]}}
    (node / "saved").write_text(json.dumps(dict(image="a", volumes=volumes)))
    (box / "done").touch()
    await job.end("1")
    await job.end("1")
    assert calls == [(("drop", "root", "view"), ("n1",)), (("rmi", "1"), ("n1",))]


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_command", ["drop", "rmi"])
async def test_an_aborted_save_retries_only_unfinished_cleanup(
    monkeypatch, tmp_path, failed_command
):
    monkeypatch.setenv("HOME", str(tmp_path))
    job = chain(nodes=3).job
    box = job.directory / "sandboxes" / "1"
    for rank in range(2):
        node = box / "nodes" / str(rank)
        node.mkdir(parents=True)
        volumes = {"/": {"layers": [f"root-{rank}"]}}
        (node / "saved").write_text(json.dumps(dict(image="a", volumes=volumes)))
    (box / "request.json").write_text("{}")
    (box / "error").write_text("rank 2 failed")
    (box / "done").touch()
    calls = []

    async def control(mode, *args, nodes, timeout=60):
        call = (nodes[0], mode)
        calls.append(call)
        if call == ("n1", failed_command) and calls.count(call) == 1:
            raise ProviderStartError("temporary failure")

    monkeypatch.setattr(job, "control", control)
    with pytest.raises(ProviderStartError, match="rank 2 failed"):
        await job.save("1", nodes=3)
    with pytest.raises(ProviderStartError, match="temporary failure"):
        await job.end("1")
    await job.end("1")
    assert calls[:2] == [("n0", "drop"), ("n0", "rmi")]
    assert [node for node, _ in calls[2:]] == ["n1"] * (len(calls) - 2)
    assert calls.count(("n1", failed_command)) == 2
    assert calls[-2:] == [("n1", "drop"), ("n1", "rmi")]


def test_a_failed_rank_receipt_reclaims_only_its_new_layers_and_tag(monkeypatch, tmp_path):
    receipt = tmp_path / "saved"
    volumes = {"/": {"layers": ["root"]}, "/out": {"layers": ["view"]}}
    old = tmp_path / worker.LAYERS / "previous"
    for name in ("root", "view", "previous"):
        (old.parent / name).mkdir(parents=True)
    program = tmp_path / "podman"
    program.write_text(
        '#!/bin/sh\nif [ "$1" = unshare ]; then shift; exec "$@"; fi\necho "$@" > "$0.log"\n'
    )
    program.chmod(0o755)

    def fail(path, value):
        (tmp_path / "saved.tmp").write_text("partial")
        raise OSError("out of space")

    monkeypatch.setattr(worker, "write", fail)
    with pytest.raises(OSError, match="out of space"):
        worker.record_save([str(program)], str(tmp_path), "1", receipt, dict(volumes=volumes))
    assert list(old.parent.iterdir()) == [old]
    assert not receipt.exists() and not (tmp_path / "saved.tmp").exists()
    assert (tmp_path / "podman.log").read_text().strip() == f"rmi {worker.SNAPSHOT_REPOSITORY}:1"


@pytest.mark.asyncio
async def test_failed_rank_never_publishes_any_nodes_archives(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    slurm = in_job(max_nodes=2)
    held = chain(nodes=2, held_by=slurm)
    _, snapshot = _group_snapshot(slurm, held)
    folder = tmp_path / CACHE / "snapshots"
    folder.mkdir(parents=True)
    previous = folder / f"{held.job.name}-1.0.tar"
    previous.write_text("previous")

    async def control(*args, nodes, timeout=60):
        archive = tmp_path / CACHE / args[2]
        archive.write_text("new")
        archive.with_suffix(".layer.tar").write_text("layer")
        if nodes == ("n1",):
            raise ProviderStartError("disk full")

    monkeypatch.setattr(held.job, "control", control)
    with pytest.raises(ProviderStartError, match="disk full"):
        await slurm.write_out(held, snapshot)
    assert not snapshot.archives
    assert list(folder.iterdir()) == [previous] and previous.read_text() == "previous"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["reuse", "missing", "replaced", "busy", "cross-device", "other-node"]
)
async def test_a_snapshot_keeps_its_own_name_for_the_exact_prepared_archive(
    tmp_path, monkeypatch, case
):
    monkeypatch.setenv("HOME", str(tmp_path))
    slurm = in_job()
    held = chain(held_by=slurm)
    _, snapshot = _saved(slurm, held, volumes=({"/": {"layers": ["root"]}},))
    snapshot.images = (OTHER if case == "other-node" else PREPARED,)
    snapshot.prepared = _image(ref=images.archive(PREPARED))
    root = tmp_path / CACHE
    cached = root / snapshot.prepared.runtime_ref
    cached.parent.mkdir(parents=True)
    key = cached.name.removesuffix(".tar.gz")
    record = cached.parent / f"{key}.json"
    record.write_text(json.dumps({"image": OTHER if case == "replaced" else PREPARED}))
    if case != "missing":
        cached.write_bytes(b"prepared")
    if case == "cross-device":
        link = os.link

        def different_device(source, target, **kwargs):
            if source == cached:
                raise OSError("another filesystem")
            link(source, target, **kwargs)

        monkeypatch.setattr(os, "link", different_device)

    def run(argv, *, stdout=None, **kwargs):
        if stdout:
            assert case != "reuse"
            assert argv[1:] == ["save", snapshot.images[0].removeprefix("sha256:")]
            stdout.write(b"saved")
        else:
            Path(argv[argv.index("-cf") + 1]).write_bytes(b"changes")
        return subprocess.CompletedProcess(argv, 0)

    async def control(job, mode, image, path, *layers, nodes, timeout):
        assert mode == "export"
        worker.export(["podman"], str(tmp_path), image, str(root / path), list(layers))

    monkeypatch.setattr(Allocation, "control", control)
    monkeypatch.setattr(worker.subprocess, "run", run)
    with (cached.parent / f"{key}.lock").open("a") as lock:
        if case == "busy":
            fcntl.flock(lock, fcntl.LOCK_EX)
        (name,) = await slurm.write_out(held, snapshot)
    archive = root / name
    assert archive.with_suffix(".root.tar").read_bytes() == b"changes"
    if case != "missing":
        assert cached.read_bytes() == b"prepared"
        assert archive.samefile(cached) == (case == "reuse")
        cached.unlink()
    assert archive.read_bytes() == (b"prepared" if case == "reuse" else b"saved")


@pytest.mark.asyncio
async def test_each_node_writes_its_own_part_of_a_snapshot_out(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / CACHE / "snapshots").mkdir(parents=True)
    slurm = in_job(max_nodes=2)
    held = chain(nodes=2, held_by=slurm)
    _, snapshot = _group_snapshot(slurm, held)
    ran = []

    async def control(job, *args, nodes, timeout=60):
        archive = tmp_path / CACHE / args[2]
        assert archive.parent.parent == tmp_path / CACHE / "snapshots"
        assert archive.parent.name.startswith(".export-")
        archive.write_text(args[1])
        ran.append(((*args[:2], f"snapshots/{archive.name}", *args[3:]), tuple(nodes)))

    monkeypatch.setattr(Allocation, "control", control)
    archives = await slurm.write_out(held, snapshot)
    name = held.job.name
    assert archives == (f"snapshots/{name}-1.0.tar", f"snapshots/{name}-1.1.tar")
    assert sorted(ran) == [
        (("export", "a" * 64, archives[0], "x.1.0.0"), ("n0",)),
        (("export", "b" * 64, archives[1], "x.1.1.0"), ("n1",)),
    ]
    record = json.loads((tmp_path / CACHE / "snapshots" / f"{name}-1.json").read_text())
    assert record["images"] == [A, B] and record["written"] == [5 << 20, 7 << 20]
    assert record["volumes"] == list(snapshot.volumes)
    assert snapshot.archives == archives
    assert [(tmp_path / CACHE / name).read_text() for name in archives] == ["a" * 64, "b" * 64]


def test_a_sandbox_step_spans_the_first_nodes_of_the_allocation(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / worker.SANDBOXES / "1").mkdir(parents=True)
    started = []
    monkeypatch.setattr(
        worker.subprocess, "Popen", lambda argv, **_: started.append(argv) or SimpleNamespace()
    )
    request = dict(nodes=[{}, {}], cpus=4, memory_mb=1024, gpus=8)
    worker.launch("1", request, ["n0", "n1", "n2"], gpus=True)
    argv = started[0]
    assert "--nodelist=n0,n1" in argv and "--ntasks=2" in argv and "--ntasks-per-node=1" in argv
    assert "--kill-on-bad-exit=1" in argv and "--gres=gpu:8" in argv


def _save(monkeypatch, tmp_path, *, stops=(0,), keep=None, legacy=False):
    """Save a node of a Sandbox with Podman's commands recorded, the ``stops`` codes the
    stops return, and ``keep`` raising as gVisor's archive is applied, if it is given: the
    commands, what the node recorded, and what the save raised."""
    ran = []
    codes = list(stops)

    def run(argv, *, check=False, stdout=None, stderr=None):
        if argv[1] == "unshare":
            assert argv[2:5] == ["/runsc", "--root", "/state"] and argv[-1] == "sha256:abc"
            ran.append(argv[-2])
        else:
            ran.append(argv[1])
        code = codes.pop(0) if argv[1] == "stop" else 0
        if check and code:
            raise subprocess.CalledProcessError(code, argv)
        return subprocess.CompletedProcess(argv, code)

    def namespaced(command, mode, *args):
        ran.append(mode)
        if mode == "handover":
            given = json.loads(args[1])
            assert args[0] == str(tmp_path) and given["id"] == "1.0"
            return json.dumps({"/": {"kind": "root", "layers": ["new"]}})
        assert args[:5] == (str(tmp_path), "1.0", "/runsc", "/state", "sha256:abc")
        assert [each["kind"] for each in json.loads(args[5])] == ["candidate", "engine"]
        if keep is not None:
            raise keep

    def output(*argv):
        ran.append(argv[1])
        return "41" if "{{.State.Pid}}" in argv else "sha256:abc"

    monkeypatch.setattr(worker.subprocess, "run", run)
    monkeypatch.setattr(worker, "output", output)
    monkeypatch.setattr(worker, "in_namespace", namespaced)
    monkeypatch.setattr(worker, "state_root", lambda sentry: "/state" if sentry == 41 else "")
    stored = {"directory": str(tmp_path), "runsc": "/runsc"}
    raised = recorded = None
    try:
        recorded = worker.save(
            ["podman"], stored, "sandbox-1", "sha256:abc",
            tag=f"{worker.SNAPSHOT_REPOSITORY}:1",
            python="/opt/orbit-python/bin/python3",
            end_processes=gvisor.END_PROCESSES, disk="1.0", legacy=legacy,
            mounts=[
                dict(path="/out", number=0, kind="candidate", layers=["o"], fill=True),
                dict(path="/var/lib/docker", number=1, kind="engine"),
            ],
        )  # fmt: skip
    except Exception as error:
        raised = error
    return ran, recorded, raised


def test_a_save_checkpoints_the_paused_filesystem_and_tags_the_original_image(
    monkeypatch, tmp_path
):
    ran, saved, raised = _save(monkeypatch, tmp_path)
    assert ran == [
        "inspect", "inspect", "kill", "exec", "pause", "keep", "unpause", "stop", "rm",
        "tag", "handover",
    ]  # fmt: skip
    assert saved == {"image": "abc", "volumes": {"/": {"kind": "root", "layers": ["new"]}}}
    assert raised is None
    # No snapshot tag or mount record is published on failure.
    ran, saved, raised = _save(monkeypatch, tmp_path, keep=RuntimeError("no disk"))
    assert ran == ["inspect", "inspect", "kill", "exec", "pause", "keep", "unpause"]
    assert saved is None and str(raised) == "no disk"


def test_a_v1_snapshot_resumes_runsc_even_if_export_fails(monkeypatch, tmp_path):
    ran, saved, raised = _save(monkeypatch, tmp_path, legacy=True, keep=RuntimeError("disk"))
    assert ran[-3:] == ["pause", "keep", "resume"]
    assert saved is None and str(raised) == "disk"


def test_a_save_stops_the_container_again_where_podman_lost_a_session_s_end(monkeypatch, tmp_path):
    """A guest session whose srun on the Host was killed leaves Podman one it never saw end:
    the first stop fails on it, and a second finishes it; one that fails again fails the
    save."""
    ran, saved, _ = _save(monkeypatch, tmp_path, stops=(125, 0))
    assert ran.count("stop") == 2 and saved["image"] == "abc"
    _, saved, raised = _save(monkeypatch, tmp_path, stops=(125, 125))
    assert isinstance(raised, subprocess.CalledProcessError) and saved is None


def _upper(*entries):
    """An archive of an overlay's upper layer as gVisor writes one: PAX, every entry the test
    runner's, ``(name, type, data, fields)``."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for name, kind, data, fields in entries:
            info = tarfile.TarInfo(name)
            info.type, info.uid, info.gid, info.mtime = kind, os.getuid(), os.getgid(), 1.7e9
            info.mode, info.size = fields.pop("mode", 0o644), len(data)
            for key, value in fields.items():
                setattr(info, key, value)
            archive.addfile(info, io.BytesIO(data) if data else None)
    buffer.seek(0)
    return buffer


def test_gvisors_archive_of_its_overlay_is_applied_as_the_overlay_would(tmp_path):
    """A device 0, 0 is a whiteout, and so is a hard link to one, as gVisor's tmpfs makes every
    whiteout a link of one device; an opaque directory replaces what the layers below hold;
    links, FIFOs, modes, times and holes are kept, and the root is the image's."""
    root = tmp_path / "root"
    (root / "etc").mkdir(parents=True)
    for name in ("issue", "motd", "hosts"):
        (root / "etc" / name).write_text("below")
    (root / "apt").mkdir()
    (root / "apt" / "old").write_text("below")
    opaque = {"SCHILY.xattr.trusted.overlay.opaque": "y", "SCHILY.xattr.user.kept": "yes"}
    worker.apply_upper(
        _upper(
            ("./", tarfile.DIRTYPE, b"", dict(mode=0o555)),
            ("./etc/", tarfile.DIRTYPE, b"", dict(mode=0o755)),
            ("./etc/issue", tarfile.CHRTYPE, b"", dict(devmajor=0, devminor=0, mode=0)),
            ("./etc/motd", tarfile.LNKTYPE, b"", dict(linkname="./etc/issue")),
            ("./apt/", tarfile.DIRTYPE, b"", dict(mode=0o750, pax_headers=opaque)),
            ("./apt/new", tarfile.REGTYPE, b"new", {}),
            ("./data", tarfile.REGTYPE, b"x" + bytes(3 << 20) + b"y", {}),
            ("./hard", tarfile.LNKTYPE, b"", dict(linkname="./data")),
            ("./soft", tarfile.SYMTYPE, b"", dict(linkname="data", mode=0o777)),
            ("./pipe", tarfile.FIFOTYPE, b"", {}),
            ("./setuid", tarfile.REGTYPE, b"s", dict(mode=0o4755)),
        ),
        str(root),
    )
    assert sorted(os.listdir(root / "etc")) == ["hosts"]
    assert os.listdir(root / "apt") == ["new"] and (root / "apt" / "new").read_text() == "new"
    assert stat.S_IMODE((root / "apt").stat().st_mode) == 0o750
    data = (root / "data").stat()
    # Each whole MiB of zeros is a hole.
    assert data.st_size == (3 << 20) + 2 and data.st_blocks * 512 < (2 << 20)
    assert int(data.st_mtime) == int(1.7e9) and (root / "data").read_bytes()[-1:] == b"y"
    assert os.path.samefile(root / "hard", root / "data") and os.readlink(root / "soft") == "data"
    assert stat.S_ISFIFO(os.lstat(root / "pipe").st_mode)
    assert stat.S_IMODE((root / "setuid").stat().st_mode) == 0o4755
    assert stat.S_IMODE(root.stat().st_mode) != 0o555


@pytest.mark.parametrize(
    "entries",
    [
        [("../outside", tarfile.REGTYPE, b"x", {})],
        [
            ("./away", tarfile.SYMTYPE, b"", dict(linkname="/")),
            ("./away/x", tarfile.REGTYPE, b"x", {}),
        ],
        [("./deep/x", tarfile.REGTYPE, b"x", {})],
    ],
)
def test_an_archive_reaches_nothing_past_the_root_it_is_applied_to(tmp_path, entries):
    """Every entry lies in a directory the archive named before it, so no link leads it out."""
    (tmp_path / "root").mkdir()
    with pytest.raises(ValueError):
        worker.apply_upper(_upper(*entries), str(tmp_path / "root"))
    assert sorted(os.listdir(tmp_path)) == ["root"]


def _lay(monkeypatch, tmp_path, *, stacks=None, free=1 << 50, fill=None, restore_mb=0):
    """Lay a node's disk with Podman, du, mount and ptq faked, in a store whose image holds
    ``/out``, ``/srv/vol``, its VOLUME, and a link at ``/link``: what was run, ptq's command
    line, and the result."""
    store, image = tmp_path / "store", tmp_path / "image"
    for path in ("out", "srv/vol"):
        (image / path).mkdir(parents=True)
    (image / "link").symlink_to("out")
    (store / worker.LAYERS / "x.1.0.1").mkdir(parents=True)
    ran, servers = [], []

    def output(*argv):
        if argv[:2] == ("du", "-s"):
            return "5\t" + argv[-1]
        if "{{json .Config.Volumes}}" in argv:
            return '{"/srv/vol": {}}'
        if "mount" in argv:
            return str(image) if argv[-1] == "i" else str(tmp_path / "saved")
        return ""

    def popen(argv, **_):
        servers.append(argv)
        return SimpleNamespace(pid=99, poll=lambda: None)

    monkeypatch.setattr(worker, "output", output)
    monkeypatch.setattr(worker.subprocess, "Popen", popen)
    monkeypatch.setattr(worker.subprocess, "run", lambda argv, **_: ran.append(list(argv)))
    monkeypatch.setattr(worker.os.path, "ismount", lambda path: True)
    monkeypatch.setattr(worker.shutil, "disk_usage", lambda path: SimpleNamespace(free=free))
    request = dict(
        id="1.0", image="i", fill=fill, ptq="/gvisor/ptq", disk_mb=1000, share=32,
        reserve_mb=10240, full="{path} has {free_mb} MB", volumes=["/out", "/link", "/none"],
        engines=["/var/lib/docker"], stacks=stacks, restore_mb=restore_mb,
    )  # fmt: skip
    return ran, servers, worker.lay_disk(str(store), request)


def test_gvisor_overlays_each_volume_over_what_its_image_holds_but_an_engines(
    monkeypatch, tmp_path
):
    """Each candidate that is a directory in the image, no link on its way, and each VOLUME
    is a bind of what the image holds there, which gVisor overlays; an engine's storage is a
    directory of the disk, filled from the image where it holds the path. The disk is sized
    once for its room and what it copies on, with a 32nd more for metadata."""
    ran, servers, laid = _lay(monkeypatch, tmp_path)
    disk = tmp_path / "store" / worker.DISKS / "1.0"
    image = tmp_path / "image"
    assert [(m["path"], m["kind"], m["source"], m.get("fill")) for m in laid["mounts"]] == [
        ("/out", "candidate", f"{disk}/0", True),
        ("/srv/vol", "volume", f"{disk}/1", True),
        ("/var/lib/docker", "engine", f"{disk}/mnt/volumes/2", None),
    ]
    assert ["mount", "--bind", f"{image}/out", f"{disk}/0"] in ran
    assert ["mount", "--bind", f"{image}/srv/vol", f"{disk}/1"] in ran
    # The engine path is not in the image: nothing to copy, nothing to size the disk for.
    assert not [argv for argv in ran if argv[:2] == ["sh", "-c"]]
    assert servers == [
        ["/gvisor/ptq", *worker.PTQ, "--quota-mb", "1000", f"{disk}/src", f"{disk}/mnt"]
    ]
    # The image is unmounted once its directories are bound.
    assert ran[-1][-3:] == ["image", "unmount", "i"]
    assert laid["server"] == 99


def test_a_snapshots_volumes_are_read_only_overlays_of_its_layers_under_gvisors(
    monkeypatch, tmp_path
):
    """A candidate's stack is a read-only overlay of its layers over what the snapshot's image
    holds at its path, which gVisor overlays; one layer alone is bound; an engine's storage is
    a copy of its layer on the disk; a VOLUME the snapshot kept none of is fresh."""
    stacks = {
        "/out": {"kind": "candidate", "layers": ["x.1.0.0", "x.0.0.0"], "fill": True},
        "/srv/vol": {"kind": "volume", "layers": ["x.1.0.2"], "fill": False},
        "/var/lib/docker": {"kind": "engine", "layers": ["x.1.0.1"], "fill": False},
        "/gone": {"kind": "engine", "layers": ["x.1.0.1"], "fill": False},
    }
    ran, _, laid = _lay(monkeypatch, tmp_path, stacks=stacks, fill="s")
    store = tmp_path / "store"
    disk = store / worker.DISKS / "1.0"
    assert [(m["path"], m["kind"], m["source"]) for m in laid["mounts"]] == [
        ("/out", "candidate", f"{disk}/0"),
        ("/srv/vol", "volume", f"{disk}/1"),
        ("/var/lib/docker", "engine", f"{disk}/mnt/volumes/2"),
    ]
    # The snapshot's image by its path from the layers, which the store's path does not
    # lengthen: where mount uses the kernel's new mount API, lowerdir holds 255 bytes.
    assert [
        "mount", "-t", "overlay", "overlay", "-o",
        "ro,userxattr,lowerdir=x.1.0.0:x.0.0.0:../../saved/out", f"{disk}/0",
    ] in ran  # fmt: skip
    assert ["mount", "--bind", f"{store}/{worker.LAYERS}/x.1.0.2", f"{disk}/1"] in ran
    copies = [argv[-2:] for argv in ran if argv[:2] == ["sh", "-c"]]
    assert copies == [[f"{store}/{worker.LAYERS}/x.1.0.1", f"{disk}/mnt/volumes/2"]]


def test_a_host_short_of_its_reserve_starts_no_disk(monkeypatch, tmp_path):
    with pytest.raises(RuntimeError, match=r"store has 9 MB"):
        _lay(monkeypatch, tmp_path, free=9 << 20)
    assert not (tmp_path / "store" / worker.DISKS).exists()


def test_restoring_a_checkpoint_keeps_the_host_reserve_free(monkeypatch, tmp_path):
    with pytest.raises(RuntimeError, match="cannot restore 101 MiB"):
        _lay(monkeypatch, tmp_path, free=(10240 + 100) << 20, restore_mb=101)
    assert not (tmp_path / "store" / worker.DISKS).exists()


@pytest.mark.parametrize("fail_at", ["checkpoint", "view", "handover"])
def test_failed_checkpoint_keeps_only_the_prior_generation(monkeypatch, tmp_path, fail_at):
    monkeypatch.chdir(tmp_path)
    kept = tmp_path / worker.LAYERS
    kept.mkdir()
    previous = kept / worker.layer_id("1.0", 1)
    previous.mkdir()
    (previous / "old").write_text("keep")
    mounts = [dict(path=path, number=i, kind="candidate") for i, path in enumerate(("/a", "/b"))]

    def checkpoint(argv, **kwargs):
        target = Path(next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--image-path=")))
        (target / "data").write_text("partial")
        if fail_at == "checkpoint":
            raise RuntimeError("checkpoint failed")

    def view(argv, apply):
        if fail_at == "view" and argv[-2] == "/b":
            raise RuntimeError("candidate failed")

    monkeypatch.setattr(worker.subprocess, "run", checkpoint)
    monkeypatch.setattr(worker, "_written_out", view)
    with pytest.raises(FileExistsError if fail_at == "handover" else RuntimeError):
        worker.keep(str(tmp_path), "1.0", "runsc", "/state", "abc", json.dumps(mounts))
        worker.hand_over(str(tmp_path), dict(id="1.0", mounts=mounts))
    if fail_at != "handover":
        assert not (tmp_path / worker.DISKS / "1.0" / "pending").exists()
    assert list(kept.iterdir()) == [previous]
    assert (previous / "old").read_text() == "keep"


def test_publish_collision_rolls_back_only_this_writers_files(tmp_path):
    marker = tmp_path / "snapshot.json"
    previous = tmp_path / "old.tar"
    previous.write_text("old")
    with pytest.raises(FileExistsError), worker.staged_export(marker) as staged:
        staged.write_text("new")
        staged.with_suffix(".tar").write_text("payload")
        # A concurrent writer publishes its own record first.
        marker.write_text("existing")
    assert marker.read_text() == "existing" and previous.read_text() == "old"
    assert not marker.with_suffix(".tar").exists()
    with (
        pytest.raises(ValueError, match="expected a regular"),
        worker.staged_export(tmp_path / "link.tar") as staged,
    ):
        staged.symlink_to(previous)
    assert set(tmp_path.iterdir()) == {marker, previous}


def test_a_failed_layer_export_leaves_no_parts_and_preserves_existing_archives(
    tmp_path, monkeypatch
):
    image = tmp_path / "image.tar"
    previous = tmp_path / "image.first.tar"
    previous.write_text("keep")

    def run(argv, *, stdout=None, **kwargs):
        if stdout:
            stdout.write(b"image")
        else:
            archive = Path(argv[argv.index("-cf") + 1])
            archive.write_text("partial")
            if archive.name == "image.second.tar":
                raise subprocess.CalledProcessError(1, argv)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(worker.subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        worker.export(["podman"], str(tmp_path), "image", str(image), ["first", "second"])
    assert list(tmp_path.iterdir()) == [previous]
    assert previous.read_text() == "keep"


def test_a_save_keeps_one_writable_checkpoint_and_independent_artifact_views(monkeypatch, tmp_path):
    """Every save is self-contained over the image. Candidate volumes have an
    extra read-only export for separate verifiers. Engine data is moved once."""
    monkeypatch.chdir(tmp_path)
    disk = tmp_path / worker.DISKS / "1.0"
    engine = disk / "src" / "volumes" / "2"
    engine.mkdir(parents=True)
    (engine / "f").write_text("engine")
    ran = []
    monkeypatch.setattr(worker.subprocess, "run", lambda argv, **_: ran.append(list(argv)))
    monkeypatch.setattr(worker, "_written_out", lambda argv, _: ran.append(argv))
    mounts = [
        dict(path="/out", number=0, kind="candidate", layers=["o"], fill=True),
        dict(path="/v=1", number=1, kind="volume", layers=["p"], fill=True),
        dict(path="/var/lib/docker", number=2, kind="engine"),
    ]
    worker.keep(str(tmp_path), "1.0", "runsc", "/state", "abc", json.dumps(mounts))
    layer = [worker.layer_id("1.0", number) for number in range(3)]
    root = worker.layer_id("1.0", -1)
    assert ran == [
        [
            "runsc", "--root", "/state", "fscheckpoint", "--leave-running",
            f"--image-path={disk}/pending/{root}",
            "--path=fs=/", "--path=fs=/out", "--path=fs=/v=1", "abc",
        ],
        ["runsc", "--root", "/state", "tar", "rootfs-upper", "--mount", "/out", "abc"],
    ]  # fmt: skip
    stacks = worker.hand_over(str(tmp_path), dict(id="1.0", mounts=mounts))
    assert stacks == {
        "/": {"kind": "root", "layers": [root]},
        "/out": {"kind": "candidate", "layers": [layer[0]], "fill": True},
        "/v=1": {"kind": "volume", "layers": [], "fill": True},
        "/var/lib/docker": {"kind": "engine", "layers": [layer[2]], "fill": False},
    }
    assert (tmp_path / worker.LAYERS / layer[2] / "f").read_text() == "engine"


def test_restored_candidate_uses_the_original_image_and_a_private_writable_copy(
    monkeypatch, tmp_path
):
    stacks = {
        "/": {"kind": "root", "layers": ["checkpoint"], "baseline": 1024},
        "/out": {"kind": "candidate", "layers": ["view"], "fill": True},
    }
    assert worker.baseline(stacks) == 1024
    ran, _, laid = _lay(monkeypatch, tmp_path, stacks=stacks)
    store = tmp_path / "store"
    assert laid["restore"] == f"{store}/{worker.LAYERS}/checkpoint/fs"
    assert Path(ran[0][2]).resolve() == tmp_path / "image" / "out"
    assert ran[0][:2] == ["mount", "--bind"] and ran[0][3] == f"{store}/q/1.0/0"
    assert not any("view" in arg for cmd in ran for arg in cmd)
    # Runtime flags passed to both create and start include the same bundle.
    commands = []
    monkeypatch.setattr(worker, "in_namespace", lambda *args: json.dumps(laid))
    monkeypatch.setattr(worker, "output", lambda *args: "image")
    monkeypatch.setattr(worker.subprocess, "run", lambda cmd, **_: commands.append(cmd))
    _, subsequent, _ = worker.run_container(
        ["podman"],
        ["podman", "create"],
        {"directory": str(store), "ptq": "ptq"},
        "test",
        "1.0",
        {"disk": {}, "image": "image"},
    )
    flag = f"--runtime-flag=overlay-restore={json.dumps([laid['restore']])}"
    assert len(commands) == 2 and all(flag in command for command in commands)
    assert flag not in subsequent


def test_gvisors_archive_of_a_volumes_upper_is_kept_as_an_overlays_layer(tmp_path):
    """Kept as a layer, a whiteout is a device 0, 0 and an opaque directory is marked for an
    overlay of the account's (``user.overlay.opaque``)."""
    layer = tmp_path / "layer"
    layer.mkdir()
    opaque = {"SCHILY.xattr.trusted.overlay.opaque": "y"}
    worker.apply_upper(
        _upper(
            ("./", tarfile.DIRTYPE, b"", dict(mode=0o711)),
            ("./gone", tarfile.CHRTYPE, b"", dict(devmajor=0, devminor=0, mode=0)),
            ("./also", tarfile.LNKTYPE, b"", dict(linkname="./gone")),
            ("./d/", tarfile.DIRTYPE, b"", dict(mode=0o750, pax_headers=opaque)),
            ("./d/new", tarfile.REGTYPE, b"new", {}),
        ),
        str(layer),
        layer=True,
    )
    # The volume's root keeps its mode, which the layer gives a view of it.
    assert stat.S_IMODE(layer.stat().st_mode) == 0o711
    for name in ("gone", "also"):
        found = os.lstat(layer / name)
        assert stat.S_ISCHR(found.st_mode) and found.st_rdev == 0
    assert os.getxattr(layer / "d", "user.overlay.opaque") == b"y"
    assert (layer / "d" / "new").read_text() == "new"


def test_a_node_whose_store_has_no_block_map_sets_up_nothing(monkeypatch, tmp_path):
    """tmpfs answers no FIEMAP, without which each Sandbox's ptq could lose what gVisor
    reserved: the job's setup stops on that node, naming the setting that moves the store."""
    import errno

    def refusing(fd, request, argument):
        assert request == worker.FIEMAP
        raise OSError(errno.EOPNOTSUPP, "Operation not supported")

    monkeypatch.setattr(worker.fcntl, "ioctl", refusing)
    with pytest.raises(RuntimeError, match=r"without a block map .*move it with node_local_dir"):
        worker.store({"node_local_dir": str(tmp_path)})
    assert list(tmp_path.iterdir()) == []


def test_a_router_derives_its_wireguard_public_key_as_x25519_does():
    """RFC 7748, section 6.1."""
    private = bytes.fromhex("77076d0a7318a57d3c16c17251b26645df4c2f87ebc0992ab177fba51db92c2a")
    public = "8520f0098930a754748b7ddcb43ef75a0dbf3a0d26381af4eba4a98eaa9b4e6a"
    assert worker.public_key(private).hex() == public


def test_a_router_forwards_only_between_its_sandbox_and_the_other_nodes(monkeypatch):
    """Policy routing is the seal between the nodes: from the Sandbox only to the group's
    addresses through the tunnel, from the tunnel only to the Sandbox, nothing to the
    uplink; the private key reaches netlink by a pipe alone."""
    ran = []

    def run(argv, *, input=None, check=False):
        ran.append((list(argv), input))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(worker.subprocess, "run", run)
    private = "11" * 32
    worker.group(dict(router=10, sandbox=20, rank=1, port=4000, private=private, peers=[]))
    router = ["nsenter", "-t", "10", "-n"]
    commands = [" ".join(argv[len(router) :]) for argv, _ in ran if argv[:4] == router]
    assert "ip route add 10.214.0.0/24 dev wg0 table 100" in commands
    assert "ip route add 10.214.0.2 dev peers-router table 101" in commands
    assert commands.count("ip route add unreachable default table 100") == 1
    assert commands.count("ip route add unreachable default table 101") == 1
    assert "ip rule add iif peers-router lookup 100 pref 100" in commands
    assert "ip rule add iif wg0 lookup 101 pref 101" in commands
    assert not any("default via" in command for command in commands)
    sandbox = [" ".join(argv[4:]) for argv, _ in ran if argv[:4] == ["nsenter", "-t", "20", "-n"]]
    assert "ip address add 10.214.0.2/24 dev peers" in sandbox
    assert all(private not in " ".join(argv) for argv, _ in ran)
    assert any(given and private.encode() in given for _, given in ran)


def test_each_node_gets_the_nodes_variables_and_nccl_keeps_to_infiniband_only_on_all():
    from orbit.run.providers.cluster.job import StepReady
    from orbit.run.providers.cluster.provider import _group_variables

    def ready(node, hcas):
        return StepReady(image="i", devices=(), step="0", node=node, hcas=hcas)

    both = _group_variables([ready("a", ("/dev/infiniband/uverbs1",)), ready("b", ("x",))])
    assert both[1] == {
        "ORBIT_NODES": "node0,node1",
        "ORBIT_NODE_RANK": "1",
        "NCCL_SOCKET_IFNAME": "peers",
        "GLOO_SOCKET_IFNAME": "peers",
        "NCCL_NET": "IB",
    }
    assert "NCCL_NET" not in _group_variables([ready("a", ("x",)), ready("b", ())])[0]
    assert _group_variables([ready("a", ("x",))]) == []


@pytest.mark.asyncio
async def test_a_command_gets_the_nodes_variables_below_the_proxys_and_its_own():
    from orbit.run.providers.tunnel import TunneledSandbox

    sent = []

    class Client:
        async def exec(self, argv, **options):
            sent.append(options["env"])
            return 0, "", "", False

    fake = SimpleNamespace(
        _variables={"ORBIT_NODE_RANK": "0", "NCCL_NET": "IB", "HTTP_PROXY": "never"},
        _sealed=True,
        _relay="127.0.0.1:9",
        _peers=("node0", "node1"),
        _client=Client(),
        _as=lambda identity: None,
    )
    await TunneledSandbox.exec(fake, ["true"], env={"NCCL_NET": "Socket"})
    env = sent[0]
    assert env["ORBIT_NODE_RANK"] == "0" and env["NCCL_NET"] == "Socket"
    assert env["HTTP_PROXY"] == "http://127.0.0.1:9" and "node1" in env["NO_PROXY"]


@pytest.mark.asyncio
async def test_each_nodes_sshd_gets_its_variables_and_its_relays_while_sealed():
    from orbit.run.guestd import nodes
    from orbit.run.providers.cluster.provider import ClusterSandbox

    joined = {}

    class Client:
        def __init__(self, name):
            self.name = name

        async def exec(self, argv, env):
            assert argv[-1] == "join"
            joined[self.name] = json.loads(env[nodes.VARIABLE])
            return 0, "", "", False

    fake = SimpleNamespace(
        nodes=("n0", "n1"),
        _clients=(Client("n0"), Client("n1")),
        _node_variables=({"ORBIT_NODE_RANK": "0"}, {"ORBIT_NODE_RANK": "1"}),
        _peers=("node0", "node1"),
        request=SimpleNamespace(user="agent"),
        keys={"host": ["private", "ssh-ed25519 AAAA orbit-host"]},
    )
    await ClusterSandbox.join(fake, ["127.0.0.1:1", "127.0.0.1:2"])
    sealed = joined["n1"]
    assert (sealed["rank"], sealed["names"], sealed["addresses"]) == (
        1,
        ["node0", "node1"],
        ["10.214.0.1", "10.214.0.2"],
    )
    assert sealed["account"] == "agent" and sealed["keys"] == fake.keys
    assert sealed["variables"]["ORBIT_NODE_RANK"] == "1"
    assert sealed["variables"]["HTTP_PROXY"] == "http://127.0.0.1:2"
    await ClusterSandbox.join(fake, [None, None])
    assert joined["n1"]["variables"] == {"ORBIT_NODE_RANK": "1"}


def test_a_node_gives_only_its_hcas_whose_infiniband_port_is_active(tmp_path):
    for hca, layer, state, verbs in (
        ("mlx5_0", "Ethernet", "4: ACTIVE", "uverbs0"),
        ("mlx5_1", "InfiniBand", "4: ACTIVE", "uverbs1"),
        ("mlx5_2", "InfiniBand", "1: DOWN", "uverbs2"),
    ):
        port = tmp_path / hca / "ports" / "1"
        port.mkdir(parents=True)
        (port / "link_layer").write_text(layer + "\n")
        (port / "state").write_text(state + "\n")
        (tmp_path / hca / "device" / "infiniband_verbs" / verbs).mkdir(parents=True)
    assert worker.infiniband(tmp_path) == ["/dev/infiniband/uverbs1"]


def test_a_job_sweeps_only_empty_store_directories_some_minutes_old(tmp_path):
    import os
    import time

    old, fresh, full = (tmp_path / f"{worker.STORE_PREFIX}{name}" for name in ("o", "f", "u"))
    for store in (old, fresh, full):
        store.mkdir()
    (full / worker.OWNER).write_text("5")
    hour_ago = time.time() - 3600
    for store in (old, full):
        os.utime(store, (hour_ago, hour_ago))
    assert worker.empty_stores(tmp_path) == [old]


@pytest.mark.asyncio
async def test_a_snapshot_record_of_another_form_is_left_out_of_the_listing(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    files = tmp_path / CACHE / "snapshots"
    files.mkdir(parents=True)
    (files / "orbit-old-1.json").write_text(
        json.dumps(dict(handle="slurm:orbit-old/1", image=SAVED, episode="e", roles=["solver"]))
    )
    assert await provider().list_retained() == []
    with pytest.raises(ProviderCapabilityError, match="records snapshots otherwise"):
        await in_job()._boot(_snapshot_request("slurm:orbit-old/1"), MIN_LEFT_SEC)


_AS_ROOT = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores the modes these check")


@_AS_ROOT
def test_a_shared_directory_is_copied_whole_its_links_modes_and_times_too(tmp_path):
    source = tmp_path / "source"
    (source / "pkg/sub").mkdir(parents=True)
    (source / "pkg/m.py").write_text("x = 1\n")
    (source / "pkg/m.py").chmod(0o640)
    os.utime(source / "pkg/m.py", ns=(1_000_000_000, 2_000_000_000))
    (source / "run.sh").write_text("#!/bin/sh\n")
    (source / "run.sh").chmod(0o755)
    (source / "pkg/link").symlink_to("m.py")
    os.link(source / "pkg/m.py", source / "pkg/sub/hard.py")
    os.mkfifo(source / "pipe", 0o600)
    (source / "secret").write_text("kept")
    (source / "secret").chmod(0)
    (source / "pkg/sub").chmod(0o500)
    destination = tmp_path / "copy"
    worker.copy_tree(str(source), str(destination))
    assert (destination / "pkg/m.py").read_text() == "x = 1\n"
    assert stat.S_IMODE((destination / "pkg/m.py").stat().st_mode) == 0o640
    assert (destination / "pkg/m.py").stat().st_mtime_ns == 2_000_000_000
    assert stat.S_IMODE((destination / "run.sh").stat().st_mode) == 0o755
    assert os.readlink(destination / "pkg/link") == "m.py"
    assert (destination / "pkg/m.py").stat().st_ino == (
        destination / "pkg/sub/hard.py"
    ).stat().st_ino
    assert stat.S_ISFIFO((destination / "pipe").lstat().st_mode)
    assert stat.S_IMODE((destination / "secret").stat().st_mode) == 0
    assert stat.S_IMODE((source / "secret").stat().st_mode) == 0
    assert stat.S_IMODE((destination / "pkg/sub").stat().st_mode) == 0o500
    worker.remove_tree(str(destination))
    worker.remove_tree(str(source))
    assert not destination.exists() and not source.exists()
    worker.remove_tree(str(source))  # nothing left to remove


@_AS_ROOT
def test_a_shared_directory_its_owner_may_not_list_is_removed_too(tmp_path):
    root = tmp_path / "shared"
    (root / "locked/inner").mkdir(parents=True)
    (root / "locked/inner/f").write_text("x")
    (root / "locked/inner").chmod(0)
    (root / "locked").chmod(0)
    worker.remove_tree(str(root))
    assert not root.exists()


@pytest.mark.asyncio
async def test_a_job_runs_its_command_in_its_directory_as_the_account_and_queue_ask(
    monkeypatch, tmp_path
):
    """Submitted without the Host's credentials, which sbatch would hand the job."""
    import shlex

    submitted = []

    async def run(*argv, timeout, env=None, **_):
        submitted.append((argv, env))
        return 0, "4242;cluster", ""

    monkeypatch.setattr(slurm_module, "run", run)
    monkeypatch.setenv("ORBIT_TEST_API_KEY", "secret-value")
    monkeypatch.setenv("ORBIT_HF_TOKEN", "private-token")
    part = SlurmPartition(name="gpu", qos="short", max_cpus=8, max_memory_mb=8192, constraint="ib")
    config = SlurmProviderConfig(
        partitions=(part,), account="project-a", shared_fs_dir=str(tmp_path), node_local_dir="/l/$U"
    )
    job = slurm_module.SlurmJob(config, part)
    job.stage({"seeds": []}, name="allocation.json")
    assert json.loads((job.directory / "allocation.json").read_text())["node_local_dir"] == "/l/$U"
    argv = ["/engine/bin/python3", "-I", "worker.py", "prepare"]
    await job.submit(cpus=2, memory_mb=1024, gpus=1, minutes=10, argv=argv)
    ((command, env),) = submitted
    assert command[:3] == ("flock", str(job.directory / "submission"), "sh")
    assert "ORBIT_TEST_API_KEY" not in env and env["PATH"] == os.environ["PATH"]
    assert "ORBIT_HF_TOKEN" not in env and "private-token" not in str(command)
    sbatch = shlex.split(command[-1])
    for wanted in ("--account=project-a", "--constraint=ib", "--qos=short", "--gres=gpu:1"):
        assert wanted in sbatch
    assert "--no-requeue" in sbatch and job.id == "4242"
    # What a site's epilog leaves in the job's working directory or beside its output file
    # stays out of the cache, while what Slurm says of the job reaches its log.
    assert "--chdir=/tmp" in sbatch and "--output=/tmp/orbit-%u.out" in sbatch
    assert f"--error={job.directory}/job.log" in sbatch
    assert (
        f"--wrap=cd {shlex.quote(str(job.directory))} && test ! -s stop && exec "
        + ("/engine/bin/python3 -I worker.py prepare >>job.log 2>&1")
        in sbatch
    )
    bare = part.model_copy(update={"constraint": None})
    plain = slurm_module.SlurmJob(
        SlurmProviderConfig(partitions=(bare,), shared_fs_dir=str(tmp_path)), bare
    )
    plain.stage()
    assert sorted(path.name for path in plain.directory.iterdir()) == [
        "containers", "podman.json", "stop", "v1", "worker.py",
    ]  # fmt: skip
    submitted.clear()
    await plain.submit(cpus=2, memory_mb=1024, gpus=0, minutes=10, argv=argv)
    assert "--account" not in submitted[0][0][-1] and "--constraint" not in submitted[0][0][-1]
    assert "--gres" not in submitted[0][0][-1]


def test_only_build_secret_names_change_the_image_key(monkeypatch):
    shape = dict(reference=None, context="abc", user="user", keep_alive=False, multinode=False)
    ordinary = image_recipes.key("solver-local", **shape)
    monkeypatch.setenv("ORBIT_HF_TOKEN", "first")
    gated = image_recipes.key("solver-local", **shape, build_secrets=("hf_token",))
    assert gated != ordinary
    monkeypatch.setenv("ORBIT_HF_TOKEN", "second")
    assert image_recipes.key("solver-local", **shape, build_secrets=("hf_token",)) == gated
    assert image_recipes.key("solver-local", **shape, build_secrets=()) == ordinary


@pytest.mark.asyncio
async def test_cancelling_a_queued_build_removes_the_secret_before_stopping_the_job(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ORBIT_BUILD_SECRETS", "hf_token")
    monkeypatch.setenv("ORBIT_HF_TOKEN", "private-token")
    task = tmp_path / "task"
    task.mkdir()
    (task / "Dockerfile").write_text("FROM scratch")

    async def engine(config):
        return Path("/engine/python")

    async def submit(job, **resources):
        assert "private-token" not in str(resources)

    async def state(job):
        path = next(job.directory.glob("*.ready")).with_suffix("")
        spec = (path / "recipe.json").read_text()
        assert json.loads(spec)["build_secrets"] == ["hf_token"]
        assert "private-token" not in spec
        assert not (path / "context/build-secrets").exists()
        assert (path / "build-secrets/hf_token").read_text() == "private-token"
        raise asyncio.CancelledError

    async def stop(job, *, cancel):
        assert cancel and not list(job.directory.glob("*/build-secrets"))

    monkeypatch.setattr(images, "engine", engine)
    monkeypatch.setattr(images, "_framework", lambda config, user: tmp_path)
    monkeypatch.setattr(slurm_module.SlurmJob, "submit", submit)
    monkeypatch.setattr(slurm_module.SlurmJob, "state", state)
    monkeypatch.setattr(slurm_module.SlurmJob, "stop", stop)
    recipe = Recipe(key=PREPARED, source="solver-local", context=task, build_secrets=("hf_token",))
    with pytest.raises(asyncio.CancelledError):
        await images._prepare(provider().config, recipe)


@pytest.mark.asyncio
async def test_an_image_is_prepared_by_the_engines_python_on_the_cluster(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    submitted, stopped = [], []

    async def engine(config):
        return Path("/cache/engine/abc/python/bin/python3")

    async def submit(job, **resources):
        submitted.append(resources)

    async def state(job):
        path = next(job.directory.glob("*.ready")).with_suffix("")
        (path / "image.tar.gz").write_bytes(b"image")
        (path / "prepared").write_text(json.dumps({"image": OTHER}))
        return "RUNNING"

    monkeypatch.setattr(slurm_module.SlurmJob, "state", state)

    async def stop(job, **_):
        stopped.append(job.name)

    monkeypatch.setattr(images, "engine", engine)
    monkeypatch.setattr(images, "_framework", lambda config, user: tmp_path)
    monkeypatch.setattr(slurm_module.SlurmJob, "submit", submit)
    monkeypatch.setattr(slurm_module.SlurmJob, "stop", stop)
    recipe = Recipe(key=PREPARED, source="external-ref", reference="ghcr.io/a/b@sha256:" + "4" * 64)
    prepared = await images._prepare(provider().config, recipe)
    assert prepared == {"image": OTHER} and len(stopped) == 1
    (resources,) = submitted
    assert resources["argv"] == [
        "/cache/engine/abc/python/bin/python3",
        "-I",
        "worker.py",
        "prepare",
    ]
    assert (resources["cpus"], resources["gpus"]) == (images.BUILD_CPUS, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("step", "expected"), [("build", TaskDefinitionError), ("pull", ProviderStartError)]
)
async def test_only_the_tasks_own_build_failing_is_the_tasks(tmp_path, monkeypatch, step, expected):
    """The worker records the step that failed as JSON; the Task's Dockerfile failing is a
    Task definition error, any other step's failure the cluster's."""
    monkeypatch.setenv("HOME", str(tmp_path))

    async def engine(config):
        return Path("/cache/engine/abc/python/bin/python3")

    async def submit(job, **resources):
        pass

    async def state(job):
        path = next(job.directory.glob("*.ready")).with_suffix("")
        (path / "failed").write_text(json.dumps(step))
        (path / "error").write_text(json.dumps("it failed"))
        return "RUNNING"

    monkeypatch.setattr(slurm_module.SlurmJob, "state", state)

    async def stop(job, **_):
        pass

    monkeypatch.setattr(images, "engine", engine)
    monkeypatch.setattr(images, "_framework", lambda config, user: tmp_path)
    monkeypatch.setattr(slurm_module.SlurmJob, "submit", submit)
    monkeypatch.setattr(slurm_module.SlurmJob, "stop", stop)
    recipe = Recipe(key=PREPARED, source="solver-local", reference="")
    with pytest.raises(expected):
        await images._prepare(provider().config, recipe)


def test_a_job_loads_a_written_out_snapshots_layers_with_its_image(monkeypatch, tmp_path):
    calls = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(worker, "node_store", lambda: {"directory": "/store", "runsc": "runsc"})
    monkeypatch.setattr(worker, "podman", lambda directory: ["podman"])
    monkeypatch.setattr(worker, "load", lambda *args: calls.append(("load", *args)))
    monkeypatch.setattr(worker, "load_layers", lambda *args: calls.append(("layers", *args)))
    monkeypatch.setattr(
        sys,
        "argv",
        ["worker.py", "load", "snapshots/s.0.tar", "a" * 64, "L", "snapshots/s.0.L.tar"],
    )
    worker.main()
    assert calls == [
        ("load", ["podman"], "snapshots/s.0.tar", "a" * 64),
        ("layers", ["podman"], "/store", {"L": "snapshots/s.0.L.tar"}),
    ]


def test_a_node_keeps_its_stores_where_the_configuration_names_expanded_there(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("SLURM_JOB_ID", "7")
    monkeypatch.setenv("PLACE", str(tmp_path / "local"))
    monkeypatch.setattr(worker.signal, "signal", lambda *_: None)
    # The test runner's temporary directory may be tmpfs, which has no block map.
    monkeypatch.setattr(worker, "check_block_map", lambda path: None)
    directory, _, scratch = worker.store({"node_local_dir": "$PLACE/stores"})
    assert scratch == tmp_path / "local/stores" and Path(directory).parent == scratch
    assert (Path(directory) / worker.OWNER).read_text() == "7"
    monkeypatch.setenv("SLURM_TMPDIR", str(tmp_path / "slurm"))
    (tmp_path / "slurm").mkdir()
    _, _, default = worker.store({"node_local_dir": None})
    assert default == tmp_path / "slurm"


@pytest.mark.asyncio
async def test_a_shared_directory_stays_while_a_snapshot_written_out_names_it(tmp_path):
    from orbit.core.config import SlurmProviderConfig
    from orbit.run.providers.cluster import ClusterProvider

    slurm = ClusterProvider(SlurmProviderConfig(shared_fs_dir=str(tmp_path)))
    (tmp_path / "shared" / "orbit-a-1").mkdir(parents=True)
    (tmp_path / "shared" / "orbit-a-1" / "f").write_text("kept")
    (tmp_path / "snapshots").mkdir()
    record = tmp_path / "snapshots" / "orbit-a-1.json"
    record.write_text(json.dumps(dict(shared="shared/orbit-a-1", written=[5, 7])))
    assert slurm._snapshot_state("slurm:orbit-a/1") == ("shared/orbit-a-1", (5, 7))
    slurm.shared_users["shared/orbit-a-1"] = 1
    record.unlink()
    await slurm.release_shared("shared/orbit-a-1")
    assert (tmp_path / "shared" / "orbit-a-1" / "f").exists()  # a Sandbox still uses it
    slurm.shared_users["shared/orbit-a-1"] = 0
    record.write_text(json.dumps(dict(shared="shared/orbit-a-1")))
    await slurm.release_shared("shared/orbit-a-1")
    assert (tmp_path / "shared" / "orbit-a-1").exists()  # the written-out snapshot keeps it
    record.unlink()
    await slurm.release_shared("shared/orbit-a-1")
    assert not (tmp_path / "shared" / "orbit-a-1").exists()
    assert slurm._snapshot_state("slurm:orbit-a/1") == (None, ())


@_AS_ROOT
def test_a_walk_follows_no_link_and_gives_an_unsearchable_directory_its_mode_back(tmp_path):
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "big").write_bytes(b"x" * (1 << 20))
    root = tmp_path / "shared"
    (root / "hidden").mkdir(parents=True)
    (root / "hidden" / "f").write_bytes(b"y" * 8192)
    (root / "hidden").chmod(0o644)  # listable, not searchable
    (root / "away").symlink_to(tmp_path / "outside")
    with ThreadPoolExecutor(4) as pool:
        found = {path.relative_to(root): entry for path, entry in worker.listing(root, pool)}
    assert set(found) == {Path("hidden"), Path("hidden/f"), Path("away")}
    assert stat.S_ISLNK(found[Path("away")].st_mode)
    assert stat.S_IMODE((root / "hidden").stat().st_mode) == 0o644
    worker.remove_tree(str(root))
    assert not root.exists() and (tmp_path / "outside" / "big").exists()


@pytest.mark.asyncio
async def test_an_image_named_without_a_task_carries_the_nodes_openssh(monkeypatch):
    """No Task says whether a Sandbox of a bare reference spans several nodes."""
    asked = []

    async def pin(reference):
        return reference + "@sha256:" + "a" * 64

    async def prepare_recipe(self, recipe):
        asked.append(recipe)
        return "prepared", False

    monkeypatch.setattr(image_recipes, "pin", pin)
    monkeypatch.setattr(ClusterProvider, "prepare_recipe", prepare_recipe)
    await provider().prepare_image(ImageRef(kind=ImageKind.CONTAINER, reference="base:1"))
    (recipe,) = asked
    assert recipe.multinode
    shape = dict(reference=recipe.reference, context=None, user=recipe.user, keep_alive=False)
    assert recipe.key == image_recipes.key("external-ref", **shape, multinode=True)
    assert recipe.key != image_recipes.key("external-ref", **shape, multinode=False)


@pytest.mark.asyncio
async def test_a_sandbox_holds_its_tasks_before_its_agent_is_elevated(monkeypatch):
    """The Sentry's pids.max of each node's Sandbox is written through guestd, as root, before
    the agent's elevation is set there, and so before anything of the Task runs."""
    from orbit.run.providers.cluster import provider as cluster_provider

    slurm = in_job()
    held = chain(held_by=slurm)
    order: list[tuple[str, ...]] = []

    async def start(index, spec, *, nodes, timeout):
        return [job_module.StepReady(image="i", devices=(), step="0", node=held.job.nodes[0])]

    class Watcher:
        async def close(self):
            pass

    async def watching(argv, counter):
        return Watcher()

    class Client:
        async def health(self, timeout_sec):
            return {"agent_home": "/home/user"}

        async def exec(self, argv, **_):
            order.append(tuple(argv))
            return 0, "", "", False

    async def guest(*_):
        return Client()

    async def elevated(*_):
        order.append(("elevation",))

    async def stop(*_):
        raise RuntimeError("stopped after the elevation")

    monkeypatch.setattr(held.job, "start", start)
    monkeypatch.setattr(cluster_provider.memory.GuestEvents, "start", staticmethod(watching))
    monkeypatch.setattr(cluster_provider, "_guest", guest)
    monkeypatch.setattr(cluster_provider, "set_and_prove_elevation", elevated)
    monkeypatch.setattr(cluster_provider, "_gpu_allocation", stop)
    resolved = ResolvedImage(
        kind=ImageKind.CONTAINER,
        prepared_identity=PREPARED,
        observed_identity=PREPARED,
        observed_ref="i",
    )
    with pytest.raises(RuntimeError, match="stopped after the elevation"):
        await slurm._start(held, "1", _snapshot_request(None), resolved, ["i"], [[]])
    written = [step for step in order if gvisor.PIDS_MAX in step]
    assert written and written[0][-1] == str(SANDBOX_PIDS_LIMIT)
    assert order.index(written[0]) < order.index(("elevation",))


@pytest.mark.parametrize("sealed,fail", [(True, False), (False, False), (False, True)])
def test_a_deviceless_pod_step_uses_its_link_until_removal(tmp_path, monkeypatch, sealed, fail):
    """A native Pod step uses the same disk and network as a machine's own store, including
    when Orbit reopens or seals it from outside its step and when startup fails."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ORBIT_BATCH_CPUS", "0")
    monkeypatch.setenv("PATH", "/bin")
    monkeypatch.setattr(os, "sched_getaffinity", lambda _: {0})
    monkeypatch.setattr(worker.shutil, "which", lambda tool: tool)
    monkeypatch.setattr(worker, "podman", lambda directory: ["podman"])
    monkeypatch.setattr(worker, "node_store", lambda: dict(directory=str(tmp_path), runsc="runsc"))
    box = worker.SANDBOXES / "1"
    box.mkdir(parents=True)
    worker.write(
        box / "request.json",
        dict(
            nodes=[dict(image="image", disk=dict(disk_mb=512))],
            cpus=1,
            gpus=0,
            env={},
            shm_mb=64,
            runtime_args=[],
            sealed=sealed,
            max_layers=8,
            python="python",
            end_processes="end",
        ),
    )
    (box / "stop").write_text("save")
    events = []

    def check(pid, limit):
        assert limit == tmp_path
        events.append(pid)
        if fail and pid == 13:
            raise RuntimeError("Sentry outside the cgroup")

    monkeypatch.setattr(
        worker,
        "delegated",
        SimpleNamespace(
            workload_manager="kubernetes",
            deviceless=True,
            node="pod",
            join=lambda: tmp_path,
            sandboxes_in_job_cgroup=True,
            verify_process=check,
        ),
    )
    monkeypatch.setattr(worker, "output", lambda *args: "12" if "Conmon" in args[-2] else "13")
    monkeypatch.setattr(worker, "within", lambda *args: pytest.fail("there is no ptq process"))

    def namespace(command, mode, directory, name):
        assert "step-command" in command
        events.append(mode)
        if mode == "link":
            (Path(directory) / worker.LINKS / name).mkdir(parents=True)

    def start(command, flags, stored, name, disk, node):
        assert node["disk"]["deviceless"]
        assert f"--network=ns:{tmp_path}/n/sandbox-1/sandbox" in flags
        assert f"--runtime-flag=overlay2=all:dir={tmp_path}/q/1.0/mnt/store,size=512m" in flags
        assert "--cgroups=no-conmon" in flags
        events.append("start")
        return [], [], 0

    def open_link(command, directory, name):
        assert command == ["podman"]  # the bridge must not hold the step's lock
        events.append("open")

    def save(*args, **kwargs):
        for mode in ("block", "open"):
            monkeypatch.setattr(sys, "argv", ["worker.py", mode, "1"])
            worker.main()
        events.append("save")
        return dict(image="snapshot")

    monkeypatch.setattr(worker, "in_namespace", namespace)
    monkeypatch.setattr(worker, "run_container", start)
    monkeypatch.setattr(worker, "save", save)
    monkeypatch.setattr(worker, "open_link", open_link)
    monkeypatch.setattr(
        worker, "close_link", lambda *a, gone=False: events.append("gone" if gone else "block")
    )
    monkeypatch.setattr(worker, "remove_container", lambda *a, **kw: events.append("remove"))
    expected = ["link", "start", *([] if sealed else ["open"]), 12, 13]
    if fail:
        with pytest.raises(RuntimeError, match="Sentry outside"):
            worker.start("1")
        assert not (box / worker.NODES / "0" / "ready").exists()
    else:
        worker.start("1")
        assert json.loads((box / worker.NODES / "0" / "saved").read_text())["image"] == "snapshot"
        expected += ["block", "open", "save"]
    assert events == [*expected, "remove", "gone", "unlink", "unlay"]


def test_a_deviceless_pod_checks_its_own_network_tools_before_boot(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        worker,
        "delegated",
        SimpleNamespace(workload_manager="kubernetes", deviceless=True, node="pod"),
    )
    monkeypatch.setattr(worker.shutil, "which", lambda tool: None if tool == "passt" else tool)
    box = worker.SANDBOXES / "1"
    box.mkdir(parents=True)
    worker.write(box / "request.json", dict(nodes=[{}]))
    with pytest.raises(RuntimeError, match="needs passt on pod"):
        worker.start("1")
    worker.write(box / "request.json", dict(nodes=[{}, {}]))
    with pytest.raises(RuntimeError, match="single Kubernetes node"):
        worker.start("1")


def test_passt_uses_a_short_private_socket_until_the_bridge_connects(tmp_path, monkeypatch):
    box = tmp_path / worker.LINKS / ("sandbox-" + "x" * 110)
    box.mkdir(parents=True)
    sockets = []

    def run(argv, **kwargs):
        if argv[0] == "passt":
            path = Path(argv[argv.index("--socket") + 1])
            assert path.parent.parent == Path("/tmp")
            assert path.parent.stat().st_mode & 0o777 == 0o700
            pid_path = Path(argv[argv.index("--pid") + 1])
            assert pid_path.parent == path.parent
            pid_path.write_text("17\n")
            path.touch()
            sockets.append(path)
        return subprocess.CompletedProcess(argv, 0)

    def bridge(argv, **kwargs):
        assert sockets[0].is_file() and str(sockets[0]) in argv
        worker.write(box / "bridge.pid", 18)

    monkeypatch.setattr(worker, "link_sealed", lambda *args: True)
    monkeypatch.setattr(worker, "output", lambda *args: "[]")
    monkeypatch.setattr(worker.subprocess, "run", run)
    monkeypatch.setattr(worker.subprocess, "Popen", bridge)
    worker.open_link(["podman"], str(tmp_path), box.name)
    assert worker.read(box / "passt.pid") == "17"
    assert not sockets[0].parent.exists()


def test_a_failed_reopening_reseals_the_live_pod_step(monkeypatch):
    def fail(*args):
        raise RuntimeError("bridge failed")

    closed = []
    monkeypatch.setattr(worker, "open_link", fail)
    monkeypatch.setattr(worker, "close_link", lambda *args: closed.append(args))
    with pytest.raises(RuntimeError, match="bridge failed"):
        worker.set_network(["podman"], "/store", "sandbox-1", linked=True, sealed=False)
    assert closed == [(["podman"], "/store", "sandbox-1")]


@pytest.mark.asyncio
async def test_one_slurm_submission_includes_only_compatible_partitions(tmp_path, monkeypatch):
    import shlex

    cpu, gpu, large = provider().config.partitions
    config = SlurmProviderConfig(
        shared_fs_dir=str(tmp_path),
        partitions=(
            cpu,
            cpu.model_copy(update={"name": "cpu-large"}),
            cpu.model_copy(update={"name": "other", "qos": "other"}),
            cpu.model_copy(update={"name": "ib", "constraint": "ib"}),
            cpu.model_copy(update={"name": "short", "max_memory_mb": 10751}),
            gpu,
            large.model_copy(update={"allow_cpu_jobs": True}),
        ),
        build_cpus=3,
        build_memory_mb=10752,
    )
    assert config.queue_timeout_sec is None
    size = ClusterProvider(config).episode_job(needs(Resources(cpus=2, memory_mb=8192)))
    assert size and size.memory_mb == 8192 + 512 + 2048
    job = managers.create_job(config, size.partition, size.alternatives)
    assert images.build_partitions(config) == job.partitions
    calls = []

    async def submit(*args):
        calls.append(shlex.split(args[-1]))
        return "100"

    monkeypatch.setattr(slurm_module, "slurm", submit)
    await job.submit(cpus=3, memory_mb=10752, gpus=0, minutes=5, storage_mb=1024, argv=["true"])
    (args,) = calls
    assert job.id == "100" and args.count("sbatch") == 1
    assert "--partition=cpu,cpu-large,large" in args and "--tmp=1024M" in args
    assert not any(arg.startswith("--gres") for arg in args)
    config.build_queue = "cpu-large"
    assert [p.name for p in images.build_partitions(config)] == ["cpu-large"]
    config.build_cpus = 65
    with pytest.raises(ProviderStartError, match="build resources"):
        images.build_partitions(config)


@pytest.mark.parametrize("kind", ["Pod", "Job"])
def test_kubernetes_ors_whole_eligible_pool_selectors(kind, tmp_path):
    cpu = dict(
        name="cpu", max_cpus=16, max_memory_mb=16384, node_selector={"pool": "cpu", "zone": "a"}
    )
    gpu = dict(
        cpu,
        name="gpu",
        max_gpus=2,
        gpu_model={"name": "H100"},
        node_selector={"pool": "h100", "zone": "b"},
        allow_cpu_jobs=True,
    )
    config = KubernetesProviderConfig(
        kind=kind,
        namespace="test",
        shared_claim="shared",
        shared_fs_dir=str(tmp_path),
        partitions=[
            cpu,
            gpu,
            dict(gpu, name="reserved", min_gpus=1),
            dict(gpu, name="excluded", allow_cpu_jobs=False),
        ],
    )
    size = ClusterProvider(config).episode_job(needs(Resources(cpus=2, memory_mb=8192)))
    assert size and size.memory_mb == 8192
    job = managers.create_job(config, size.partition, size.alternatives)
    assert [p.name for p in job.partitions] == ["cpu", "gpu"]
    manifest = json.loads(
        job.script("true", cpus=2, memory_mb=8192, gpus=0, minutes=2, storage_mb=512)
    )
    spec = manifest["spec"] if kind == "Pod" else manifest["spec"]["template"]["spec"]
    assert spec["nodeSelector"] == config.node_labels
    terms = spec["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
    assert [
        {e["key"]: e["values"][0] for e in term["matchExpressions"]}
        for term in terms["nodeSelectorTerms"]
    ] == [cpu["node_selector"], gpu["node_selector"]]
    assert spec["containers"][0]["resources"]["requests"] == {
        "cpu": "2",
        "memory": "8192Mi",
        "ephemeral-storage": "512Mi",
    }


@pytest.mark.asyncio
async def test_builder_queue_timeout_is_opt_in_and_stops_at_start(tmp_path, monkeypatch):
    config = provider().config
    builder = images.Builder(config)
    job = managers.create_job(config, config.partitions[0])
    job.directory = tmp_path
    recipe = Recipe(key=PREPARED, source="solver-local")
    builder.queued = asyncio.get_running_loop().time() - 100000
    states = iter(("PENDING", "RUNNING"))

    async def state():
        return next(states)

    async def observed(_):
        raise asyncio.CancelledError

    monkeypatch.setattr(job, "state", state)
    monkeypatch.setattr(asyncio, "sleep", observed)
    with pytest.raises(asyncio.CancelledError):
        await builder._prepared(job, tmp_path, recipe)
    config.queue_timeout_sec = 900
    with pytest.raises(ProviderStartError, match="queueing"):
        await builder._prepared(job, tmp_path, recipe)
    builder.checked = 0.0
    with pytest.raises(asyncio.CancelledError):
        await builder._prepared(job, tmp_path, recipe)


@pytest.mark.asyncio
async def test_one_builder_for_unique_sources_and_none_for_warm_cache(tmp_path, monkeypatch):
    from tests.support import write_task

    from orbit.run.cli.tasks import _prepare_images
    from orbit.run.tasksets.manifest import load_tasks

    for i, source in enumerate(["a", "a", "b", "c"]):
        write_task(
            tmp_path / "tasks" / str(i),
            name=f"example/task{i}",
            dockerfile=f"FROM scratch\nRUN echo {source}\n",
        )
    config = RunConfig.model_validate(
        {
            "sandbox": {
                "providers": ["slurm"],
                "slurm": {
                    "partitions": [{"name": "cpu", "max_cpus": 32, "max_memory_mb": 65536}],
                    "shared_fs_dir": str(tmp_path / "cache"),
                    "build_concurrency": 2,
                    "build_cpus": 12,
                    "build_memory_mb": 40960,
                    "build_storage_mb": 10000,
                },
            }
        }
    )
    registry = ProviderRegistry(config)
    submitted, stopped = [], []
    active = 0
    peak = 0
    calls = []

    async def engine(config):
        return Path("/engine/python")

    async def submit(job, **resources):
        submitted.append(resources)
        assert json.loads((job.directory / "builder.json").read_text())["concurrency"] == 2

    async def prepared(self, job, directory, recipe):
        nonlocal active, peak
        calls.append(recipe.key)
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        assert (directory / "context/Dockerfile").is_file()
        (directory / "image.tar.gz").write_bytes(b"archive")
        return {"image": recipe.key, "size": 64}

    async def stop(job, *, cancel):
        stopped.append(cancel)

    monkeypatch.setattr(images, "engine", engine)
    monkeypatch.setattr(images, "_framework", lambda config, user: tmp_path)
    monkeypatch.setattr(images.Builder, "_prepared", prepared)
    monkeypatch.setattr(slurm_module.SlurmJob, "submit", submit)
    monkeypatch.setattr(slurm_module.SlurmJob, "stop", stop)
    try:
        for _ in range(2):
            tasks = load_tasks(tmp_path / "tasks")
            results = await _prepare_images(tasks, registry)
            assert [r.task for r in results if r.role == "solver"] == [
                str(t.spec.name) for t in tasks
            ]
    finally:
        await registry.close()
    assert peak == 2 and len(calls) == len(set(calls)) == 3 and stopped == [False]
    (request,) = submitted
    assert (request["cpus"], request["memory_mb"], request["storage_mb"]) == (12, 40960, 10000)


@pytest.mark.asyncio
async def test_builder_drains_before_handing_work_to_a_fresh_job(tmp_path, monkeypatch):
    config = provider().config.model_copy(update={"shared_fs_dir": str(tmp_path)})
    recipe = Recipe(key=PREPARED, source="solver-local")
    stopped = []

    async def engine(config):
        return Path("/engine/python")

    async def submit(job, **request):
        assert request["minutes"] == config.walltime_minutes

    async def stop(job, *, cancel):
        stopped.append((job, cancel))

    monkeypatch.setattr(images, "engine", engine)
    monkeypatch.setattr(slurm_module.SlurmJob, "submit", submit)
    monkeypatch.setattr(slurm_module.SlurmJob, "stop", stop)
    async with images.Builder(config) as builder:
        async with builder._allocation(recipe) as first:
            builder.started = asyncio.get_running_loop().time() - config.walltime_minutes * 60
            later = builder._allocation(recipe)
            pending = asyncio.create_task(later.__aenter__())
            await asyncio.sleep(0)
            assert not stopped and not pending.done()
        assert await pending is not first
        await later.__aexit__(None, None, None)
        assert stopped == [(first, False)]
    assert len(stopped) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("manager", ["slurm", "pbs", "lsf", "kubernetes"])
async def test_cpu_builder_prepares_mixed_gpu_tasks_without_relaxing_runs(
    tmp_path, monkeypatch, manager, capsys
):
    from tests.support import write_task

    from orbit.run.cli.tasks import _prepare_images, _prepare_only
    from orbit.run.tasksets.manifest import load_tasks

    root = tmp_path / "tasks"
    for model in ("H100", "B200"):
        write_task(
            root / model,
            name=f"example/{model.lower()}",
            config={
                "environment": {"gpus": 8, "gpu_types": [model], "memory_mb": 524288},
                "verifier": {"environment_mode": "separate"},
            },
        )
        (root / model / "tests/Dockerfile").write_text("FROM scratch\n")
    site = {
        "partitions": [{"name": "cpu", "max_cpus": 4, "max_memory_mb": 8192}],
        "shared_fs_dir": str(tmp_path / "cache"),
    }
    if manager == "kubernetes":
        site.update(namespace="default", shared_claim="private")
    config = RunConfig.model_validate({"sandbox": {"providers": [manager], manager: site}})
    builds = []

    async def build(self, recipe):
        builds.append(recipe.source)
        path = Path(self.config.shared_fs_dir) / images.archive(recipe.key)
        path.write_bytes(b"archive")
        return {"image": recipe.key, "size": 64}

    monkeypatch.setattr(images.Builder, "build", build)
    for _ in range(2):
        assert await _prepare_only(str(root), config) == 0, capsys.readouterr().err
    assert builds == ["solver-local", "verifier-local"]
    registry = ProviderRegistry(config)
    try:
        with pytest.raises(ProviderCapabilityError, match="no Provider"):
            await _prepare_images(load_tasks(root), registry)
    finally:
        await registry.close()


@pytest.mark.asyncio
async def test_cluster_prepare_rejects_a_vm_before_building_any_container(tmp_path, capsys):
    from tests.support import write_task

    from orbit.run.cli.tasks import _prepare_only

    root = tmp_path / "tasks"
    write_task(root / "a")
    vm = write_task(
        root / "b",
        name="example/vm",
        config={"environment": {"image": "ghcr.io/acme/vm-base:1"}},
        dockerfile=None,
    )
    (vm / "environment").mkdir(exist_ok=True)
    (vm / "environment/build.sh").write_text("echo vm\n")
    site = provider().config.model_copy(update={"shared_fs_dir": str(tmp_path / "cache")})
    config = RunConfig.model_validate({"sandbox": {"providers": ["slurm"], "slurm": site}})
    assert await _prepare_only(str(root), config) != 0
    assert "example/vm: slurm prepares Linux container images only" in capsys.readouterr().err
    assert not (tmp_path / "cache").exists()


@pytest.mark.asyncio
async def test_cuda_failure_on_a_second_node_rejects_the_allocation():
    from orbit.core.sandbox import GpuDevice
    from orbit.run.providers.cluster import provider as cluster_provider

    tested = []

    class Guest:
        def __init__(self, name):
            self.name = name

        async def exec(self, argv, **options):
            if argv[0] == "ldconfig":
                return 0, "", "", False
            if argv[0] == "nvidia-smi":
                return 0, f"GPU-{self.name}", "", False
            assert "cuLaunchKernel" in argv[-2] and argv[-1] == "1"
            tested.append(self.name)
            return int(self.name == "n1"), "", "cuInit failed", False

    nodes = ["n0", "n1"]
    ready = [
        job_module.StepReady(
            node=node,
            step="0",
            image="image",
            devices=(GpuDevice(id=f"GPU-{node}", model="H100", driver_version="535.161.08"),),
        )
        for node in nodes
    ]
    with pytest.raises(ProviderStartError, match="CUDA preflight failed on n1: cuInit failed"):
        await cluster_provider._gpu_allocation(
            [Guest(node) for node in nodes], ready, Resources(gpus=1), SimpleNamespace(), None
        )
    assert tested == nodes


def test_each_node_binds_existing_inputs_read_only(tmp_path):
    shared = tmp_path / "assets with spaces"
    node = {"asset_mounts": [{"source": str(shared), "target": "/data"}]}
    with pytest.raises(RuntimeError, match="same absolute path"):
        worker.asset_volumes(node)
    assert not shared.exists()
    shared.mkdir()
    assert worker.asset_volumes(node) == [f"--volume={shared}:/data:ro"]
    assert worker.asset_volumes({}) == []
