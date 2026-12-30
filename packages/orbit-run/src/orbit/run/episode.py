"""Running one episode.

The smallest thing that can produce a verdict: lease a sandbox, hand the task to the
episode protocol, map whatever comes back to the shared status taxonomy, and write the
episode's traces and artifacts.

Error mapping lives here rather than in the protocol on purpose. The protocol should
raise what actually went wrong and let one place decide what that means for a result,
so `task_error` means the same thing for every Task.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import json
import logging
import shutil
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Literal

from orbit.core.capability import unmet
from orbit.core.config import LoggingPolicy, SandboxRetentionConfig, VerificationConfig
from orbit.core.episode import ArtifactSink, Budget, EpisodeContext, EpisodeContinuation, Phase
from orbit.core.errors import (
    AgentError,
    AgentRefusalError,
    BudgetExceededError,
    ConfigError,
    EnvironmentError_,
    MemoryExhaustedError,
    PhaseTimeoutError,
    ProviderCapabilityError,
    ResourceExhaustedError,
    RetentionFinalizationError,
    SandboxHandOff,
    StorageExhaustedError,
    TaskDefinitionError,
    TaskError,
)
from orbit.core.harness import EffectiveAgentResources, HarnessSession
from orbit.core.ids import task_component
from orbit.core.lock import AssetProvenance, LimitTermination, RunLock
from orbit.core.result import FailureInfo as ResultFailureInfo
from orbit.core.result import PhaseTiming, ResultRecord, SandboxOutcome
from orbit.core.sandbox import (
    DesktopResolution,
    Identity,
    Provider,
    RetainedSandbox,
    Sandbox,
    SandboxRequest,
    SandboxRole,
)
from orbit.core.task import ResolvedVariables, Stage, Task
from orbit.core.taskspec import (
    NetworkMode,
    NetworkPolicy,
    OperatingSystem,
    Resources,
    TaskSpec,
    VerificationMode,
    WebSearch,
)
from orbit.core.trace import ExecutionFailure, PhaseFinished, PhaseStarted
from orbit.core.verdict import FINAL_STATUSES, Status, Verdict
from orbit.run import artifact_files, guestd
from orbit.run.assets import observe_task_assets
from orbit.run.checkpoints import Checkpoints
from orbit.run.gateway.server import Gateway
from orbit.run.gateway.session import GatewaySession, Limits, SessionRegistry
from orbit.run.gpu import GpusBusy
from orbit.run.protocol.episode_protocol import SETUP_TIMEOUT_SEC, EpisodeProtocol, HandedOff
from orbit.run.provenance import ProvenanceInputs, build_lock, judge_provenance
from orbit.run.providers import ProviderRegistry
from orbit.run.recording import EpisodeRecording, Redactor
from orbit.run.subscription import SubscriptionCredential
from orbit.run.task_images import (
    prepare_task_image,
    prepare_validation_image,
    prepare_verifier_image,
    resolve_image_kinds,
)
from orbit.run.verification import (
    judge_endpoints,
    open_judge_sessions,
    resolve_judge_subscription,
)
from orbit_verify import JudgeInvocation

__all__ = ["EpisodeResult", "check_retention", "run_episode", "run_episode_with_retries"]

#: Which status an error class implies. Order matters: the first match wins, so
#: subclasses must precede their bases.
_STATUS_BY_ERROR: tuple[tuple[type[BaseException], Status], ...] = (
    (PhaseTimeoutError, Status.TIMEOUT),
    (BudgetExceededError, Status.BUDGET_EXCEEDED),
    (AgentRefusalError, Status.REFUSED),
    (AgentError, Status.AGENT_ERROR),
    (TaskError, Status.TASK_ERROR),
    (MemoryExhaustedError, Status.MEMORY_EXHAUSTED),
    (StorageExhaustedError, Status.STORAGE_EXHAUSTED),
    (EnvironmentError_, Status.ENV_ERROR),
)


def status_for(error: BaseException, *, agents: bool = True) -> Status:
    """Map a raised error to the status a result should carry.

    A Sandbox lost to memory or storage is the agent's result only where ``agents``, that
    is, the Sandbox the agent ran in, from its phase on; elsewhere the code that ran there
    was the Task's.
    """
    if isinstance(error, ResourceExhaustedError) and not agents:
        return Status.TASK_ERROR
    for error_type, status in _STATUS_BY_ERROR:
        if isinstance(error, error_type):
            return status
    return Status.ENV_ERROR


@dataclass
class EpisodeResult:
    """One episode's outcome and where its evidence landed."""

    episode_id: str
    verdict: Verdict
    run_dir: Path
    duration_sec: float
    record: ResultRecord
    lock: RunLock | None = None
    """Absent when the caller asked for no provenance, or the episode never provisioned."""


async def run_episode_with_retries(
    execute: Callable[[], Awaitable[EpisodeResult]],
    *,
    retries: int,
    on_retry: Callable[[EpisodeResult, int, int], None] | None = None,
) -> EpisodeResult:
    """Keep one final episode result and archive superseded failed executions."""
    if retries < 0:
        raise ValueError("episode retries must be non-negative")
    for attempt in range(retries + 1):
        result = await execute()
        failure = result.record.failure
        if (
            result.record.status in FINAL_STATUSES
            or attempt == retries
            or (
                failure is not None
                and failure.error_type
                in {
                    "VerificationInfrastructureError",
                    "VerificationConfigurationError",
                    "VerificationProviderError",
                    "VerificationAdapterError",
                    "VerificationVerdictError",
                }
            )
        ):
            return result
        history = result.run_dir / "attempts"
        archive = history / str(attempt + 1)
        archive.mkdir(parents=True, exist_ok=False)
        # Move each complete record with its relative blobs and artifacts intact.
        for path in result.run_dir.iterdir():
            if path != history:
                path.rename(archive / path.name)
        if on_retry is not None:
            on_retry(result, attempt + 1, retries)
    raise AssertionError("episode retry loop did not return")


@dataclass
class _LeaseEntry:
    sandbox: Sandbox | None
    """None for a snapshot an earlier process of the episode saved, whose Sandbox it was."""
    provider: Provider
    roles: tuple[Literal["solver", "verifier"], ...]
    requested: Literal["destroy", "keep", "snapshot"]
    sanitation: Literal["not-run", "succeeded", "failed"] = "not-run"
    sanitation_reason: str | None = None
    saved: RetainedSandbox | None = None
    """The snapshot of its disk a verifier, a validation round and the next turn's solver,
    or the solver a move boots, boots from, once saved; its Sandbox is gone then, and this is
    what remains of it."""
    booted_from: _LeaseEntry | None = None
    """The saved solver whose snapshot this Sandbox booted from, which outlasts it: a snapshot
    verifier's, a validation round's verifier's or next solver's, or a moved solver's."""
    carried: bool = False
    """Saved for the next solver, after a validation round or for a move: its snapshot holds
    the agent's state in the middle of its episode."""
    held: str | None = None
    """Why it is kept as a verifier stage that failed in it, or in a Sandbox booted from its
    snapshot, left it, for a person to debug: unsanitized, whatever the retention."""
    validation: bool = False
    """A validation round's verifier."""


class _Lease:
    """Hands out sandboxes and guarantees they are reaped.

    An episode may lease several — a solver and a separate verifier, say — so the lease
    tracks them rather than assuming one. Each comes from the Provider the Run selected for
    its role: ``solver`` by provider id, and ``verifier`` for a verifier of its own; one
    booted from a snapshot the lease holds comes from the Provider that saved it. A solver
    saved for a snapshot verifier or a validation round is held as its snapshot, which
    outlasts the Sandboxes booted from it. A snapshot of a move or a round can pass to and from
    another process of the same episode, whose lease owns it from then on.
    """

    def __init__(
        self,
        providers: ProviderRegistry,
        retention: SandboxRetentionConfig,
        desktop_resolution: DesktopResolution = DesktopResolution(),
        *,
        solver: str,
        verifier: str | None = None,
    ) -> None:
        self.providers = providers
        self.solver = solver
        self.verifier = verifier
        self.retention = retention
        self.desktop_resolution = desktop_resolution
        self.live: list[_LeaseEntry] = []
        self.undestroyed: list[_LeaseEntry] = []
        """Sandboxes that could not be destroyed, which may still run on a saved snapshot."""
        self.outcomes: list[SandboxOutcome] = []
        self.retained: list[tuple[_LeaseEntry, SandboxOutcome]] = []
        #: Whether a failed validation round's verifier is held: an episode holds one.
        self.held_round = False

    async def acquire(self, request: SandboxRequest, *, validation: bool = False) -> Sandbox:
        roles, policy = self._policy(request)
        if validation:
            # A validation round's verifier: retention concerns the final verification only.
            policy = "destroy"
        # A separate verifier mounts views of its solver's snapshot's volumes.
        saved = request.snapshot or request.volumes_from
        origin = self._saved(saved) if saved is not None else None
        if origin is not None:
            # Only the Provider that saved a snapshot holds it.
            provider = origin.provider
        else:
            selected = self.verifier if request.role is SandboxRole.VERIFIER else self.solver
            if selected is None:
                raise ProviderCapabilityError(
                    f"no Provider was selected for a {request.role} Sandbox"
                )
            provider = self.providers.get(selected)
        try:
            sandbox = await provider.create(self._configured(request, policy))
        except GpusBusy as error:
            # A kept solver or failed validation can hold a device indefinitely.
            # Another suitable GPU may still become idle while we keep this one.
            held = {
                device.id
                for entry in self.live + [entry for entry, _ in self.retained]
                if entry.saved is None and entry.sandbox is not None
                if (gpu := entry.sandbox.allocation.gpu) is not None
                for device in gpu.observed_devices
            }
            if len(error.candidates - held) < request.resources.gpus:
                raise ProviderCapabilityError(
                    f"this episode still holds a GPU on {provider.id}; release it or provide "
                    f"enough GPUs for both Sandboxes: {error}"
                ) from error
            raise
        self.live.append(
            _LeaseEntry(sandbox, provider, roles, policy, booted_from=origin, validation=validation)
        )
        return sandbox

    async def serves_views(
        self, sandbox: Sandbox, verifier: SandboxRequest, *, saved: bool
    ) -> bool:
        """Whether the Provider of ``sandbox``, a solver, serves ``verifier``, which mounts
        views of the volumes the solver's snapshot holds, and, unless the solver is ``saved``
        anyway, saves it once more for it. Otherwise its volumes are copied."""
        entry = self._find(sandbox)
        if entry is None or not any(
            profile.volumes and not unmet(profile, verifier.needs)
            for profile in await entry.provider.profiles()
        ):
            return False
        if not saved:
            needs = sandbox.request.needs
            if await entry.provider.unserved(
                needs.model_copy(update={"snapshot": True, "saves": needs.saves + 1}),
                user=sandbox.request.user,
                role=sandbox.request.role,
            ):
                return False
        return not await entry.provider.unserved(
            verifier.needs, user=verifier.user, role=SandboxRole.VERIFIER
        )

    async def adopt(
        self, request: SandboxRequest, attach: Callable[[SandboxRequest], Awaitable[Sandbox]]
    ) -> Sandbox:
        """Take over a retained Sandbox: this episode's retention decides its fate."""
        roles, policy = self._policy(request)
        sandbox = await attach(self._configured(request, policy))
        provider = self.providers.get(sandbox.allocation.provider)
        self.live.append(_LeaseEntry(sandbox, provider, roles, policy))
        return sandbox

    def _configured(
        self, request: SandboxRequest, policy: Literal["destroy", "keep", "snapshot"]
    ) -> SandboxRequest:
        """The request with what the Run decides for every Sandbox it leases."""
        return request.model_copy(
            update={
                "retention": policy,
                "desktop_resolution": self.desktop_resolution,
            }
        )

    def _policy(
        self, request: SandboxRequest
    ) -> tuple[tuple[Literal["solver", "verifier"], ...], Literal["destroy", "keep", "snapshot"]]:
        if request.role is SandboxRole.SHARED:
            # The solver's policy wins: the one Sandbox holds the agent's work.
            policy = self.retention.solver
            if policy == "destroy":
                policy = self.retention.verifier
            return ("solver", "verifier"), policy
        if request.role is SandboxRole.VERIFIER:
            return ("verifier",), self.retention.verifier
        return ("solver",), self.retention.solver

    async def release(self, sandbox: Sandbox) -> None:
        entry = self._find(sandbox)
        if entry is None:
            return
        if entry.saved is not None:
            await self._release_saved(entry)
            return
        if entry.held is not None:
            if entry.validation:
                # Kept now: where it cannot stay up, its room is the next turn's.
                await self._finalize(entry, allow_retention=True)
            return
        if entry.requested != "destroy":
            if entry.sanitation == "succeeded":
                return
            await self._destroy(entry, outcome="retention-failed")
            return
        await self._destroy(entry, outcome="destroyed")

    async def discard(self, sandbox: Sandbox) -> None:
        entry = self._find(sandbox)
        if entry is not None:
            await self._destroy(entry, outcome="destroyed")

    async def release_snapshot(self, handle: str) -> None:
        entry = self._saved(handle)
        if entry is not None:
            await self._release_saved(entry)

    async def _release_saved(self, entry: _LeaseEntry) -> None:
        # Its snapshot is what remains, kept only as the snapshot its retention asks for, and
        # kept while a Sandbox booted from it lives, which finalize then reaps first.
        if entry.requested != "snapshot" and not self._booted_from(entry):
            await self._destroy_saved(entry)

    def hand_off(self, handle: str, *, transfer: bool = True) -> tuple[str, RetainedSandbox]:
        entry = self._saved(handle)
        assert entry is not None and entry.saved is not None, "only a leased snapshot passes on"
        if transfer:
            self.live.remove(entry)
        return entry.provider.id, entry.saved

    def take_over(self, provider: str, snapshot: RetainedSandbox, *, final: bool = False) -> None:
        """Own ``snapshot``, which the Provider ``provider`` names holds for this episode from
        an earlier process, as a snapshot this lease saved for a move: a Sandbox leased from
        it comes from that Provider, and it goes as such a snapshot does."""
        self.live.append(
            _LeaseEntry(
                None,
                self.providers.get(provider),
                snapshot.roles,
                "snapshot" if final and self.retention.solver == "snapshot" else "destroy",
                sanitation="succeeded",
                saved=snapshot,
                carried=not final,
            )
        )

    async def snapshot(
        self, sandbox: Sandbox, *, carried: Literal["round", "move"] | None = None
    ) -> str:
        """Save a sanitized solver's disk as the snapshot its verifier boots from, destroy
        the solver, and return the snapshot's handle. One ``carried`` to the next solver, a
        validation ``round``'s, which the next turn's solver boots from too, or a ``move``'s,
        which the solver goes on in, is destroyed whatever the Run's retention, which
        concerns the final solver only."""
        entry = self._find(sandbox)
        assert entry is not None, "only a leased Sandbox is saved"
        purpose = {
            "round": "a validation round and the next turn boot from",
            "move": "the solver moves to",
            None: "its verifier boots from",
        }[carried]
        if entry.sanitation != "succeeded":
            raise RetentionFinalizationError(
                f"could not sanitize the solver for the snapshot {purpose}: "
                + (entry.sanitation_reason or "sanitation did not run")
            )
        try:
            entry.saved = await sandbox.snapshot(
                roles=entry.roles,
                reason=f"saved as the snapshot {purpose}"
                if carried or entry.requested != "snapshot"
                else "requested by sandbox_retention run configuration",
            )
        except BaseException as exc:
            # Never tried again, as the episode ends: the solver goes as a retention that
            # failed, with why.
            entry.sanitation = "failed"
            entry.sanitation_reason = str(exc) or "the save was cut short"
            raise
        if carried:
            # The Run's retention concerns the final solver: this one's snapshot goes once
            # nothing runs on it.
            entry.requested, entry.carried = "destroy", True
        logging.getLogger("orbit.execution").info(
            f"the solver was saved as the snapshot {purpose}",
            extra={"orbit_data": {"handle": entry.saved.handle}},
        )
        # The snapshot stopped the Sandbox; only the snapshot is left. A Sandbox that
        # cannot be destroyed now is destroyed again as the episode ends, whether its
        # snapshot goes then or is kept.
        try:
            await sandbox.destroy()
        except Exception as exc:
            entry.sanitation_reason = str(exc)
            raise RetentionFinalizationError(
                f"could not destroy sandbox {sandbox.sandbox_id}: {exc}"
            ) from exc
        finally:
            sandbox.release_resources()
        return entry.saved.handle

    def mark_sanitized(
        self, sandbox: Sandbox, *, succeeded: bool, reason: str | None = None
    ) -> None:
        entry = self._find(sandbox)
        if entry is not None:
            entry.sanitation = "succeeded" if succeeded else "failed"
            entry.sanitation_reason = reason

    def hold(self, sandbox: Sandbox, reason: str) -> None:
        entry = self._find(sandbox)
        if entry is None or (entry.validation and self.held_round):
            return  # one failed round to debug is enough; later ones leave their logs
        self.held_round = self.held_round or entry.validation
        while entry is not None:
            entry.held = entry.held or reason
            entry = entry.booted_from

    def held(self, sandbox: Sandbox) -> str | None:
        entry = self._find(sandbox)
        return None if entry is None else entry.held

    async def finalize(self, *, allow_retention: bool = True) -> None:
        """Keep what retention asks for and destroy the rest, every entry whatever another's
        failure, which is raised once all are done: an earlier round's snapshot that cannot
        be destroyed never costs the final one its retention."""
        failure: RetentionFinalizationError | None = None
        for entry in self._in_order():
            try:
                await self._finalize(entry, allow_retention=allow_retention)
            except RetentionFinalizationError as exc:
                failure = failure or exc
        # Release any entries left after a failed retention, preserving the first failure.
        try:
            await self.release_all()
        except RetentionFinalizationError as exc:
            failure = failure or exc
        if failure is not None:
            raise failure

    async def _finalize(self, entry: _LeaseEntry, *, allow_retention: bool) -> None:
        # A held Sandbox is kept as it is, and a held snapshot while a held Sandbox runs on it;
        # anything else as its retention says.
        held = entry.held is not None and (entry.saved is None or self._booted_from(entry))
        if entry.saved is not None:
            if not held and not (allow_retention and entry.requested == "snapshot"):
                await self._destroy_saved(entry)
                return
            # Saved for its verifier already: that snapshot is the one kept.
            retained = entry.saved
        elif not held and (
            not allow_retention or entry.requested == "destroy" or entry.sanitation != "succeeded"
        ):
            outcome = (
                "destroyed"
                if not allow_retention or entry.requested == "destroy"
                else "retention-failed"
            )
            await self._destroy(entry, outcome=outcome)
            return
        else:
            assert entry.sandbox is not None
            reason = entry.held or "requested by sandbox_retention run configuration"
            if not held and entry.booted_from is not None and entry.booted_from.carried:
                # A moved solver, which kept running would hold the snapshot of the agent's
                # state in the middle of its episode it booted from: its disk is kept instead.
                entry.requested = "snapshot"
            try:
                if entry.requested == "snapshot" and not held:
                    retained = await entry.sandbox.snapshot(roles=entry.roles, reason=reason)
                else:
                    retained = await entry.sandbox.retain(roles=entry.roles, reason=reason)
            except Exception as exc:
                # A held one its Provider cannot keep running leaves what the episode recorded
                # of it, such as the stage's logs.
                entry.sanitation_reason = (
                    f"could not keep it for debugging: {exc}" if held else str(exc)
                )
                await self._destroy(entry, outcome="retention-failed")
                return
        outcome = _retained_outcome(entry, retained)
        if held:
            kept = (
                "retained"
                if entry.saved is None
                else "not-destroyed"
                if entry.carried
                else "snapshotted"
            )
            outcome = outcome.model_copy(update={"outcome": kept, "reason": entry.held})
        self.outcomes.append(outcome)
        self.retained.append((entry, outcome))
        if entry.requested == "snapshot" and not held:
            # The snapshot holds the agent's state now; its Sandbox goes, again if its save
            # for its verifier could not destroy it.
            await self._destroy(entry, outcome=None)
        else:
            # Kept running, it holds what admitted it, which goes on counting it.
            self.live.remove(entry)

    async def destroy_retained(self) -> None:
        """Undo retention if terminal recording fails after Sandbox finalization, or the
        episode failed and a retry replaces it; never what is held for debugging."""
        failure: RetentionFinalizationError | None = None
        held = [(entry, outcome) for entry, outcome in self.retained if entry.held is not None]
        for entry, outcome in self.retained:
            if entry.held is not None:
                continue
            self.outcomes.remove(outcome)
            try:
                if outcome.outcome == "snapshotted" and outcome.handle is not None:
                    await self._destroy_snapshot(entry, outcome)
                else:
                    await self._destroy(entry, outcome="destroyed")
            except RetentionFinalizationError as exc:
                failure = failure or exc
        self.retained = held
        if failure is not None:
            raise failure

    async def _destroy_snapshot(self, entry: _LeaseEntry, kept: SandboxOutcome) -> None:
        """Destroy a snapshot retention kept; one that cannot be is recorded as not destroyed,
        with its handle and cleanup command."""
        assert kept.handle is not None
        try:
            # The Provider that made it, which alone holds it.
            await entry.provider.destroy_retained(kept.handle)
        except Exception as exc:
            entry.sanitation_reason = f"could not destroy snapshot {kept.handle}: {exc}"
            self.outcomes.append(
                kept.model_copy(
                    update={"outcome": "not-destroyed", "reason": entry.sanitation_reason}
                )
            )
            raise RetentionFinalizationError(entry.sanitation_reason) from exc
        self.outcomes.append(
            SandboxOutcome(
                roles=entry.roles,
                requested=entry.requested,
                outcome="destroyed",
                provider=entry.provider.name,
                reason=entry.sanitation_reason,
            )
        )

    async def _destroy_saved(self, entry: _LeaseEntry, *, last: bool = False) -> None:
        """Destroy the snapshot a solver was saved as, its Sandbox again first, idempotently.

        Only once that succeeds does the entry go, recorded destroyed, so a later call tries
        again; the ``last`` call records a snapshot it cannot destroy as the snapshot it is,
        with why, so that it is found and removed by hand rather than lost. One carried to
        the next solver, a validation round's or a move's, is recorded as not destroyed
        instead: the agent's state in the middle of its episode is no state a Run continues
        from.
        """
        saved = entry.saved
        assert saved is not None
        try:
            if any(other.booted_from is entry for other in self.undestroyed):
                raise RetentionFinalizationError(
                    f"could not destroy snapshot {saved.handle}: a Sandbox that could not be "
                    "destroyed still runs on it"
                )
            if entry.sandbox is not None:
                try:
                    await entry.sandbox.destroy()
                except Exception as exc:
                    raise RetentionFinalizationError(
                        f"could not destroy sandbox {entry.sandbox.sandbox_id}: {exc}"
                    ) from exc
            try:
                await entry.provider.destroy_retained(saved.handle)
            except Exception as exc:
                raise RetentionFinalizationError(
                    f"could not destroy snapshot {saved.handle}: {exc}"
                ) from exc
        except RetentionFinalizationError as exc:
            entry.sanitation_reason = str(exc)
            if last:
                self.live.remove(entry)
                kept = _retained_outcome(entry, saved).model_copy(
                    update={
                        "outcome": "not-destroyed" if entry.carried else "snapshotted",
                        "reason": entry.sanitation_reason,
                    }
                )
                self.outcomes.append(kept)
            raise
        self.live.remove(entry)
        self.outcomes.append(
            SandboxOutcome(
                roles=entry.roles,
                requested=entry.requested,
                outcome="destroyed",
                provider=entry.provider.name,
            )
        )
        logging.getLogger("orbit.execution").info(
            "the solver's snapshot was destroyed", extra={"orbit_data": {"handle": saved.handle}}
        )

    def _booted_from(self, entry: _LeaseEntry) -> bool:
        """Whether a Sandbox booted from ``entry``'s snapshot still runs, since no Provider
        destroys a snapshot under one; one saved as a snapshot in turn runs no more."""
        kept = (other for other, outcome in self.retained if outcome.outcome == "retained")
        return any(
            other.booted_from is entry and other.saved is None
            for other in (*self.live, *self.undestroyed, *kept)
        )

    def _in_order(self) -> list[_LeaseEntry]:
        """The live entries, a saved solver last: the Sandboxes booted from its snapshot go
        first, since no Provider destroys a snapshot one still runs on."""
        return sorted(self.live, key=lambda entry: entry.saved is not None)

    async def _destroy(
        self,
        entry: _LeaseEntry,
        *,
        outcome: Literal["destroyed", "retention-failed"] | None,
    ) -> None:
        """Destroy an entry's Sandbox, recording ``outcome`` unless one is recorded already;
        one that cannot be destroyed is recorded as not destroyed, with why, never as gone."""
        assert entry.sandbox is not None, "a snapshot taken over goes as a saved one"
        error: Exception | None = None
        left: RetainedSandbox | None = None
        try:
            await entry.sandbox.destroy()
        except Exception as exc:
            error = exc
            entry.sanitation_reason = f"could not destroy sandbox {entry.sandbox.sandbox_id}: {exc}"
            # Still running, perhaps on a snapshot the lease holds, which stays while it does.
            self.undestroyed.append(entry)
            with contextlib.suppress(Exception):
                left = await entry.sandbox.retain(roles=entry.roles, reason=entry.sanitation_reason)
        finally:
            entry.sandbox.release_resources()
            if entry in self.live:
                self.live.remove(entry)
        if outcome is not None or error is not None:
            recorded = SandboxOutcome(
                roles=entry.roles,
                requested=entry.requested,
                outcome=outcome or "destroyed",
                provider=entry.provider.name,
                reason=entry.sanitation_reason,
            )
            if error is not None:
                recorded = recorded.model_copy(
                    update={
                        "outcome": "not-destroyed",
                        "handle": left.handle if left else None,
                        "cleanup_command": left.cleanup_command if left else None,
                    }
                )
            self.outcomes.append(recorded)
        if error is not None:
            assert entry.sanitation_reason is not None
            raise RetentionFinalizationError(entry.sanitation_reason) from error

    async def release_all(self) -> None:
        failure: RetentionFinalizationError | None = None
        for entry in self._in_order():
            try:
                if entry.saved is not None:
                    await self._destroy_saved(entry, last=True)
                else:
                    await self._destroy(entry, outcome="destroyed")
            except RetentionFinalizationError as exc:
                failure = failure or exc
        if failure is not None:
            raise failure

    def _find(self, sandbox: Sandbox) -> _LeaseEntry | None:
        return next((entry for entry in self.live if entry.sandbox is sandbox), None)

    def _saved(self, handle: str) -> _LeaseEntry | None:
        """The entry of the snapshot ``handle`` it holds."""
        return next(
            (
                entry
                for entry in self.live
                if entry.saved is not None and entry.saved.handle == handle
            ),
            None,
        )


def _open_sessions(sessions: tuple[GatewaySession, ...], opened: bool) -> None:
    for session in sessions:
        session.suspended = not opened
        if opened:
            # A turn's program answers for its own run's calls, not for an earlier turn's.
            session.failure = None


def _open_egress(session: GatewaySession, policy: NetworkPolicy) -> None:
    session.policy = policy
    session.suspended = not policy.proxied


def _retained_outcome(entry: _LeaseEntry, retained: RetainedSandbox) -> SandboxOutcome:
    return SandboxOutcome(
        roles=entry.roles,
        requested=entry.requested,
        outcome="snapshotted" if entry.requested == "snapshot" else "retained",
        provider=retained.provider,
        handle=retained.handle,
        reason=retained.reason,
        cleanup_command=retained.cleanup_command,
        gpu_devices=retained.gpu_devices,
        unsanitized=entry.sanitation != "succeeded",
    )


def _artifact_python(operating_system: OperatingSystem) -> str:
    """The Python the framework copies artifacts with: its own, so the image needs none."""
    return guestd.PYTHON[operating_system.value]


@dataclass
class _Artifacts(ArtifactSink):
    """Immutable solver output, captured for the Host or for a separate verifier.

    A separate verifier receives the solver's output only through the Host, so separate
    verification always captures it, as in Harbor. Unless run policy collects it, that copy
    is discarded with the episode.
    """

    run_dir: Path
    enabled: bool = True
    retained: bool = True
    collected: list[str] = field(default_factory=list)
    entries: list[dict[str, object]] = field(default_factory=list)
    truncated: list[str] = field(default_factory=list)

    @property
    def root(self) -> Path:
        return self.run_dir / "artifacts"

    async def collect(
        self,
        sandbox: Sandbox,
        source: str,
        name: str,
        exclude: tuple[str, ...] = (),
        destination: str | None = None,
        *,
        restored: bool = True,
    ) -> None:
        if not self.enabled:
            return
        logger = logging.getLogger("orbit.execution")
        python = _artifact_python(sandbox.request.os)
        script = Path(artifact_files.__file__).read_text()
        path_type = (
            PureWindowsPath if sandbox.request.os is OperatingSystem.WINDOWS else PurePosixPath
        )
        pattern = any(char in source for char in "*?[")
        base = path_type(source).parent
        while any(char in str(base) for char in "*?["):
            base = base.parent
        # A separate directory for each declaration prevents basename collisions and
        # keeps snapshot.json reserved for the inventory, even for that literal filename.
        batch = self.root / f"{len(self.collected):04d}"
        if destination is not None:
            # As in Harbor, a path is kept as the destination itself, and a pattern's matches
            # below it, each where it is below the pattern's fixed part.
            batch = self.root.joinpath(*PurePosixPath(destination).parts)
            if not pattern:
                base = path_type(source)
        self.collected.append(name)
        captured = {entry["source"] for entry in self.entries}
        try:
            probe = await sandbox.exec(
                [python, "-c", script, "inspect", source, *exclude], identity=Identity.FRAMEWORK
            )
            if not probe.ok:
                raise OSError(probe.stderr or "artifact inspection failed")
            details = json.loads(probe.stdout)
            if details["truncated"] and restored:
                self.truncated.append(source)
            for reason in details["skipped"]:
                logger.warning("artifact skipped: %s", reason)
            for item in details["entries"]:
                remote = str(item["source"])
                try:
                    relative = path_type(remote).relative_to(base)
                    if ".." in relative.parts or path_type(remote) == path_type(remote).parent:
                        raise ValueError("artifact path escapes its declaration")
                    if remote in captured:
                        continue
                    target = batch.joinpath(*relative.parts)
                    kind = item["kind"]
                    if kind == "directory":
                        target.mkdir(parents=True, exist_ok=True)
                        identity, size = None, 0
                    elif kind == "file":
                        target.parent.mkdir(parents=True, exist_ok=True)
                        digest = hashlib.sha256()
                        size = 0
                        with target.open("wb") as output:

                            async def receive(stream: str, data: bytes, digest=digest) -> None:
                                nonlocal size
                                if stream == "stdout":
                                    output.write(data)
                                    digest.update(data)
                                    size += len(data)

                            copied = await sandbox.exec(
                                [python, "-c", script, "read", remote],
                                identity=Identity.FRAMEWORK,
                                output_sink=receive,
                            )
                        if not copied.ok:
                            target.unlink(missing_ok=True)
                            raise OSError(copied.stderr or "artifact read failed")
                        # The inventory is authoritative even on a less precise Host filesystem.
                        try:
                            artifact_files.set_mtime(target, item["mtime_ns"])
                        except (OSError, OverflowError) as exc:
                            logger.warning("cannot set Host artifact time: %s: %s", target, exc)
                        identity = f"sha256:{digest.hexdigest()}"
                    else:
                        raise ValueError(f"unsupported artifact type: {kind}")
                    self.entries.append(
                        {
                            "source": remote,
                            "kind": kind,
                            "stored_path": target.relative_to(self.root).as_posix(),
                            "mode": int(item["mode"]),
                            "mtime_ns": item["mtime_ns"],
                            "content_identity": identity,
                            "size_bytes": size,
                            "restored": restored,
                        }
                    )
                    captured.add(remote)
                except Exception as exc:
                    logger.warning("artifact skipped: %s: %s", remote, exc)
            self._write_manifest()
        except Exception as exc:
            logger.warning("artifact skipped: %s: %s", source, exc)

    def path(self, name: str) -> Path:
        return self.root / name

    def for_validation(self, directory: Path) -> _Artifacts:
        """A sink of its own for one validation round's separate verifier, below
        ``directory``, whose copy goes once it is cleaned up."""
        return _Artifacts(directory, enabled=True, retained=False)

    def resume(self) -> None:
        manifest = self.root / "snapshot.json"
        if manifest.is_file():
            data = json.loads(manifest.read_text())
            self.entries = data["entries"]
            self.truncated = data.get("truncated", [])

    async def restore(self, sandbox: Sandbox) -> None:
        if self.truncated:
            # A verifier scoring part of the output gives a wrong score, not a low one.
            raise TaskError(f"artifacts too large to copy whole: {', '.join(self.truncated)}")
        if not self.enabled or not self.entries:
            return
        python = _artifact_python(sandbox.request.os)
        script = Path(artifact_files.__file__).read_text()
        roots: list[PurePosixPath | PureWindowsPath] = []
        path_type = (
            PureWindowsPath if sandbox.request.os is OperatingSystem.WINDOWS else PurePosixPath
        )
        for entry in sorted(
            (item for item in self.entries if item.get("restored", True)),
            key=lambda item: len(path_type(str(item["source"])).parts),
        ):
            source = str(entry["source"])
            target = self.root / str(entry["stored_path"])
            try:
                path = path_type(source)
                clear = not any(path == root or root in path.parents for root in roots)
                if clear:
                    roots.append(path)
                prepared = await sandbox.exec(
                    [
                        python,
                        "-c",
                        (
                            "import os,pathlib,shutil,sys; p=pathlib.Path(sys.argv[1]); "
                            "directory=sys.argv[2]=='directory'; clear=sys.argv[3]=='True'; "
                            "shutil.rmtree(p) if p.is_dir() and not p.is_symlink() and clear "
                            "else p.unlink() if p.is_symlink() or (p.exists() and clear) "
                            "else None; "
                            "(p if directory else p.parent).mkdir(parents=True,exist_ok=True)"
                        ),
                        source,
                        str(entry["kind"]),
                        str(clear),
                    ],
                    identity=Identity.FRAMEWORK,
                )
                if not prepared.ok:
                    raise OSError(prepared.stderr or "cannot prepare artifact destination")
                if entry["kind"] == "file":
                    # Streamed: a captured file can exceed the Host's memory.
                    await sandbox.upload_file(str(target), source, identity=Identity.FRAMEWORK)
            except Exception as exc:
                logging.getLogger("orbit.execution").warning(
                    "artifact restore skipped: %s: %s", source, exc
                )
                continue
            if entry["kind"] == "directory" and sandbox.request.os is OperatingSystem.WINDOWS:
                continue
            metadata = await sandbox.exec(
                [
                    python,
                    "-c",
                    script,
                    "metadata",
                    source,
                    str(entry["mode"]),
                    json.dumps(entry["mtime_ns"]),
                ],
                identity=Identity.FRAMEWORK,
            )
            if not metadata.ok:
                raise TaskError(f"cannot restore artifact metadata: {source}: {metadata.stderr}")

    def cleanup(self) -> None:
        if not self.retained:
            shutil.rmtree(self.root, ignore_errors=True)

    def _write_manifest(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        payload = {"schema_version": 1, "entries": self.entries, "retained": True}
        if self.truncated:
            payload["truncated"] = self.truncated
        target = self.root / "snapshot.json"
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        temporary.replace(target)


def check_retention(
    spec: TaskSpec,
    retention: SandboxRetentionConfig,
    *,
    validates: bool = False,
    skip_verification: bool = False,
) -> None:
    """Refuse, before anything is prepared, a retention that cannot hold for ``spec``, whose
    episodes validate when it ``validates``.

    A snapshot verifier boots from a snapshot of the solver, and saving the snapshot stops
    the solver, so it cannot be kept; a kept verifier still runs on the snapshot, which no
    Provider destroys under it, so the snapshot must be kept too. A solver that validates
    boots its next turn's solver from a snapshot of its own, which is never kept and which a
    kept solver would still run on, whichever setting keeps it. A Run that skips verification
    saves nothing for a verifier.
    """
    shared = spec.verify.environment_mode is VerificationMode.SHARED
    # The Sandbox that holds the solver: under shared verification the verifier's policy
    # applies to it when the solver's is to destroy.
    solver = retention.verifier if shared and retention.solver == "destroy" else retention.solver
    if validates and solver == "keep":
        setting = (
            "sandbox_retention.solver"
            if retention.solver == "keep"
            else ("sandbox_retention.verifier, which under shared verification is the solver's,")
        )
        raise ConfigError(
            f"{spec.name} validates on a snapshot of its solver, from which the "
            f"solver after it boots, and which a kept solver would still run on: {setting} "
            "cannot be 'keep'; sandbox_retention.solver = 'snapshot' keeps its disk"
        )
    if skip_verification or spec.verify.environment_mode is not VerificationMode.SNAPSHOT:
        return
    if retention.solver == "keep":
        raise ConfigError(
            f"{spec.name} is verified in a Sandbox booted from a snapshot of its solver, and "
            "saving the snapshot stops the solver: sandbox_retention.solver cannot be 'keep'; "
            "'snapshot' keeps its disk"
        )
    if retention.verifier == "keep" and retention.solver != "snapshot":
        raise ConfigError(
            f"{spec.name} is verified in a Sandbox booted from a snapshot of its solver, which "
            "a kept verifier still runs on: sandbox_retention.verifier = 'keep' needs "
            "sandbox_retention.solver = 'snapshot'"
        )


async def _prepare_sandboxes(
    task: Task,
    providers: ProviderRegistry,
    sandbox_retention: SandboxRetentionConfig,
    *,
    skipped: bool,
) -> str:
    """Prepare missing images and return the selected solver Provider id."""
    task.asset_observation = observe_task_assets(task)
    await resolve_image_kinds([task])
    # A caller that selected Providers for its Tasks has also checked them on this Host, and
    # their retention.
    selecting = task.provider is None
    if selecting:
        check_retention(
            task.spec,
            sandbox_retention,
            validates=task.validates,
            skip_verification=skipped,
        )
        await providers.select([task], snapshots=sandbox_retention.solver == "snapshot")
    assert task.provider is not None
    if task.prepared_image is None:
        task.prepared_image = await prepare_task_image(task, providers.get(task.provider))
    if task.prepared_verifier_image is None:
        task.prepared_verifier_image = await prepare_verifier_image(
            task, providers.get(task.verifier_provider or task.provider)
        )
    if task.prepared_validation_image is None:
        task.prepared_validation_image = await prepare_validation_image(
            task, providers.get(task.verifier_provider or task.provider)
        )
    if selecting:
        await providers.preflight([task])
    return task.provider


class _EpisodeSessions:
    """Own the separate agent, Judge and proxy credentials until teardown."""

    def __init__(
        self,
        gateway: Gateway | None,
        registry: SessionRegistry | None,
        *,
        episode_id: str,
        recording: EpisodeRecording,
        spec: TaskSpec,
        web_search: WebSearch | None,
        secrets: tuple[str, ...],
        model: str,
        limits: Limits | None,
        logging_policy: LoggingPolicy,
        continuation: EpisodeContinuation | None,
        verification: VerificationConfig | None,
        subscription: SubscriptionCredential | None,
        proxy_url: str,
    ) -> None:
        self.gateway = gateway
        self.registry = registry
        self.agent: GatewaySession | None = None
        self.judges: dict[str, GatewaySession] = {}
        self.egress: GatewaySession | None = None
        if gateway is None and registry is None:
            return

        # Open after recording starts so transport calls reach this episode's trace.
        logs = recording.directory / "logs" / "gateway"
        candidate = GatewaySession(
            episode_id=episode_id,
            model=model,
            limits=limits or Limits(),
            provider_web_tools=spec.network.mode is NetworkMode.OPEN and web_search is None,
            web_search=web_search,
            suspended=web_search is not None,
            redacted=secrets,
            payload_dir=logs if logging_policy.transport_payloads == "debug" else None,
            exact_token_dir=logs / "tokens" if logging_policy.token_data == "exact" else None,
        )
        if gateway is not None:
            self.agent = gateway.open_session(candidate, trace=recording.transport)
        else:
            assert registry is not None
            self.agent = registry.open(candidate)
        if continuation is not None and continuation.gateway is not None:
            # Limits span processes. The next agent turn reopens the session.
            self.agent.restore(continuation.gateway)
            self.agent.suspended = True

        if gateway is not None and verification is not None:
            self.judges = open_judge_sessions(
                gateway,
                verification,
                subscription=subscription,
                episode_id=episode_id,
                trace=recording.transport,
            )
            for judge in self.judges.values():
                judge.suspended = True

        # Only the relays get this credential. Each phase sets its own proxy policy.
        networks = (spec.network, spec.verify.network, spec.validation_spec.network)
        if proxy_url and any(policy.proxied for policy in networks):
            candidate = GatewaySession(
                episode_id=episode_id, model="", purpose="egress", suspended=True
            )
            if gateway is not None:
                self.egress = gateway.open_session(candidate)
            else:
                assert registry is not None
                self.egress = registry.open(candidate)

    def close(self) -> None:
        for session in (self.agent, *self.judges.values(), self.egress):
            if session is None:
                continue
            if self.gateway is not None:
                self.gateway.close_session(session)
            elif self.registry is not None:
                self.registry.close(session)


async def run_episode(
    task: Task,
    protocol: EpisodeProtocol,
    providers: ProviderRegistry,
    *,
    run_dir: Path,
    gateway_url: str = "",
    token: str = "",
    model: str = "",
    seed: int = 0,
    collect_artifacts: bool = False,
    provenance: ProvenanceInputs | None = None,
    proxy_url: str = "",
    gateway: Gateway | None = None,
    session_registry: SessionRegistry | None = None,
    limits: Limits | None = None,
    agent_resources: EffectiveAgentResources | None = None,
    episode_id: str | None = None,
    trajectory_id: str | None = None,
    phase_callback: Callable[[Phase], None] | None = None,
    logging_policy: LoggingPolicy | None = None,
    verification_config: VerificationConfig | None = None,
    judge_subscription: SubscriptionCredential | None = None,
    sandbox_retention: SandboxRetentionConfig | None = None,
    desktop_resolution: DesktopResolution = DesktopResolution(),
    destroy_failed_sandboxes: bool = False,
    authentication: Literal["api-key", "subscription"] = "api-key",
    profile_slot_id: str | None = None,
    continuation: EpisodeContinuation | None = None,
    checkpoints: Checkpoints | None = None,
) -> EpisodeResult | EpisodeContinuation:
    """Administer one task and return its verdict.

    Never raises for an episode that merely failed: a failure is a result with a status,
    and the caller decides what to do with it.

    Where the Provider holds the agent's next solver only in a later process, the episode is
    handed off: this process's part of it ends without verification or a result, and the
    record a later process continues it from is returned instead. Given that
    ``continuation``, an episode goes on in the same episode directory, with the same ids,
    and its result describes it whole.
    """
    if task.variables is None:
        # Resolved by the caller for every Task at once, so a missing one fails the whole
        # selection before anything is built, started or spent.
        declared = task.spec.variables
        if declared.mcp_headers or any(env for _, env in declared.tables):
            raise TaskDefinitionError(f"{task.spec.name}: its variables were not resolved")
        task.variables = ResolvedVariables()
    variables = task.variables
    if task.provider is None:
        task.validations = protocol.validations
    verification_config = (verification_config or VerificationConfig()).for_task(task.spec)
    if not protocol.skip_verification:
        if judge_subscription is None:
            judge_subscription = await resolve_judge_subscription(verification_config)
        if judge_subscription is not None and gateway is None:
            raise ConfigError("the Agent Judge requires a Host Gateway for its subscription")
    agent_resources = agent_resources or EffectiveAgentResources()
    search = next(
        (item.web_search for item in agent_resources.mcp_servers if item.web_search), None
    )
    if search and (gateway is None or task.spec.network.mode is not NetworkMode.OPEN):
        raise ConfigError("web-search requires an Orbit Gateway and a public Task network")
    skipped = protocol.skip_verification
    sandbox_retention = sandbox_retention or SandboxRetentionConfig()
    solver = await _prepare_sandboxes(task, providers, sandbox_retention, skipped=skipped)

    if continuation is not None:
        if episode_id not in (None, continuation.episode_id) or trajectory_id not in (
            None,
            continuation.trajectory_id,
        ):
            raise ConfigError("an episode goes on under its own episode and trajectory ids")
        episode_id, trajectory_id = continuation.episode_id, continuation.trajectory_id
    episode_id = episode_id or f"{task_component(task.spec.name)}-{uuid.uuid4().hex[:8]}"
    trajectory_id = trajectory_id or f"trajectory-{uuid.uuid4().hex}"
    episode_dir = run_dir / episode_id
    recording = EpisodeRecording(episode_dir)
    logging_policy = logging_policy or LoggingPolicy()
    sessions = _EpisodeSessions(
        gateway,
        session_registry,
        episode_id=episode_id,
        recording=recording,
        spec=task.spec,
        secrets=variables.secrets,
        web_search=search,
        model=model,
        limits=limits,
        logging_policy=logging_policy,
        continuation=continuation,
        verification=None if skipped else verification_config,
        subscription=judge_subscription,
        proxy_url=proxy_url,
    )
    session, egress = sessions.agent, sessions.egress
    separate = task.spec.verify.environment_mode is VerificationMode.SEPARATE and not skipped
    sink = _Artifacts(
        episode_dir, enabled=collect_artifacts or separate, retained=collect_artifacts
    )
    lease = _Lease(
        providers,
        sandbox_retention,
        desktop_resolution,
        solver=solver,
        verifier=task.verifier_provider,
    )
    if continuation is not None:
        # The snapshot is this episode's from the start, whatever ends it.
        for previous in continuation.superseded:
            lease.take_over(continuation.provider, previous)
        if continuation.snapshot is not None:
            lease.take_over(
                continuation.provider,
                continuation.snapshot,
                final=continuation.turn.verifier_ready and continuation.turn.began == "verifying",
            )
        if continuation.turn.verifier_ready and continuation.turn.began == "verifying":
            sink.resume()
        lease.outcomes = list(continuation.sandbox_outcomes)
    started_at = continuation.started_at if continuation is not None else datetime.now(UTC)
    started = time.monotonic()
    ctx = EpisodeContext(
        episode_id=episode_id,
        spec=task.spec,
        shared_inputs=task.shared_inputs,
        task_dir=task.folder.root if task.folder is not None else run_dir,
        validation_stage=task.validation_stage,
        shown_stage=(
            task.folder.stage_dir(task.validation_stage)
            if task.spec.validation_visible and task.folder is not None
            else None
        ),
        run_dir=episode_dir,
        sandboxes=lease,
        artifacts=sink,
        budget=Budget(
            deadline_sec=SETUP_TIMEOUT_SEC + task.spec.timeouts.agent + task.spec.timeouts.verify,
            started_at=started,
        ),
        session=HarnessSession(
            episode_id=episode_id,
            gateway_url=gateway_url,
            token=session.token if session is not None else token,
            model=model,
            os=task.spec.os,
            authentication=authentication,
            profile_slot_id=profile_slot_id,
            provider_web_tools=task.spec.network.mode is NetworkMode.OPEN and search is None,
        ),
        agent_resources=agent_resources,
        task_source=task.source,
        variables=variables,
        trajectory_id=trajectory_id,
        transport=recording.transport,
        execution=recording.execution,
        blobs=recording.blobs,
        trajectory=recording,
        result=recording,
        seed=seed,
        proxy_url=proxy_url,
        egress_token=egress.token if egress is not None else "",
        open_egress_session=None if egress is None else partial(_open_egress, egress),
        prepared_image=task.prepared_image,
        prepared_verifier_image=task.prepared_verifier_image,
        prepared_validation_image=task.prepared_validation_image,
        phase_callback=phase_callback,
        limit_refusal=lambda: _gateway_refusal(session),
        model_provider_failure=lambda: _model_provider_failure(session),
        open_agent_session=None if session is None else partial(_open_sessions, (session,)),
        logging_policy=logging_policy,
        verification_config=verification_config,
        judge_tokens={kind: opened.token for kind, opened in sessions.judges.items()},
        open_judge_sessions=partial(_open_sessions, tuple(sessions.judges.values())),
    )
    if continuation is not None:
        _continue(ctx, continuation)
    redact = Redactor(ctx.secrets)
    verdict: Verdict | None = None
    handed: HandedOff | None = None
    stopped = continuation.stopped if continuation is not None else None
    if checkpoints is not None:
        # Bind to this episode alone, even when the caller shares a protocol.
        protocol = copy.copy(protocol)

        def save(submission: HandedOff | None) -> None:
            if submission is None:
                checkpoints.clear()
                return
            failure = stopped
            if ctx.agent_stop is not None:
                failure = _protocol_failure(task, ctx, ctx.agent_stop, redact, skipped=skipped)
            ctx.sandbox_outcomes = tuple(lease.outcomes)
            checkpoints.save(
                _continuation(
                    ctx,
                    submission,
                    started_at=started_at,
                    session=session,
                    stopped=failure,
                    superseded=tuple(
                        entry.saved
                        for entry in lease.live
                        if entry.carried
                        and entry.saved is not None
                        and entry.saved != submission.snapshot
                    ),
                )
            )

        protocol.checkpoint = save
        if continuation is not None and (
            continuation.turn.verifier_ready or continuation.turn.began == "round"
        ):
            checkpoints.save(continuation)

        def agent_turn(opened: bool) -> None:
            if opened:
                checkpoints.start(session.accounting() if session else None)
            else:
                checkpoints.stop()
            if session is not None:
                _open_sessions((session,), opened)

        ctx.open_agent_session = agent_turn
        if session is not None:
            session.on_usage = checkpoints.charge
    try:
        verdict = await protocol.run(task, ctx)
        if stopped is not None:
            verdict = stopped.model_copy(update={"rewards": verdict.rewards})
    except HandedOff as handing_off:
        handed = handing_off
        if ctx.agent_stop is not None:
            # Preserve the reason and limit before releasing the solver. The next
            # process can score its submission without reconstructing the exception.
            stopped = _protocol_failure(task, ctx, ctx.agent_stop, redact, skipped=skipped)
    except Exception as exc:  # every failure becomes a typed result, not a traceback
        verdict = stopped or _protocol_failure(task, ctx, exc, redact, skipped=skipped)
    finally:
        if checkpoints is not None and handed is None:
            checkpoints.clear()
        sessions.close()
        try:
            await lease.finalize(
                allow_retention=verdict is not None
                and verdict.status is not Status.TIMEOUT
                and (verdict.status is Status.COMPLETED or not destroy_failed_sandboxes)
            )
            if continuation is not None:
                for item in continuation.sandbox_outcomes:
                    if item.outcome == "not-destroyed":
                        raise RetentionFinalizationError(
                            item.reason
                            or "a Sandbox of the episode's earlier process was not destroyed"
                        )
        except RetentionFinalizationError as exc:
            if verdict is not None and verdict.status is Status.COMPLETED:
                verdict = Verdict.failed(
                    Status.ENV_ERROR,
                    exc,
                    phase="teardown",
                    message=redact(str(exc)),
                    verification_skipped=skipped,
                )
        finally:
            ctx.sandbox_outcomes = tuple(lease.outcomes)
            if handed is None or not handed.turn.verifier_ready:
                sink.cleanup()

    if handed is not None:
        # No result: the episode goes on, and its next process writes it.
        return _continuation(ctx, handed, started_at=started_at, session=session, stopped=stopped)
    assert verdict is not None
    if verdict.failure is not None:
        recording.execution.append(
            ExecutionFailure(
                episode_id=episode_id,
                phase=verdict.failure.phase,
                component="episode",
                level="error",
                error_type=verdict.failure.error_class,
                message=verdict.failure.message,
            ),
            durable=True,
        )
    return await _finalize_result(
        task,
        ctx,
        verdict,
        recording,
        lease,
        started_at=started_at,
        resumed=continuation is not None,
        provenance=provenance,
        skipped=skipped,
        destroy_failed_sandboxes=destroy_failed_sandboxes,
        redact=redact,
    )


async def _finalize_result(
    task: Task,
    ctx: EpisodeContext,
    verdict: Verdict,
    recording: EpisodeRecording,
    lease: _Lease,
    *,
    started_at: datetime,
    resumed: bool,
    provenance: ProvenanceInputs | None,
    skipped: bool,
    destroy_failed_sandboxes: bool,
    redact: Redactor,
) -> EpisodeResult:
    """Commit the evidence and reconcile retention if recording itself fails."""
    finalize_started_at = datetime.now(UTC)
    finalize_started = time.monotonic()
    recording.execution.append(
        PhaseStarted(
            episode_id=ctx.episode_id,
            phase="finalize",
            component="episode",
        ),
        durable=True,
    )
    finalize_outcome = "succeeded"
    lock = None
    try:
        recording.verify_blob_references()
        lock = (
            _write_lock(ctx, task, provenance, seed=ctx.seed, verification_skipped=skipped)
            if provenance
            else None
        )
        if lock is not None:
            recording.write_lock(lock)
    except Exception as exc:
        finalize_outcome = "failed"
        verdict = Verdict.failed(
            Status.ENV_ERROR,
            exc,
            phase="finalize",
            message=redact(str(exc)),
            verification_skipped=skipped,
        )
        recording.execution.append(
            ExecutionFailure(
                episode_id=ctx.episode_id,
                phase="finalize",
                component="recording",
                level="error",
                error_type=type(exc).__name__,
                message=redact(str(exc)),
            ),
            durable=True,
        )
    if destroy_failed_sandboxes and verdict.status is not Status.COMPLETED:
        try:
            await lease.destroy_retained()
        except RetentionFinalizationError as exc:
            verdict = Verdict.failed(
                Status.ENV_ERROR,
                exc,
                phase="teardown",
                message=redact(str(exc)),
                verification_skipped=skipped,
            )
        ctx.sandbox_outcomes = tuple(lease.outcomes)
        if lock is not None:
            lock = lock.model_copy(update={"sandbox_outcomes": ctx.sandbox_outcomes})
            recording.write_lock(lock)
    finished_at = datetime.now(UTC)
    finalize_duration_ms = int((time.monotonic() - finalize_started) * 1000)
    ctx.phases.append(
        PhaseTiming(
            phase="finalize",
            started_at=finalize_started_at,
            finished_at=finished_at,
            duration_ms=finalize_duration_ms,
            outcome=finalize_outcome,
        )
    )
    record = _result_record(ctx, verdict, started_at=started_at, finished_at=finished_at)
    recording.write_result(record)
    recording.execution.append(
        PhaseFinished(
            episode_id=ctx.episode_id,
            phase="finalize",
            component="episode",
            level="info" if finalize_outcome == "succeeded" else "error",
            outcome=finalize_outcome,
            duration_ms=finalize_duration_ms,
        ),
        durable=True,
    )
    duration = (
        (finished_at - started_at).total_seconds()
        if resumed
        else time.monotonic() - ctx.budget.started_at
    )
    return EpisodeResult(
        episode_id=ctx.episode_id,
        verdict=verdict,
        run_dir=ctx.run_dir,
        duration_sec=duration,
        record=record,
        lock=lock,
    )


def _protocol_failure(
    task: Task, ctx: EpisodeContext, exc: Exception, redact: Redactor, *, skipped: bool
) -> Verdict:
    if isinstance(exc, SandboxHandOff):
        # Only the agent's work goes on in a later process; a Sandbox its Provider could
        # not hold anywhere else ends the episode.
        exc = ProviderCapabilityError(
            f"the Provider holds no Sandbox booted from snapshot {exc.handle} long enough "
            "here, and only the agent's work goes on in the episode's next process"
        )
    if isinstance(exc, BudgetExceededError):
        ctx.limit_termination = LimitTermination(
            layer=exc.layer,  # type: ignore[arg-type]
            name=exc.limit,
            configured_value=exc.value,
            observed_value=exc.observed_value,
            reason=type(exc).__name__,
        )
    phase = _phase_of(exc, ctx.failure_phase)
    status = status_for(exc, agents=_agents_sandbox(task, ctx, phase))
    if (exhausted := _exhausted(status, task.spec.resources)) is not None:
        name, declared = exhausted
        ctx.limit_termination = LimitTermination(
            layer="sandbox", name=name, configured_value=declared, reason=type(exc).__name__
        )
    return Verdict.failed(
        status,
        exc,
        phase=phase,
        message=redact(str(exc)),
        rewards=ctx.stopped_rewards,
        verification_skipped=skipped,
    )


def _result_record(
    ctx: EpisodeContext, verdict: Verdict, *, started_at: datetime, finished_at: datetime
) -> ResultRecord:
    return ResultRecord(
        episode_id=ctx.episode_id,
        status=verdict.status,
        rewards=verdict.rewards,
        metrics=verdict.metrics,
        failure=(
            ResultFailureInfo(
                error_type=verdict.failure.error_class,
                message=verdict.failure.message,
                phase=verdict.failure.phase,
            )
            if verdict.failure is not None
            else None
        ),
        started_at=started_at,
        finished_at=finished_at,
        phases=tuple(ctx.phases),
        sandboxes=ctx.sandbox_outcomes,
        continuation=ctx.agent_run.continuation if ctx.agent_run is not None else None,
        validation_rounds=tuple(ctx.validation_rounds),
        scored_round=ctx.scored_round,
        segments=tuple(ctx.segments),
        verification_skipped=verdict.verification_skipped,
    )


def _continuation(
    ctx: EpisodeContext,
    handed: HandedOff,
    *,
    started_at: datetime,
    session: GatewaySession | None,
    stopped: Verdict | None,
    superseded: tuple[RetainedSandbox, ...] = (),
) -> EpisodeContinuation:
    """What the episode's next process continues it from, once this one handed it off."""
    tokens = (
        ctx.session.token,
        ctx.egress_token,
        *ctx.verification_secrets,
        *ctx.judge_tokens.values(),
        *ctx.earlier_secrets,
    )
    return EpisodeContinuation(
        episode_id=ctx.episode_id,
        trajectory_id=ctx.trajectory_id,
        started_at=started_at,
        snapshot=handed.snapshot,
        superseded=superseded,
        provider=handed.provider,
        image=handed.image,
        planned_saves=handed.planned_saves,
        turn=handed.turn,
        agent_time=handed.agent_time,
        session=handed.session,
        agent_started=ctx.agent_started,
        agent_version=ctx.agent_version,
        agent_run=ctx.agent_run,
        stopped=stopped,
        limit_termination=ctx.limit_termination,
        failure_phase=ctx.failure_phase,
        started_image=ctx.started_image,
        resolved_image=ctx.resolved_image,
        resource_allocation=ctx.resource_allocation,
        sandbox_identity=ctx.sandbox_identity,
        home=ctx.home,
        resumed_from=ctx.resumed_from,
        validation_started_image=ctx.validation_started_image,
        validation_resolved_image=ctx.validation_resolved_image,
        validation_resource_allocation=ctx.validation_resource_allocation,
        orbit_verify_provenance=ctx.orbit_verify_provenance,
        phases=tuple(ctx.phases),
        segments=tuple(ctx.segments),
        validation_rounds=tuple(ctx.validation_rounds),
        scored_round=ctx.scored_round,
        validation_prompts=dict(ctx.validation_prompts),
        move_prompts=dict(ctx.move_prompts),
        # As JSON holds them, which the next process reads.
        validation_judge_invocations=tuple(
            json.loads(json.dumps(asdict(item)))
            for item in ctx.validation_judge_invocations
            if isinstance(item, JudgeInvocation)
        ),
        harness_execution_counter=ctx.harness_execution_counter,
        sandbox_outcomes=ctx.sandbox_outcomes,
        gateway=session.accounting() if session is not None else None,
        # The Task's own secrets are its variables', which every process resolves again.
        redacted=tuple(dict.fromkeys(token for token in tokens if token)),
    )


def _continue(ctx: EpisodeContext, continuation: EpisodeContinuation) -> None:
    """Go on with what the episode's earlier process recorded and observed."""
    ctx.continued = continuation
    ctx.earlier_secrets = continuation.redacted
    ctx.agent_started = continuation.agent_started
    ctx.agent_version = continuation.agent_version
    ctx.agent_run = continuation.agent_run
    ctx.failure_phase = continuation.failure_phase
    ctx.limit_termination = continuation.limit_termination
    ctx.started_image = continuation.started_image
    ctx.resolved_image = continuation.resolved_image
    ctx.resource_allocation = continuation.resource_allocation
    ctx.sandbox_identity = continuation.sandbox_identity
    ctx.home = continuation.home
    ctx.resumed_from = continuation.resumed_from
    ctx.validation_started_image = continuation.validation_started_image
    ctx.validation_resolved_image = continuation.validation_resolved_image
    ctx.validation_resource_allocation = continuation.validation_resource_allocation
    ctx.orbit_verify_provenance = continuation.orbit_verify_provenance
    ctx.phases = list(continuation.phases)
    ctx.segments = list(continuation.segments)
    ctx.validation_rounds = list(continuation.validation_rounds)
    ctx.scored_round = continuation.scored_round
    ctx.validation_prompts = dict(continuation.validation_prompts)
    ctx.move_prompts = dict(continuation.move_prompts)
    ctx.validation_judge_invocations = tuple(
        JudgeInvocation.from_dict(item) for item in continuation.validation_judge_invocations
    )
    ctx.harness_execution_counter = continuation.harness_execution_counter


def _write_lock(
    ctx: EpisodeContext,
    task: Task,
    inputs: ProvenanceInputs,
    *,
    seed: int,
    verification_skipped: bool = False,
) -> RunLock | None:
    """Bind the verdict to everything that produced it.

    An episode that died before provisioning has no image digest, and inventing one
    would be worse than having no lock: the point of the record is that every field in
    it was observed. Such a run simply cannot be reported, which is the correct outcome.
    """
    if ctx.resolved_image is None or ctx.resource_allocation is None:
        return None

    # What ran, not what was asked for. The harness resolves its version while installing,
    # which is after these inputs were built.
    if ctx.agent_version:
        inputs = replace(
            inputs, agent=inputs.agent.model_copy(update={"version": ctx.agent_version})
        )
    invocations = tuple(item for item in ctx.judge_invocations if isinstance(item, JudgeInvocation))
    validations = tuple(
        item for item in ctx.validation_judge_invocations if isinstance(item, JudgeInvocation)
    )
    if invocations or validations:
        endpoints = judge_endpoints(ctx.verification_config)
        agent_judge = ctx.verification_config.agent
        project = partial(
            judge_provenance,
            endpoints=endpoints,
            agent_authentication=agent_judge.authentication if agent_judge else "api-key",
        )
        inputs = replace(
            inputs, judges=project(validations, placement="validate") + project(invocations)
        )
    observed_asset = task.asset_observation
    asset = (
        AssetProvenance(
            repository=observed_asset.repository,
            task_path=observed_asset.task_path,
            commit=observed_asset.commit,
            dirty=observed_asset.dirty,
            digest=observed_asset.digest,
            shared_commits=observed_asset.shared_commits,
        )
        if observed_asset is not None
        else None
    )
    lock = build_lock(
        inputs,
        ctx.spec,
        resolved_image=ctx.resolved_image,
        allocation=ctx.resource_allocation,
        task_digest=task.task_digest,
        non_verifier_digest=task.non_verifier_digest,
        prepared_image=ctx.started_image,
        sandbox=ctx.sandbox_identity,
        asset=asset,
        verifier_resolved_image=ctx.verifier_resolved_image,
        verifier_allocation=ctx.verifier_resource_allocation,
        prepared_verifier_image=ctx.verifier_started_image,
        validated=bool(inputs.validation_rounds) or bool(ctx.validation_rounds),
        validation_resolved_image=ctx.validation_resolved_image,
        validation_allocation=ctx.validation_resource_allocation,
        prepared_validation_image=ctx.validation_started_image,
        orbit_verify=ctx.orbit_verify_provenance,
        termination=ctx.limit_termination,
        sandbox_outcomes=ctx.sandbox_outcomes,
        resumed_from=ctx.resumed_from,
        variables=ctx.variables.provenance,
        harbor=task.harbor,
        warnings=task.warnings,
        seed=seed,
        verification_skipped=verification_skipped,
        # The agent was to receive rounds, or calibration's validation check ran.
        validation_stage="tests"
        if ctx.validation_stage is Stage.TESTS
        and (bool(inputs.validation_rounds) or bool(ctx.validation_rounds))
        else "validation",
    )
    return lock


def _gateway_refusal(session: GatewaySession | None) -> LimitTermination | None:
    refusal = session.refusal if session is not None else None
    if refusal is None:
        return None
    return LimitTermination(
        layer="gateway",
        name=refusal.limit,
        configured_value=refusal.value,
        observed_value=refusal.observed,
        reason="the Gateway refused a model call",
    )


def _model_provider_failure(session: GatewaySession | None) -> str | None:
    failure = session.failure if session is not None else None
    if failure is None:
        return None
    return failure.describe(asyncio.get_running_loop().time())


def _exhausted(status: Status, resources: Resources) -> tuple[str, int] | None:
    """The resource ``status`` records the agent's Sandbox was lost to, with the value its
    Task declares, which the RunLock's termination names; None for any other status."""
    if status is Status.MEMORY_EXHAUSTED:
        return "memory_mb", resources.memory_mb
    if status is Status.STORAGE_EXHAUSTED:
        return "storage_mb", resources.storage_mb
    return None


def _agents_sandbox(task: Task, ctx: EpisodeContext, phase: str | None) -> bool:
    """Whether a Sandbox lost in ``phase`` holds the agent's work: the one it ran in, from
    its phase on, installing its Harness included, holds what it left there, processes and
    files in memory too. Setup and a verifier of its own run the Task's code alone, beside
    the agent's files at most."""
    own = task.spec.verify.environment_mode is not VerificationMode.SHARED
    return ctx.agent_started and not (own and phase == Phase.VERIFY.value)


def _phase_of(error: BaseException, recorded_phase: object = None) -> str | None:
    if isinstance(error, PhaseTimeoutError):
        return error.phase
    if isinstance(recorded_phase, str):
        return recorded_phase
    if isinstance(error, TaskError):
        return Phase.VERIFY.value
    return None
