"""Build episode Sandbox requests and acquire verifiers through the episode lease."""

from __future__ import annotations

from pathlib import PurePath, PurePosixPath, PureWindowsPath
from typing import TypedDict

from orbit.core.capability import round_verifier_resources
from orbit.core.config import RunTimeouts
from orbit.core.episode import EpisodeContext
from orbit.core.errors import TaskError
from orbit.core.sandbox import (
    PreparedTaskImage,
    Sandbox,
    SandboxRequest,
    SandboxRole,
    ShownDirectory,
)
from orbit.core.taskspec import (
    NetworkPolicy,
    OperatingSystem,
    Resources,
    TaskSpec,
    VerificationMode,
    VerifySpec,
)
from orbit.run.assets import mounted_assets
from orbit.run.gpu import when_idle


async def acquire(
    ctx: EpisodeContext, request: SandboxRequest, *, validation: bool = False
) -> Sandbox:
    """A lease after any local GPU queue, including when restoring a snapshot."""
    if validation:
        return await when_idle(lambda: ctx.sandboxes.acquire(request, validation=True), ctx)
    return await when_idle(lambda: ctx.sandboxes.acquire(request), ctx)


def _visible_dir(operating_system: OperatingSystem) -> PurePath:
    """Where the agent finds the copy of the stage that validates, where the Task shows it:
    outside every directory the agent owns, and written by the framework, so the agent
    reads it and, without sudo, cannot change it."""
    if operating_system is OperatingSystem.WINDOWS:
        return PureWindowsPath("C:/validation")
    return PurePosixPath("/opt/validation")


def shown_directory(ctx: EpisodeContext) -> ShownDirectory | None:
    """The stage that validates, where the Task shows it to the agent of each solver."""
    if not ctx.spec.validation_visible or ctx.shown_stage is None:
        return None
    return ShownDirectory(source=str(ctx.shown_stage), target=str(_visible_dir(ctx.spec.os)))


#: A handle that stands for the snapshot a solver is yet to be saved as, in a request whose
#: needs alone are asked.
_PENDING = "pending"


def _separate_verifier(spec: TaskSpec, validations: int) -> Resources | None:
    """The resources of a separate verifier that may mount views of the volumes of a
    solver of ``spec`` with ``validations`` rounds still to come: the larger in each
    dimension of ``tests/``'s separate verifier and the rounds'."""
    if not spec.volume_candidates:
        return None
    placed = [spec.verify] + ([spec.validation_spec] if validations else [])
    sizes = [
        each.resources.as_resources()
        for each in placed
        if each.environment_mode is VerificationMode.SEPARATE and each.resources is not None
    ]
    if not sizes:
        return None
    return sizes[0].model_copy(
        update={
            "cpus": max(size.cpus for size in sizes),
            "memory_mb": max(size.memory_mb for size in sizes),
            "gpus": max(size.gpus for size in sizes),
            "nodes": max(size.nodes for size in sizes),
        }
    )


class _Network(TypedDict):
    network: NetworkPolicy
    proxy_url: str
    proxy_token: str


def network_settings(ctx: EpisodeContext, network: NetworkPolicy) -> _Network:
    """A request's ``network``, with the egress proxy and the episode's egress session under
    a proxied policy: the relay presents that session, whose policy is that of the phase that
    runs, never the agent's model session."""
    proxied = network.proxied
    return {
        "network": network,
        "proxy_url": ctx.proxy_url if proxied else "",
        "proxy_token": ctx.egress_token if proxied else "",
    }


def solver_request(
    ctx: EpisodeContext, *, validations: int, image: PreparedTaskImage | None = None
) -> SandboxRequest:
    """The solver's request; one that ``validations`` still to come save asks for a leaf
    that saves that many snapshots in a row, and more
    (:func:`~orbit.core.capability.solver_saves`), and that serves the verifier that
    boots from its snapshot too."""
    spec = ctx.spec
    mode = spec.verify.environment_mode
    return SandboxRequest(
        episode_id=ctx.episode_id,
        os=spec.os,
        role=SandboxRole.SHARED if mode is VerificationMode.SHARED else SandboxRole.SOLVER,
        prepared_image=image or ctx.prepared_image,
        snapshot_verifier=spec.verify.resources.as_resources()
        if mode is VerificationMode.SNAPSHOT and spec.verify.resources is not None
        else None,
        round_verifier=round_verifier_resources(spec, validations),
        verifier_network_mode=spec.verify.network.mode,
        round_verifier_network_mode=spec.validation_spec.network.mode,
        planned_saves=validations,
        volumes=spec.volume_candidates,
        shown=shown_directory(ctx),
        asset_mounts=mounted_assets(ctx.task_dir, spec.mounts, ctx.shared_inputs)
        if spec.mounts
        else (),
        separate_verifier=_separate_verifier(spec, validations),
        resources=spec.resources,
        **network_settings(ctx, spec.solver_network),
        gateway_url=ctx.session.gateway_url or None,
        env={"ORBIT_EPISODE_ID": ctx.episode_id},
        sudo=spec.resources.sudo,
        user=spec.image.user,
    )


def verifier_request(
    timeouts: RunTimeouts,
    ctx: EpisodeContext,
    *,
    placed: VerifySpec | None = None,
    snapshot: str | None = None,
    volumes_from: str | None = None,
    image: PreparedTaskImage | None = None,
) -> SandboxRequest:
    """A verifier of its own, where ``placed`` puts it, as ``tests/``'s by default: of its
    image, mounting views of the volumes of the solver's snapshot ``volumes_from`` if
    given, or booted from the solver's ``snapshot`` with the solver's ``image``."""
    shared_round = placed is not None and placed.environment_mode is VerificationMode.SHARED
    validation = shared_round or (placed is not None and placed is ctx.spec.validation)
    placed = placed or ctx.spec.verify
    resources = (
        round_verifier_resources(ctx.spec)
        if shared_round
        else (placed.resources.as_resources() if placed.resources is not None else None)
    )
    own = ctx.prepared_validation_image if validation else ctx.prepared_verifier_image
    prepared = (image or ctx.prepared_image) if snapshot else own
    if resources is None or prepared is None:
        raise TaskError("the verifier's image and resources were not prepared")
    return SandboxRequest(
        episode_id=ctx.episode_id,
        os=ctx.spec.os,
        role=SandboxRole.VERIFIER,
        prepared_image=prepared,
        snapshot=snapshot,
        asset_mounts=mounted_assets(
            ctx.task_dir, (ctx.spec.mounts if snapshot else ()) + placed.mounts, ctx.shared_inputs
        )
        if (snapshot and ctx.spec.mounts) or placed.mounts
        else (),
        volumes_from=volumes_from,
        duration_sec=timeouts.verification(ctx.spec, validation=validation),
        resources=resources,
        **network_settings(ctx, placed.network),
        gateway_url=ctx.session.gateway_url or None,
        env={"ORBIT_EPISODE_ID": ctx.episode_id},
        sudo=False,
        user=ctx.spec.image.user if shared_round else (placed.image or ctx.spec.image).user,
    )


async def provision_verifier(
    timeouts: RunTimeouts,
    ctx: EpisodeContext,
    *,
    snapshot: str | None = None,
    volumes_from: str | None = None,
    image: PreparedTaskImage | None = None,
) -> Sandbox:
    """The verifier of ``tests/``, recorded in the RunLock."""
    sandbox = await acquire(
        ctx,
        verifier_request(timeouts, ctx, snapshot=snapshot, volumes_from=volumes_from, image=image),
    )
    ctx.verifier_started_image = sandbox.request.prepared_image
    ctx.verifier_resolved_image = sandbox.resolved_image
    ctx.verifier_resource_allocation = sandbox.allocation
    return sandbox


async def viewed_volumes(
    timeouts: RunTimeouts, ctx: EpisodeContext, solver: Sandbox, placed: VerifySpec, *, saved: bool
) -> tuple[str, ...]:
    """The volumes a separate verifier, where ``placed`` puts it, mounts views of from the
    solver's snapshot: those the solver mounted, when the solver's leaf serves that
    verifier and, unless the solver is ``saved`` anyway, saves it once more, which a kept
    solver is not. None otherwise, and they are copied as any artifact is."""
    if placed.environment_mode is not VerificationMode.SEPARATE or not solver.volumes:
        return ()
    if not saved and solver.request.retention == "keep":
        return ()
    request = verifier_request(timeouts, ctx, placed=placed, volumes_from=_PENDING)
    if not await ctx.sandboxes.serves_views(solver, request, saved=saved):
        return ()
    return solver.volumes


async def provision_validation_verifier(
    timeouts: RunTimeouts,
    ctx: EpisodeContext,
    handle: str,
    image: PreparedTaskImage | None,
    viewed: tuple[str, ...],
) -> Sandbox:
    """A validation round's verifier, as ``[verifier.validation]`` over ``[verifier]``
    places one: booted from the round's snapshot, with the solver's resources and no
    sudo when shared and its own when a snapshot verifier, or of its image when separate,
    mounting views of the snapshot's ``viewed`` volumes, the first recorded in the
    RunLock. Retention never keeps it."""
    spec = ctx.spec
    validation = spec.validation_spec
    mode = validation.environment_mode
    request = verifier_request(
        timeouts,
        ctx,
        placed=validation,
        snapshot=None if mode is VerificationMode.SEPARATE else handle,
        volumes_from=handle if viewed and mode is VerificationMode.SEPARATE else None,
        image=image,
    )
    sandbox = await acquire(ctx, request, validation=True)
    if mode is not VerificationMode.SHARED and ctx.validation_resolved_image is None:
        ctx.validation_started_image = sandbox.request.prepared_image
        ctx.validation_resolved_image = sandbox.resolved_image
        ctx.validation_resource_allocation = sandbox.allocation
    return sandbox
