"""Each workload manager's jobs: the batch job the login node submits, an image's
preparation or an episode's, and the allocation Orbit holds in the job it runs in."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from orbit.core.config import (
    ClusterPartition,
    ClusterProviderConfig,
    KubernetesProviderConfig,
    KubernetesQueue,
    LSFProviderConfig,
    PBSProviderConfig,
    SlurmPartition,
    SlurmProviderConfig,
)
from orbit.run.providers.cluster.job import Allocation, CurrentAllocation, Job
from orbit.run.providers.cluster.kubernetes import KubernetesAllocation, KubernetesJob
from orbit.run.providers.cluster.lsf import LSFAllocation, LSFJob
from orbit.run.providers.cluster.pbs import PBSAllocation, PBSJob
from orbit.run.providers.cluster.slurm import SlurmAllocation, SlurmJob

#: By the cluster's configuration.
JOBS: dict[type[ClusterProviderConfig], type[SlurmJob | PBSJob | LSFJob | KubernetesJob]] = {
    SlurmProviderConfig: SlurmJob,
    PBSProviderConfig: PBSJob,
    LSFProviderConfig: LSFJob,
    KubernetesProviderConfig: KubernetesJob,
}
ALLOCATIONS: dict[type[ClusterProviderConfig], type[Allocation]] = {
    SlurmProviderConfig: SlurmAllocation,
    PBSProviderConfig: PBSAllocation,
    LSFProviderConfig: LSFAllocation,
    KubernetesProviderConfig: KubernetesAllocation,
}


def allows_cpu(config: ClusterProviderConfig, part: ClusterPartition) -> bool:
    if part.allow_cpu_jobs is not None:
        return part.allow_cpu_jobs
    return not part.max_gpus or all(p.max_gpus for p in config.partitions)


def compatible(parts: Sequence[ClusterPartition], gpus: int) -> tuple[ClusterPartition, ...]:
    """Keep one submission. A Slurm job has one QoS and constraint. A Kubernetes
    allocation reads its GPU model from the first equivalent queue in the manifest."""
    if not parts:
        return ()
    first = parts[0]
    if isinstance(first, SlurmPartition):
        return tuple(
            p
            for p in parts
            if isinstance(p, SlurmPartition)
            and (p.qos, p.constraint) == (first.qos, first.constraint)
        )
    if isinstance(first, KubernetesQueue):
        return tuple(p for p in parts if not gpus or p.gpu_model == first.gpu_model)
    return (first,)


def create_job(
    config: ClusterProviderConfig,
    partition: ClusterPartition,
    alternatives: tuple[ClusterPartition, ...] = (),
) -> Job:
    return JOBS[type(config)](config, partition, alternatives)  # type: ignore[arg-type]


def spans_nodes(config: ClusterProviderConfig) -> bool:
    """Whether one of the cluster's Sandboxes may span several nodes of its job."""
    return JOBS[type(config)].spans_nodes


def schedules_disk(config: ClusterProviderConfig) -> bool:
    """Whether the cluster's jobs ask for room on their nodes' own disks."""
    return JOBS[type(config)].schedules_disk


async def preflight(config: ClusterProviderConfig, partitions: Sequence[ClusterPartition]) -> None:
    """Check, from the login node, that the cluster runs ``partitions``' jobs."""
    await JOBS[type(config)].preflight(config, partitions)


def current_allocation(
    config: ClusterProviderConfig,
    *,
    cpus: int,
    memory_mb: int,
    gpus: int,
    walltime_minutes: int,
    started_at: datetime,
) -> CurrentAllocation:
    """The job this process runs in (:meth:`CurrentAllocation.from_environment`)."""
    return CurrentAllocation.from_environment(
        ALLOCATIONS[type(config)],
        config,
        cpus=cpus,
        memory_mb=memory_mb,
        gpus=gpus,
        walltime_minutes=walltime_minutes,
        started_at=started_at,
    )


def create_allocation(config: ClusterProviderConfig, current: CurrentAllocation) -> Allocation:
    return ALLOCATIONS[type(config)](config, current)
