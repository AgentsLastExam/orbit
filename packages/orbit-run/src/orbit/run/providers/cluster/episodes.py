"""Episodes run as batch jobs: what the login node's dispatcher and each of an episode's jobs
say to each other, through the job's private directory below the cache.

The dispatcher writes the job's input, ``episode.json``, and the Host's credentials for it,
``credentials.env``, and submits the job. The job runs the whole episode on its first node
and writes its outcome, ``outcome.json``, last: the episode's result, in the Run's
directory, or a continuation, ``continuation.json``, when the job's wall time came first
and the episode goes on in the next job. A confirmed preemption can recover the most
recent durable submission.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from orbit.core.config import ClusterProviderConfig, KubernetesProviderConfig, RunConfig
from orbit.core.episode import EpisodeContinuation
from orbit.core.errors import ProviderCapabilityError, ProviderStartError
from orbit.core.result import FailureInfo, ResultRecord
from orbit.core.verdict import Status
from orbit.run.checkpoints import Checkpoints
from orbit.run.providers.cluster.job import Job, cache, exists, read, tail, write
from orbit.run.providers.cluster.managers import create_job
from orbit.run.providers.cluster.provider import ClusterProvider, EpisodeJob
from orbit.run.secrets import BUILD_ENV

SPEC = "episode.json"
CREDENTIALS = "credentials.env"
OUTCOME = "outcome.json"
CONTINUATION = "continuation.json"
#: How long a job's last files may take to show on the login node after it ends.
SETTLE_SEC = 90
#: How often the dispatcher looks at a job, and says why one still waits in the queue.
POLL_SEC = 5
NOTICE_SEC = 600


class EpisodeJobSpec(BaseModel):
    """What one job of an episode runs: the episode, as the dispatcher prepared it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_dir: str
    episode_id: str
    task: str
    """The Task's folder, on the shared file system, as the dispatcher loaded it."""
    task_digest: str
    """Its content, which the job checks before it runs anything."""
    config: dict[str, Any]
    """The Run's effective configuration."""
    auth_root: str
    """The dispatcher's checkout-local subscription logins, which the job's Gateway uses, and
    refreshes, in place on the shared file system."""
    provenance: dict[str, Any]
    """What the dispatcher observed before the episode: the Task's source, the agent (with
    the preset and authentication its configuration chose), the Gateway's limits; the job
    observes its own engine."""
    prepared: dict[str, Any]
    """The prepared solver, verifier and validation images, by role."""
    validation_rounds: int
    validations: int
    """How many times its Sandboxes plan to validate, as the dispatcher planned them."""
    case: str | None = None
    """The calibration case the oracle runs in place of the Run's agent, in an episode that
    calibrates the Task."""
    reverifies: str | None = None
    """The earlier episode's directory whose kept solver an episode of ``orbit reverify``
    verifies in place of the Run's agent."""
    cpus: int
    memory_mb: int
    gpus: int
    nodes: int
    walltime_minutes: int
    continuation: str | None = None
    """The previous job's continuation, copied into this job's directory."""
    continue_from: str | None = None
    """The earlier episode's directory whose kept solver and session this one continues."""
    message: str | None = None
    """What the continued agent is told in place of the Task's instruction, where the Run
    gave it a message."""
    restore_native_logs: bool = False
    """Whether this episode continues in a new solver given the earlier one's native logs."""

    def can_recover(self, site: ClusterProviderConfig) -> bool:
        return (
            site.recover_preemptions
            and self.nodes == 1
            and self.case is None
            and self.reverifies is None
        )


class _Interrupted(ProviderStartError):
    def __init__(self, job: Job, reason: str, observed: datetime) -> None:
        super().__init__(f"{job.job_label} ended ({reason}) before the episode did")
        self.observed = observed
        self.reason = reason


class Outcome(BaseModel):
    """What a job did, written last."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["result", "continuation", "error"]
    message: str = ""


def write_private(path: Path, data: str) -> None:
    """Write ``data`` that only this account may read."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as file:
        file.write(data)


def credentials(
    env_file: Path | None, names: dict[str, str], *, required: tuple[str | None, ...] = ()
) -> str:
    """The Host's credentials an episode's job needs, as a ``.env``: the Run's ``.env``, with
    the credentials set in this process's environment, which win over it as they do here."""
    lines = env_file.read_text().splitlines() if env_file is not None else []
    lines += [f"{name}={value}" for name, value in sorted(names.items())]
    # Episodes run prepared images. Keep build and search keys off the compute
    # node unless the Run explicitly needs them.
    skip = (BUILD_ENV | {"ORBIT_SERPER_API_KEY", "ORBIT_TAVILY_API_KEY"}).difference(required)
    return "".join(line + "\n" for line in lines if line.partition("=")[0].strip() not in skip)


class Dispatcher:
    """Run each attempt of an episode as one batch job, or a chain of them where each job's
    wall time comes before the episode ends, and wait for its outcome."""

    def __init__(self, config: ClusterProviderConfig, python: Path) -> None:
        self.config = config
        self.python = python

    def pending(self, run_dir: Path, episode_id: str) -> Path | None:
        """The private job directory is durable. The Run stores only its opaque name."""
        if isinstance(self.config, KubernetesProviderConfig):
            return run_dir / f".{episode_id}.job"
        return None

    def _stage(
        self,
        spec: EpisodeJobSpec,
        size: EpisodeJob,
        secrets: str,
        continuation: str | None,
        marker: Path | None,
    ) -> Job:
        job = create_job(self.config, size.partition, size.alternatives)
        job.stage({}, name="stage.json")
        write_private(job.directory / CREDENTIALS, secrets)
        current = spec.model_copy(
            update={
                "continuation": CONTINUATION if continuation is not None else None,
                "cpus": size.cpus,
                "memory_mb": size.memory_mb,
                "gpus": size.gpus,
                "nodes": size.nodes,
            }
        )
        if continuation is not None:
            write_private(job.directory / CONTINUATION, continuation)
            if current.can_recover(self.config):
                # The successor may be preempted before its engine even starts.
                saved = EpisodeContinuation.model_validate_json(continuation)
                if saved.turn.verifier_ready or saved.turn.began == "round":
                    Checkpoints(job.directory).save(saved)
        write(job.directory / SPEC, current.model_dump_json().encode())
        if marker:
            # Publish the successor before the previous job can be collected.
            write(marker, job.name.encode())
        return job

    async def attempt(
        self,
        spec: EpisodeJobSpec,
        size: EpisodeJob,
        secrets: str,
        *,
        stages: dict[str, EpisodeJob] | None = None,
    ) -> None:
        """Watch one attempt, reconnecting to its current Kubernetes job after a crash."""
        marker = self.pending(Path(spec.run_dir), spec.episode_id)
        if marker is None:
            await self._dispatch(spec, size, secrets, stages, None)
            return
        with marker.with_suffix(".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ProviderStartError(f"another submitter owns {spec.episode_id}") from exc
            try:
                await self._dispatch(spec, size, secrets, stages, marker)
            except asyncio.CancelledError:
                marker.unlink(missing_ok=True)
                raise

    async def _dispatch(
        self,
        spec: EpisodeJobSpec,
        solver: EpisodeJob,
        secrets: str,
        stages: dict[str, EpisodeJob] | None,
        marker: Path | None,
    ) -> None:
        started = datetime.now(UTC)
        size = solver
        later = False
        submitted = False
        if marker and (name := read(marker)):
            if not re.fullmatch("orbit-[0-9a-f]{32}", name):
                raise ProviderStartError("invalid pending Kubernetes job name")
            directory = cache(self.config) / name
            saved = read_spec(directory)
            if (saved.episode_id, saved.task_digest, saved.run_dir, saved.config) != (
                spec.episode_id,
                spec.task_digest,
                spec.run_dir,
                spec.config,
            ):
                raise ProviderStartError(
                    "pending Kubernetes job belongs to a different episode or configuration"
                )
            later = saved.continuation is not None
            size = next(
                item
                for item in (solver, *(stages or {}).values())
                if (item.cpus, item.memory_mb, item.gpus, item.nodes)
                == (saved.cpus, saved.memory_mb, saved.gpus, saved.nodes)
            )
            job = create_job(self.config, size.partition, size.alternatives)
            job.name, job.directory = name, directory
            if read(directory / "submitting"):
                # An uncertain submission must never launch a second copy.
                job.id = name
                submitted = True
        else:
            job = self._stage(spec, size, secrets, None, marker)
        while True:
            ended = False
            successor = None
            completed = False
            try:
                if not submitted:
                    await job.submit(
                        cpus=size.cpus,
                        memory_mb=size.memory_mb,
                        gpus=size.gpus,
                        minutes=spec.walltime_minutes,
                        nodes=size.nodes,
                        storage_mb=size.storage_mb,
                        argv=[str(self.python), "-I", "-m", "orbit.run.cli", "episode-job", "."],
                    )
                try:
                    outcome = await self._outcome(
                        job, None if later else self.config.queue_timeout_sec
                    )
                except _Interrupted as loss:
                    if exists(Path(spec.run_dir) / spec.episode_id / "result.json"):
                        completed = True
                        return
                    checkpoint = Checkpoints(job.directory).recover(spec.episode_id, loss.observed)
                    if checkpoint is None:
                        raise
                    ended = True
                    continuation = checkpoint.model_dump_json()
                    logging.getLogger("orbit.execution").warning(
                        "recovering a submitted episode after %s from %s (round %s)",
                        loss.reason,
                        checkpoint.turn.began,
                        checkpoint.turn.round,
                        extra={"orbit_data": {"job": job.id, "episode": spec.episode_id}},
                    )
                else:
                    ended = True
                    if outcome.kind != "continuation":
                        completed = outcome.kind == "result"
                        if outcome.kind == "error":
                            _lost(spec, started, outcome.message, "ProviderStartError")
                        return
                    continuation = (job.directory / CONTINUATION).read_text()
                if stages:
                    turn = EpisodeContinuation.model_validate_json(continuation).turn
                    size = stages.get(turn.began, solver) if turn.verifier_ready else solver
                successor = self._stage(spec, size, secrets, continuation, marker)
                later = True
            except ProviderStartError as error:
                _lost(spec, started, str(error), type(error).__name__)
                return
            finally:
                if marker and successor is None:
                    marker.unlink(missing_ok=True)
                # stop removes the private job directory. Remember its exports first,
                # but release them only after the scheduler confirms shutdown.
                abandoned = None
                if successor is None and not completed and spec.can_recover(self.config):
                    try:
                        abandoned = Checkpoints(job.directory).load(spec.episode_id)
                    except ProviderStartError as error:
                        logging.getLogger("orbit.execution").warning(
                            "cannot identify abandoned snapshots for %s: %s", job.id, error
                        )
                try:
                    await asyncio.shield(job.stop(cancel=not ended))
                except ProviderStartError as error:
                    logging.getLogger("orbit.execution").warning(
                        "an episode's job did not end cleanly; its directory stays",
                        extra={"orbit_data": {"job": job.id, "error": str(error)}},
                    )
                else:
                    if abandoned is not None:
                        await self._reap(spec, abandoned)
            job = successor
            submitted = False

    async def _reap(self, spec: EpisodeJobSpec, saved: EpisodeContinuation) -> None:
        """Release intermediate exports and honor retention for the final solver."""
        provider = ClusterProvider(self.config)
        snapshots = saved.superseded
        final = saved.turn.verifier_ready and saved.turn.began == "verifying"
        if saved.snapshot and (
            not final or RunConfig.model_validate(spec.config).sandbox_retention.solver == "destroy"
        ):
            snapshots = (*snapshots, saved.snapshot)
        for snapshot in snapshots:
            if snapshot.episode_id != spec.episode_id or snapshot.provider != provider.name:
                continue
            try:
                await provider.destroy_retained(snapshot.handle)
            except (OSError, ProviderCapabilityError) as error:
                logging.getLogger("orbit.execution").warning(
                    "could not release snapshot %s: %s", snapshot.handle, error
                )

    async def _outcome(self, job: Job, queue_timeout: int | None) -> Outcome:
        """Wait for ``job``'s outcome; ``queue_timeout`` seconds at most in the queue."""
        loop = asyncio.get_running_loop()
        submitted = noticed = loop.time()
        gone: float | None = None
        observed = datetime.now(UTC)
        logger = logging.getLogger("orbit.execution")
        while True:
            if exists(job.directory / OUTCOME):
                return Outcome.model_validate_json(read(job.directory / OUTCOME))
            state = await job.state() if gone is None else ""
            if not state:
                if gone is None:
                    observed = datetime.now(UTC)
                    gone = loop.time()
                if loop.time() - gone > SETTLE_SEC:
                    ended = await job.ended()
                    if exists(job.directory / OUTCOME):
                        return Outcome.model_validate_json(read(job.directory / OUTCOME))
                    if self.config.recover_preemptions and ended in ("PREEMPTED", "NODE_FAIL"):
                        raise _Interrupted(job, ended, observed)
                    raise ProviderStartError(
                        f"{job.job_label} ended ({ended or 'gone'}) before the "
                        f"episode did: {tail(job.directory / 'job.log')}"
                    )
            elif state == "PENDING":
                if queue_timeout is not None and loop.time() - submitted > queue_timeout:
                    raise ProviderStartError(
                        f"{job.job_label} waited {queue_timeout} s in the queue"
                    )
                if loop.time() - noticed > NOTICE_SEC:
                    noticed = loop.time()
                    logger.info(
                        "an episode's job waits in the queue",
                        extra={"orbit_data": {"job": job.id, "why": await job.pending_reason()}},
                    )
            await asyncio.sleep(POLL_SEC)


def _lost(spec: EpisodeJobSpec, started: datetime, message: str, error: str) -> None:
    """Record an attempt whose job ended without its result as the episode's failure, unless
    it wrote one after all."""
    episode = Path(spec.run_dir) / spec.episode_id
    episode.mkdir(parents=True, exist_ok=True)
    if (episode / "result.json").is_file():
        return
    record = ResultRecord(
        episode_id=spec.episode_id,
        status=Status.ENV_ERROR,
        failure=FailureInfo(error_type=error, message=message),
        started_at=started,
        finished_at=datetime.now(UTC),
        verification_skipped=RunConfig.model_validate(spec.config).verification.skip,
    )
    (episode / "result.json").write_text(record.model_dump_json(indent=2))


def read_spec(directory: Path) -> EpisodeJobSpec:
    return EpisodeJobSpec.model_validate(json.loads((directory / SPEC).read_text()))


def finish(
    directory: Path, kind: Literal["result", "continuation", "error"], message: str = ""
) -> None:
    """Write the job's outcome, last, as the dispatcher waits for it."""
    partial = directory / f".{OUTCOME}.part"
    partial.write_text(Outcome(kind=kind, message=message).model_dump_json())
    partial.replace(directory / OUTCOME)
