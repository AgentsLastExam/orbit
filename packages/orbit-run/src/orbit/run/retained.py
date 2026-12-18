"""Load, resume, reverify and save solvers retained by earlier episodes."""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from pathlib import Path

from orbit.core.config import (
    RunConfig,
    SandboxConfig,
)
from orbit.core.errors import (
    AgentUnsupportedError,
    ConfigError,
    ProviderCapabilityError,
    TaskDefinitionError,
)
from orbit.core.harness import Harness
from orbit.core.lock import (
    ResumedFrom,
    RunLock,
)
from orbit.core.result import ResultRecord, SandboxOutcome
from orbit.core.sandbox import (
    PreparedTaskImage,
    ResolvedImage,
    Sandbox,
    SandboxRequest,
    SandboxRole,
)
from orbit.core.taskspec import NetworkPolicy, VerificationMode
from orbit.core.trajectory import AtifTrajectory
from orbit.run.images import acquire_lock
from orbit.run.protocol.episode_protocol import (
    KeptSolver,
    Resume,
    ReverificationProtocol,
    SolverSnapshot,
    agent_episode,
)
from orbit.run.providers import ProviderRegistry, provider_named
from orbit.run.recording import atomic_write_json
from orbit.run.tasksets.manifest import ManifestTask


@dataclass(frozen=True)
class RetainedEpisode:
    """An earlier episode that kept its solver, running or as a snapshot, as its records hold
    it: what an episode of ``orbit reverify`` verifies in place of the Run's agent."""

    directory: Path
    result: ResultRecord
    lock: RunLock
    solver: SandboxOutcome
    """The solver it kept."""

    def protocol(
        self,
        task: ManifestTask,
        settings: RunConfig,
        providers: ProviderRegistry,
        gateway_url: str,
    ) -> ReverificationProtocol:
        """Verify the solver as its source episode kept it. A separate verifier can
        take artifacts from either a snapshot or a running solver."""
        handle, allocation = self.solver.handle, self.lock.resources
        assert handle is not None and allocation is not None
        solver: KeptSolver | SolverSnapshot
        if self.solver.outcome == "snapshotted":
            solver = SolverSnapshot(
                handle=handle,
                episode_id=self.result.episode_id,
                resolved_image=_recorded_image(self.lock),
                allocation=allocation.effective,
            )
        else:
            request = SandboxRequest(
                episode_id=self.result.episode_id,
                os=task.spec.os,
                role=(
                    SandboxRole.SHARED
                    if task.spec.verify.environment_mode is VerificationMode.SHARED
                    else SandboxRole.SOLVER
                ),
                retention="keep",
                prepared_image=task.prepared_image,
                resources=task.spec.resources,
                network=task.spec.solver_network,
                gateway_url=gateway_url or None,
                sudo=task.spec.resources.sudo,
                user=task.spec.image.user,
            )
            solver = KeptSolver(
                request, partial(attach_retained, handle, lock=self.lock, providers=providers)
            )
        return ReverificationProtocol(
            solver,
            self.directory,
            self.lock.sandbox,
            scored_round=self.result.scored_round,
            timeouts=settings.timeouts,
        )


def retained_source_episodes(source_run: Path) -> tuple[RetainedEpisode, ...]:
    """The episodes under ``source_run`` that kept their solver, running or as a snapshot."""
    source_run = source_run.expanduser().resolve()
    result_paths = (
        (source_run / "result.json",)
        if (source_run / "result.json").is_file()
        else (
            tuple(sorted(source_run.glob("*/result.json")))
            or tuple(sorted(source_run.glob("*/*/result.json")))
        )
    )
    episodes = []
    for result_path in result_paths:
        lock_path = result_path.with_name("lock.json")
        if not lock_path.is_file():
            continue
        result = ResultRecord.model_validate_json(result_path.read_text())
        lock = RunLock.model_validate_json(lock_path.read_text())
        retained = next(
            (
                sandbox
                for sandbox in result.sandboxes
                if "solver" in sandbox.roles
                and sandbox.outcome in {"retained", "snapshotted"}
                and sandbox.handle is not None
                # One kept as a failed stage left it holds the Task's stages and results.
                and not sandbox.unsanitized
            ),
            None,
        )
        if retained is not None:
            episodes.append(RetainedEpisode(result_path.parent, result, lock, retained))
    if not episodes:
        raise ValueError(f"no episode under {source_run} kept its solver or a snapshot of it")
    return tuple(episodes)


@dataclass(frozen=True)
class ContinuedEpisode:
    """The episode a Run continues, as its records hold it."""

    result: ResultRecord
    lock: RunLock
    trajectory: AtifTrajectory | None
    retained: SandboxOutcome | None
    """The solver it kept, or the snapshot of it; none where its native logs are restored."""
    handle: str | None
    native_logs: Path | None = None
    """Its copies of the Harness's logs, which a new solver is given in place of its own."""

    def require(self, name: str, recorded: object, current: object) -> None:
        if recorded != current:
            raise TaskDefinitionError(
                f"episode {self.result.episode_id} cannot be continued here: its {name} differs"
            )

    def require_keeper(self, task: ManifestTask) -> None:
        """Refuse a selection that gives the solver another Provider than the one that kept
        it, which alone holds its Sandbox or snapshot; restored native logs need none."""
        if self.retained is None:
            return
        resources = self.lock.resources
        kept = resources.effective.provider if resources else None
        if kept != task.provider:
            raise TaskDefinitionError(
                f"episode {self.result.episode_id} cannot be continued here: "
                f"{kept or 'no recorded Provider'} kept its solver, and sandbox.providers "
                f"selects {task.provider} for it"
            )


def load_continued_episode(
    episode_dir: Path,
    tasks: list[ManifestTask],
    settings: RunConfig,
    *,
    restore_native_logs: bool = False,
) -> ContinuedEpisode:
    """The native session an earlier episode left, with the solver it retained or, to
    ``restore_native_logs``, its copies of the Harness's logs, read before anything is
    selected or prepared for the Run that continues it."""
    if len(tasks) != 1 or settings.episodes != 1:
        raise ConfigError("--continue-from continues one episode of one Task")
    episode_dir = episode_dir.expanduser().resolve()
    trajectory_path = episode_dir / "trajectory.json"
    try:
        result = ResultRecord.model_validate_json((episode_dir / "result.json").read_text())
        lock = RunLock.model_validate_json((episode_dir / "lock.json").read_text())
        trajectory = (
            AtifTrajectory.model_validate_json(trajectory_path.read_text())
            if trajectory_path.is_file()
            else None
        )
    except (OSError, ValueError) as exc:
        raise TaskDefinitionError(f"{episode_dir} holds no complete episode: {exc}") from exc
    if restore_native_logs:
        if result.continuation is None:
            raise TaskDefinitionError(f"episode {result.episode_id} left no native session")
        # The episode's copies are its Harness's logs as its last sync found them.
        copies = episode_dir / "logs" / result.continuation.harness
        if not any(path.is_file() for path in copies.rglob("*")):
            raise TaskDefinitionError(
                f"episode {result.episode_id} kept no native logs to restore; a Run keeps "
                "them with logging.native_logs = 'debug'"
            )
        return ContinuedEpisode(result, lock, trajectory, None, None, copies)
    retained = next(
        (
            sandbox
            for sandbox in result.sandboxes
            if "solver" in sandbox.roles and sandbox.outcome in {"retained", "snapshotted"}
        ),
        None,
    )
    if result.continuation is None or retained is None or retained.handle is None:
        raise TaskDefinitionError(
            f"episode {result.episode_id} left no retained solver and native session"
        )
    if retained.unsanitized:
        # It holds the Task's stages, the verifier's output and the solution.
        raise TaskDefinitionError(
            f"episode {result.episode_id} kept its solver as a failed verifier stage left it, "
            "for debugging; no Run continues from it"
        )
    snapshot = (
        tasks[0].spec.verify.environment_mode is VerificationMode.SNAPSHOT
        and not settings.verification.skip
    )
    if retained.outcome == "retained" and (snapshot or tasks[0].validations):
        # Its verifier, or its first validation round, would boot from a snapshot of it,
        # whose save stops the kept solver.
        saving = "snapshot verification" if snapshot else "a validation round"
        raise TaskDefinitionError(
            f"episode {result.episode_id} kept its solver running, which {saving} "
            "would save and destroy; continue from a snapshot of it instead, kept with "
            "sandbox_retention.solver = 'snapshot'"
        )
    return ContinuedEpisode(result, lock, trajectory, retained, retained.handle)


def build_resume(
    continued: ContinuedEpisode,
    task: ManifestTask,
    settings: RunConfig,
    harness: Harness,
    providers: ProviderRegistry,
    message: str | None = None,
) -> Resume:
    """How this Run continues ``continued``, once its Task's images are prepared, telling
    the agent ``message`` in place of the Task's instruction where it is given."""
    result, lock, retained, handle = (
        continued.result,
        continued.lock,
        continued.retained,
        continued.handle,
    )
    assert result.continuation is not None
    if continued.native_logs is not None and not harness.session_in_logs:
        raise AgentUnsupportedError(
            f"{harness.name} keeps its native session outside its logs, which alone cannot "
            "continue it"
        )
    kept = retained is not None and retained.outcome == "retained"
    # The native session is read by the same program, in the Task's image as the earlier
    # agent left it or as the image is. A running Sandbox also keeps its resources, its
    # role and its desktop's resolution; a new one takes this Task's and Run's.
    recorded_and_current: dict[str, tuple[object, object]] = {
        "harness": (result.continuation.harness, harness.name),
        "CLI version": (lock.agent.version, harness.version()),
    }
    if lock.resources is None or lock.resources.effective.provider != "fleet":
        # On the Fleet, which prepares images on its Nodes, the control plane checks the
        # image's key as it hands the Sandbox over or boots the snapshot.
        recorded_and_current["prepared solver image"] = (
            lock.image.prepared_identity,
            task.prepared_image.prepared_identity if task.prepared_image is not None else None,
        )
    if kept:
        recorded_and_current |= {
            "resources": (
                lock.resources.requested if lock.resources is not None else None,
                task.spec.resources,
            ),
            "verification mode": (
                "verifier" in retained.roles,
                task.spec.verify.environment_mode is VerificationMode.SHARED,
            ),
        }
        desktop = lock.resources.effective.desktop_resolution if lock.resources else None
        if desktop is not None:
            recorded_and_current["desktop resolution"] = (desktop, settings.desktop_resolution)
    for name, (recorded, current) in recorded_and_current.items():
        continued.require(name, recorded, current)
    return Resume(
        source=ResumedFrom(
            episode_id=result.episode_id,
            retention=("native-logs" if retained is None else "keep" if kept else "snapshot"),
            handle=handle,
            continuation=result.continuation,
            message=message,
        ),
        trajectory=continued.trajectory,
        attach=(
            partial(attach_retained, handle, lock=lock, providers=providers)
            if kept and handle is not None
            else None
        ),
        native_logs=continued.native_logs,
    )


async def attach_retained(
    handle: str,
    request: SandboxRequest,
    *,
    lock: RunLock,
    providers: ProviderRegistry,
) -> Sandbox:
    assert lock.resources is not None
    allocation = lock.resources.effective
    try:
        # The Provider that kept it, as this Run configures it: the Fleet hands the Sandbox
        # over through the Run's own connection.
        provider = providers.get(allocation.provider)
    except ProviderCapabilityError as exc:
        raise TaskDefinitionError(f"unsupported retained sandbox handle: {handle}") from exc
    return await provider.attach_retained(handle, request, allocation, _recorded_image(lock))


def _recorded_image(lock: RunLock) -> ResolvedImage:
    return ResolvedImage(
        kind=lock.image.declaration.kind,
        prepared_identity=lock.image.prepared_identity,
        observed_identity=lock.image.observed_identity,
        observed_ref=lock.image.observed_ref,
    )


async def save_kept_solver(episode_dir: Path, settings: SandboxConfig | None = None) -> str:
    """Save the solver an episode kept running as a snapshot, destroy it, and record the
    snapshot as the episode's solver, so that ``--continue-from`` the episode boots from it
    in the same native session; the snapshot's handle. An episode already saved so names
    its snapshot again; a kept solver that a later episode continued, and so holds that
    episode's agent state, is refused, as continuing from it would be."""
    episode_dir = episode_dir.expanduser().resolve()
    path = episode_dir / "result.json"
    try:
        held = path.open()
    except OSError as exc:
        raise TaskDefinitionError(f"{episode_dir} holds no complete episode: {exc}") from exc
    with held:
        # One save of the episode at a time, by a lock on the result it rewrites: one that
        # waited reads what the first recorded.
        await acquire_lock(held)
        try:
            result = ResultRecord.model_validate_json(path.read_text())
            lock = RunLock.model_validate_json((episode_dir / "lock.json").read_text())
        except (OSError, ValueError) as exc:
            raise TaskDefinitionError(f"{episode_dir} holds no complete episode: {exc}") from exc
        index, kept = next(
            (
                (number, sandbox)
                for number, sandbox in enumerate(result.sandboxes)
                if "solver" in sandbox.roles
                and sandbox.outcome in {"retained", "snapshotted"}
                and sandbox.handle is not None
            ),
            (None, None),
        )
        if index is None or kept is None or kept.handle is None or lock.resources is None:
            raise TaskDefinitionError(f"episode {result.episode_id} kept no solver")
        if kept.outcome == "snapshotted":
            return kept.handle
        if kept.unsanitized:
            raise TaskDefinitionError(
                f"episode {result.episode_id} kept its solver as a failed verifier stage left "
                "it, for debugging; it is not saved for a continuation"
            )
        image = lock.image
        request = SandboxRequest(
            episode_id=result.episode_id,
            os=lock.task.os,
            role=SandboxRole.SHARED if "verifier" in kept.roles else SandboxRole.SOLVER,
            retention="keep",
            prepared_image=PreparedTaskImage(
                kind=image.declaration.kind,
                source="solver-local" if image.source == "local" else "external-ref",
                input_identity=image.input_identity,
                image_source_identity=image.image_source_identity,
                runtime_ref=image.runtime_ref,
                prepared_identity=image.prepared_identity,
                base_materials=image.base_materials,
                resolved_reference=image.resolved_reference,
                builder_identity=image.builder_identity,
            ),
            resources=lock.resources.requested,
            # As it was created: its Provider confines it by what it recorded then.
            network=(
                lock.sandbox.network
                if lock.sandbox is not None
                else NetworkPolicy(mode=lock.resources.effective.network_mode)
            ),
            sudo=lock.resources.effective.sudo,
            user=lock.sandbox.user if lock.sandbox is not None else image.declaration.user,
        )
        async with provider_named(kept.provider, settings) as provider:
            sandbox = await provider.attach_retained(
                kept.handle, request, lock.resources.effective, _recorded_image(lock)
            )
            holder = await agent_episode(sandbox, lock.task.os)
            if holder != result.episode_id:
                await sandbox.retain(roles=kept.roles, reason=kept.reason or "kept")
                raise ProviderCapabilityError(
                    f"{kept.handle} holds "
                    + (f"episode {holder}'s" if holder else "no recorded episode's")
                    + f" agent state, not {result.episode_id}'s: save the episode that continued it"
                )
            saved = await sandbox.snapshot(
                roles=kept.roles, reason="saved after the episode by orbit sandbox save"
            )
            sandboxes = list(result.sandboxes)
            sandboxes[index] = kept.model_copy(
                update={
                    "outcome": "snapshotted",
                    "handle": saved.handle,
                    "reason": saved.reason,
                    "cleanup_command": saved.cleanup_command,
                    "gpu_devices": saved.gpu_devices,
                }
            )
            atomic_write_json(path, result.model_copy(update={"sandboxes": tuple(sandboxes)}))
            # The snapshot is recorded first: one whose Sandbox outlives a failed removal still
            # names what the episode continues from.
            await sandbox.destroy()
            return saved.handle
