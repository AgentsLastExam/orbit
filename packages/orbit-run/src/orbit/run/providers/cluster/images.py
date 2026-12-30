"""Images prepared on the cluster, as its login node has no container runtime.

A Task's image is pulled, or built from its context, the framework layer is added, and the
result is saved below the shared cache under a key of everything that went into it, by a job
shared by the Run on a compute node, which runs the worker with the engine's Python
([`engine`](engine.py)). Every episode's job loads it from there.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import math
import os
import shutil
import tempfile
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from orbit.core.config import ClusterPartition, ClusterProviderConfig, KubernetesQueue
from orbit.core.errors import ProviderStartError, TaskDefinitionError
from orbit.core.sandbox import ImageKind, PreparedTaskImage
from orbit.run.framework import (
    container_framework,
    framework_identity,
    stage_container_framework,
)
from orbit.run.image_recipes import Recipe
from orbit.run.images import acquire_lock
from orbit.run.providers.cluster.engine import engine, publish
from orbit.run.providers.cluster.job import IMAGES, Job, cache, read, tail, write
from orbit.run.providers.cluster.managers import allows_cpu, compatible, create_job, schedules_disk
from orbit.run.secrets import stage_build_secrets

#: Default build allocation, capped by the first eligible pool.
BUILD_CPUS = 8
BUILD_MEMORY_MB = 32768
#: Beyond a build's own limit, for the pull of its base, the framework layer and the save.
BUILD_MARGIN_MINUTES = 30
#: How long after a job ends what it wrote last may take to show on the login node.
NFS_SETTLE_SEC = 90
#: Below the cache: the framework layer's files, staged once per framework.
FRAMEWORK = "framework"


def archive(key: str) -> str:
    """Where below the cache the image ``key`` names is saved."""
    return f"{IMAGES}/{key.removeprefix('sha256:')}.tar.gz"


def build_partitions(config: ClusterProviderConfig) -> tuple[ClusterPartition, ...]:
    """Pick the first fitting build size, then all pools accepting that same request."""
    pools = [
        p
        for p in config.partitions
        if (config.build_queue is None or p.name == config.build_queue)
        and (
            config.build_gpus
            or allows_cpu(config, p)
            or (config.build_queue and p.allow_cpu_jobs is not False)
        )
        and (not isinstance(p, KubernetesQueue) or p.min_gpus <= config.build_gpus)
        and (config.build_cpus or 1) <= p.max_cpus
        and (config.build_memory_mb or 1) <= p.max_memory_mb
        and config.build_gpus <= p.max_gpus
    ]
    if not pools:
        raise ProviderStartError(
            "no configured cluster queue accepts the requested build resources"
        )
    cpus, memory = _resources(config, pools[0])
    return compatible(
        [p for p in pools if p.max_cpus >= cpus and p.max_memory_mb >= memory], config.build_gpus
    )


def _resources(config: ClusterProviderConfig, part: ClusterPartition) -> tuple[int, int]:
    return (
        config.build_cpus or min(BUILD_CPUS, part.max_cpus),
        config.build_memory_mb or min(BUILD_MEMORY_MB, part.max_memory_mb),
    )


def recorded(config: ClusterProviderConfig, image: PreparedTaskImage) -> dict[str, object] | None:
    """What the cache records of ``image``, if it still holds it as it was prepared."""
    record = cache(config) / IMAGES / f"{image.input_identity.removeprefix('sha256:')}.json"
    try:
        prepared = json.loads(record.read_text())
    except (OSError, ValueError):
        return None
    if prepared.get("image") != image.prepared_identity:
        return None
    return prepared if (cache(config) / image.runtime_ref).is_file() else None


def link_archive(config: ClusterProviderConfig, image: PreparedTaskImage, target: Path) -> bool:
    """Pin the exact prepared archive in a private snapshot directory.

    A rebuild replaces the archive and its record under the recipe lock. Never
    wait for the builder during a handoff. The worker can save its own copy.
    """
    key = image.input_identity.removeprefix("sha256:")
    if image.runtime_ref != archive(key):
        return False
    try:
        source = cache(config) / image.runtime_ref
        with (source.parent / f"{key}.lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            if recorded(config, image) is None or source.is_symlink():
                return False
            os.link(source, target, follow_symlinks=False)
    except OSError:
        return False
    return True


def loaded_mb(config: ClusterProviderConfig, image: PreparedTaskImage) -> int:
    """What ``image`` takes in a node's store once loaded, as its preparation measured."""
    record = recorded(config, image)
    if record is None:
        raise ProviderStartError(f"the cluster cache holds no image {image.prepared_identity}")
    return -(-int(record["size"]) >> 20)  # type: ignore[call-overload]


async def prepare(
    config: ClusterProviderConfig, recipe: Recipe, builder: Builder | None = None
) -> tuple[PreparedTaskImage, bool]:
    """The image ``recipe`` describes, prepared once per key, and whether an earlier
    preparation had prepared it."""
    key = recipe.key.removeprefix("sha256:")
    images = cache(config) / IMAGES
    images.mkdir(mode=0o700, parents=True, exist_ok=True)
    record = images / f"{key}.json"
    with (images / f"{key}.lock").open("a") as lock:
        await acquire_lock(lock)
        try:
            try:
                prepared = json.loads(record.read_text())
            except (OSError, ValueError):
                prepared = None
            # A disk a job asks for counts its images, whose size an older record lacks.
            reused = (
                prepared is not None
                and (cache(config) / archive(recipe.key)).is_file()
                and ("size" in prepared or not schedules_disk(config))
            )
            if not reused:
                # A replacement archive must never inherit a stale record on cancellation.
                record.unlink(missing_ok=True)
                result = await builder.build(recipe) if builder else await _prepare(config, recipe)
                prepared = result | {"user": recipe.user}
                write(record, json.dumps(prepared).encode())
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    assert prepared is not None
    return (
        PreparedTaskImage(
            kind=ImageKind.CONTAINER,
            source=recipe.source,
            arch=config.architecture,
            input_identity=recipe.key,
            image_source_identity=recipe.source_identity,
            runtime_ref=archive(recipe.key),
            prepared_identity=str(prepared["image"]),
            resolved_reference=recipe.reference,
        ),
        reused,
    )


async def _prepare(config: ClusterProviderConfig, recipe: Recipe) -> dict[str, object]:
    async with Builder(config) as builder:
        return await builder.build(recipe)


class Builder:
    """One lazily submitted allocation per preparation pass. Each cache miss owns its
    own directory. Only the worker's local layer store is shared across recipes."""

    def __init__(self, config: ClusterProviderConfig) -> None:
        self.config = config
        self.job: Job | None = None
        self.lock = asyncio.Lock()
        self.idle = asyncio.Event()
        self.idle.set()
        self.active = 0
        self.started: float | None = None
        self.queued = 0.0
        self.poll = asyncio.Lock()
        self.checked = 0.0
        self.state = ""

    async def __aenter__(self) -> Builder:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self._stop(cancel=exc_type is not None)

    async def _stop(self, *, cancel: bool) -> None:
        if job := self.job:
            self.job = None
            try:
                await asyncio.shield(job.stop(cancel=cancel))
            except ProviderStartError as error:
                logging.getLogger("orbit.execution").warning(
                    "an image preparation job did not end cleanly",
                    extra={"orbit_data": {"job": job.id, "error": str(error)}},
                )

    @asynccontextmanager
    async def _allocation(self, recipe: Recipe) -> AsyncIterator[Job]:
        config = self.config
        loop = asyncio.get_running_loop()
        minutes = min(
            config.walltime_minutes, math.ceil(recipe.timeout_sec / 60) + BUILD_MARGIN_MINUTES
        )
        async with self.lock:
            # Drain before a later recipe would run into the scheduler's deadline.
            elapsed = (loop.time() - self.started) if self.started is not None else 0
            if self.job and elapsed + minutes * 60 > config.walltime_minutes * 60:
                await self.idle.wait()
                await self._stop(cancel=False)
            if self.job is None:
                pools = build_partitions(config)
                cpus, memory = _resources(config, pools[0])
                interpreter = await engine(config)
                self.job = create_job(config, pools[0], pools[1:])
                self.job.stage({"concurrency": config.build_concurrency}, name="builder.json")
                self.started = None
                await self.job.submit(
                    cpus=cpus,
                    memory_mb=memory,
                    gpus=config.build_gpus,
                    storage_mb=config.build_storage_mb or 0,
                    minutes=config.walltime_minutes,
                    argv=[str(interpreter), "-I", "worker.py", "prepare"],
                )
                self.queued = loop.time()
                self.checked = 0.0
            job = self.job
            self.active += 1
            self.idle.clear()
        try:
            yield job
        finally:
            self.active -= 1
            if not self.active:
                self.idle.set()

    async def build(self, recipe: Recipe) -> dict[str, object]:
        arch = self.config.architecture
        body, tail_lines = container_framework(
            user=recipe.user, keep_alive=recipe.keep_alive, multinode=recipe.multinode, arch=arch
        )
        bundle = await asyncio.to_thread(_framework, self.config, recipe.user)
        async with self._allocation(recipe) as job:
            directory = job.directory / uuid.uuid4().hex
            directory.mkdir(mode=0o700)
            spec = dict(
                key=recipe.key.removeprefix("sha256:"),
                reference=recipe.reference,
                build_secrets=recipe.build_secrets,
                budget_sec=recipe.timeout_sec + BUILD_MARGIN_MINUTES * 60,
                architecture=arch.value,
                framework=dict(bundle=str(bundle), body=body, tail=tail_lines),
            )
            write(directory / "recipe.json", json.dumps(spec).encode())
            if recipe.context is not None:
                await asyncio.to_thread(
                    shutil.copytree,
                    recipe.context,
                    directory / "context",
                    symlinks=True,
                    ignore=recipe.ignore,
                )
            with stage_build_secrets(directory, recipe.build_secrets):
                write(job.directory / (directory.name + ".ready"), b"ready")
                result = await self._prepared(job, directory, recipe)
            # Only the lock holder publishes. A cancelled worker can finish saving
            # its own temporary file without overwriting a concurrent Run's archive.
            target = cache(self.config) / archive(recipe.key)
            target.parent.mkdir(mode=0o700, exist_ok=True)
            (directory / "image.tar.gz").replace(target)
            return result

    async def _prepared(self, job: Job, directory: Path, recipe: Recipe) -> dict[str, object]:
        loop = asyncio.get_running_loop()
        ended: float | None = None
        while True:
            if prepared := read(directory / "prepared"):
                self.started = self.started or loop.time()
                return dict(json.loads(prepared))
            if error := read(directory / "error") or read(job.directory / "error"):
                what = recipe.reference or "the Task's image"
                build = json.loads(read(directory / "failed") or "null") == "build"
                failure = TaskDefinitionError if build else ProviderStartError
                raise failure(
                    f"{job.job_label} could not prepare {what}: {error}\n"
                    + (tail(directory / "build.log") or tail(job.directory / "job.log"))
                )
            # One scheduler query for the whole builder per poll interval.
            async with self.poll:
                if ended is None and (not self.checked or loop.time() - self.checked >= 2):
                    self.state = await job.state()
                    self.checked = loop.time()
                state = self.state if ended is None else ""
            if state == "RUNNING":
                self.started = self.started or loop.time()
            if not state:
                # The final writes can take a minute to reach another NFS client.
                ended = loop.time() if ended is None else ended
                if loop.time() - ended > NFS_SETTLE_SEC:
                    raise ProviderStartError(
                        f"{job.job_label} ended before it prepared the image: "
                        + tail(job.directory / "job.log")
                    )
            limit = self.config.queue_timeout_sec
            if (
                self.started is None
                and state == "PENDING"
                and limit is not None
                and loop.time() - self.queued > limit
            ):
                raise ProviderStartError(f"{job.job_label} timed out during queueing")
            await asyncio.sleep(2)


def _framework(config: ClusterProviderConfig, user: str) -> Path:
    """Publish the two named build contexts together, apart from older expanded caches."""
    root = cache(config) / FRAMEWORK
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    arch = config.architecture
    identity = framework_identity(user=user, vm=False, arch=arch).removeprefix("sha256:")
    staged = root / f"{identity}.bundle"
    with (root / f"{identity}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not staged.is_dir():
            with tempfile.TemporaryDirectory() as tmp:
                context = Path(tmp) / "context"
                source = stage_container_framework(context, arch)
                publish(staged, {"context": context, "python": source})
    return staged
