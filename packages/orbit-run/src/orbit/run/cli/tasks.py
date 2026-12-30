"""Task-oriented CLI workflows shared by the Typer commands."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import uuid
from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Literal

import typer

from orbit.core.calibration import (
    CalibrationAttempt,
    CalibrationCheck,
    CalibrationEngine,
    CalibrationNotice,
    CalibrationObservation,
    CaseCalibrationObservation,
    TaskCalibrationObservation,
)
from orbit.core.capability import round_verifier_resources
from orbit.core.config import (
    RunConfig,
    load_run_config,
    select_agent_name,
)
from orbit.core.errors import (
    ConfigError,
    OrbitError,
    TaskDefinitionError,
)
from orbit.core.fleet import RunPlan
from orbit.core.harness import EffectiveAgentResources
from orbit.core.ids import content_hash, task_component
from orbit.core.lock import (
    AssetProvenance,
    RunLock,
)
from orbit.core.result import ResultRecord
from orbit.core.sandbox import (
    ImageKind,
    PreparedTaskImage,
)
from orbit.core.task import Stage, TaskAssetObservation
from orbit.core.taskspec import CalibrationCase, Expectation, VerificationMode
from orbit.core.verdict import Status, Verdict
from orbit.run.assets import observe_task_assets
from orbit.run.episode import (
    EpisodeResult,
    check_retention,
)
from orbit.run.execution import (
    EpisodeRunner,
    read_episode_result,
    resolve_variables,
    start_episode_services,
)
from orbit.run.harnesses.builtin import OracleHarness
from orbit.run.ledger import Ledger, episode_identity
from orbit.run.lint import lint_repository
from orbit.run.protocol.episode_protocol import (
    validation_rounds,
)
from orbit.run.provenance import (
    ProvenanceInputs,
    agent_provenance,
    framework_provenance,
    gateway_provenance,
)
from orbit.run.providers import ProviderRegistry
from orbit.run.providers.cluster import ClusterProvider
from orbit.run.providers.fleet import FleetClient, FleetProvider
from orbit.run.recording import atomic_write_json
from orbit.run.retained import (
    ContinuedEpisode,
    RetainedEpisode,
    build_resume,
    load_continued_episode,
    retained_source_episodes,
)
from orbit.run.solver import build_harness, solver_subscription, task_agent_resources
from orbit.run.sources import resolve
from orbit.run.subscription import (
    resolve_authentication,
)
from orbit.run.task_images import (
    ImagePreparationResult,
    ImagePreparationStep,
    ImageRole,
    prepare_task_image_result,
    prepare_verifier_image_result,
    resolve_image_kinds,
    shares_verifier_image,
    validates_separately,
)
from orbit.run.tasksets.manifest import ManifestTask, load_tasks
from orbit.run.verification import preflight_judges

EXIT_SOME_FAILED = 2
EXIT_BAD_REFERENCE = 3
PRESET_DIR = Path(__file__).resolve().parents[1] / "presets"

# --- internals ---


def _config(
    config: Path | None,
    overrides: list[str] | None,
    *,
    agent: str | None,
    model: str | None,
) -> RunConfig:
    if config is None and (default_config := os.environ.get("ORBIT_RUN_CONFIG")):
        config = Path(default_config).expanduser()
    flags = [*(overrides or [])]
    if agent is not None:
        flags.append(f"agent.name={agent}")
    if model:
        flags.append(f"agent.model={model}")
    try:
        selected = select_agent_name(run_path=config, overrides=flags)
        preset = PRESET_DIR / f"{selected}.toml"
        if not preset.is_file():
            preset = None
        return load_run_config(preset_path=preset, run_path=config, overrides=flags)
    except OrbitError as error:
        typer.echo(f"configuration error: {error}", err=True)
        raise typer.Exit(EXIT_BAD_REFERENCE) from error


async def _run_one(
    reference: str,
    settings: RunConfig,
    runs_dir: Path,
    run_id: str | None = None,
    require_reportable: bool = False,
    continue_from: Path | None = None,
    message: str | None = None,
    restore_native_logs: bool = False,
) -> int:
    try:
        authentication = resolve_authentication(settings.agent)
        harness = build_harness(settings)
        subscription = await solver_subscription(authentication, settings, harness)
    except OrbitError as error:
        typer.echo(f"{error}", err=True)
        return EXIT_BAD_REFERENCE
    async with AsyncExitStack() as cleanup:
        providers = ProviderRegistry(settings)
        cleanup.push_async_callback(providers.close)
        try:
            resolved = resolve(reference)
            tasks = _load(
                resolved.task_dir,
                force_build=settings.force_build,
                oracle=settings.agent.name == "oracle",
            )
            for task in tasks:
                harness.validate_os(task.spec.os)
                # Its Sandboxes plan for every round.
                task.validations = validation_rounds(
                    task,
                    harness,
                    settings.validation_rounds,
                    skip_verification=settings.verification.skip,
                )
            oracle = settings.agent.name == "oracle"
            agent_env, agent_mcp_headers = resolve_variables(
                tasks, settings, oracle=oracle, agent=not oracle
            ) or (None, ())
            resources = [task_agent_resources(task, settings, resolved.source) for task in tasks]
            for resource in resources:
                harness.validate_resources(resource)
            await preflight_judges(tasks, settings.verification)
            continued = (
                load_continued_episode(
                    continue_from, tasks, settings, restore_native_logs=restore_native_logs
                )
                if continue_from is not None
                else None
            )
            await _prepare_images(tasks, providers, continued)
            resume = (
                build_resume(continued, tasks[0], settings, harness, providers, message)
                if continued is not None
                else None
            )
            await providers.preflight(
                tasks, reattaching=resume is not None and resume.attach is not None
            )
            services = await start_episode_services(settings, authentication, subscription, tasks)
        except OrbitError as error:
            typer.echo(f"{error}", err=True)
            return EXIT_BAD_REFERENCE
        cleanup.push_async_callback(services.stop)

        run_id = run_id or uuid.uuid4().hex[:8]
        run_dir = runs_dir / run_id
        profile = authentication.profile_slot_id or "none"
        typer.echo(
            f"auth  harness={settings.agent.name} provider={authentication.provider or 'none'} "
            f"requested={authentication.requested} effective={authentication.mode} "
            f"source={settings.authentication_source} model={settings.agent.model} "
            f"profile={profile}"
        )

        ledger = Ledger(run_dir)
        cleanup.callback(ledger.close)
        ledger.open_run(run_id, settings.config_hash)
        failures = 0
        total = len(tasks) * settings.episodes
        episodes = EpisodeRunner(
            settings,
            providers,
            harness,
            authentication,
            services,
            run_dir,
            ledger,
            await _plan_on_fleet(
                [(task, settings.episodes) for task in tasks], providers, settings, label=run_id
            ),
            on_retry=_report_retry,
            resume=resume,
            continue_from=continue_from,
            message=message,
            restore_native_logs=restore_native_logs,
        )

        # Episodes of one task are independent by construction — separate sandbox, separate
        # gateway session, separate run directory — so the only thing bounding them is what
        # the host can hold. One at a time is the default because a VM guest is measured in
        # gigabytes, and four of those is a choice an operator should make deliberately.
        gate = asyncio.Semaphore(settings.concurrency)

        async def one(
            task: ManifestTask,
            episode_id: str,
            inputs: ProvenanceInputs,
            agent_resources: EffectiveAgentResources,
        ) -> Status | None:
            async with gate:
                result = await episodes.run(task, episode_id, inputs, agent_resources)

            _report(result)
            reportable = _check_reportable(result)
            unusable = require_reportable and not reportable
            return (
                None
                if result.verdict.status is Status.COMPLETED and not unusable
                else result.verdict.status
            )

        interrupted: dict[str, list[str]] = defaultdict(list)
        completed: dict[str, list[Path]] = defaultdict(list)
        if settings.resume:
            for row in ledger.episodes(run_id):
                if row.succeeded:
                    completed[row.identity].append(run_dir / row.episode_path)
                elif row.status == "interrupted" and services.dispatcher is not None:
                    marker = services.dispatcher.pending(run_dir, row.episode_id)
                    if marker is not None and marker.is_file():
                        interrupted[row.identity].append(row.episode_id)
        pending = []
        for task, agent_resources in zip(tasks, resources, strict=True):
            inputs = ProvenanceInputs(
                source=resolved.source,
                agent=agent_provenance(
                    harness,
                    settings.agent.model,
                    settings,
                    agent_resources,
                    authentication=authentication.provenance(
                        source=settings.authentication_source,
                        cli_version=harness.version(),
                    ),
                    agent_env=agent_env,
                    agent_mcp_headers=agent_mcp_headers,
                ),
                gateway=gateway_provenance(settings),
                config_hash=settings.config_hash,
                timeouts=settings.timeouts,
                validation_rounds=task.validations,
            )
            if task.prepared_image is None:
                raise TaskDefinitionError(f"solver image was not prepared for {task.spec.name}")
            identity = episode_identity(
                task.spec,
                task_digest=task.task_digest,
                image_digest=task.prepared_image.prepared_identity,
                agent=f"{inputs.agent.harness}@{inputs.agent.version}",
                seed=settings.seed,
                reuse_hash=settings.reuse_hash,
                resources_digest=agent_resources.digest,
                assets=task.asset_observation,
                resumed_from=resume.source if resume is not None else None,
            )
            done = 0
            for previous in _reusable_results(task, completed.get(identity, ())):
                done += 1
                typer.echo(f"skip  {task.spec.name}: {previous.episode_id} already complete")
                if not _check_reportable(previous) and require_reportable:
                    failures += 1
                if done == settings.episodes:
                    break
            for _ in range(settings.episodes - done):
                if interrupted[identity]:
                    episode_id = interrupted[identity].pop()
                    pending.append(one(task, episode_id, inputs, agent_resources))
                    continue
                episode_id = f"{task_component(task.spec.name)}-{uuid.uuid4().hex[:8]}"
                ledger.queue_episode(
                    episode_id=episode_id,
                    run_id=run_id,
                    identity=identity,
                    spec=task.spec,
                    episode_path=episode_id,
                )
                pending.append(one(task, episode_id, inputs, agent_resources))

        # One failing episode is a result, not an abort: the others are still work someone
        # asked for, and a run that stops at the first failure reports a smaller sample
        # than it took.
        for outcome in await asyncio.gather(*pending, return_exceptions=True):
            if isinstance(outcome, BaseException):
                typer.echo(f"error: {outcome}")
                failures += 1
            elif outcome is not None:
                failures += 1

    typer.echo(f"run {run_id}: {total - failures}/{total} completed")
    return 0 if failures == 0 else EXIT_SOME_FAILED


async def _reverify(
    reference: str,
    source_run: Path,
    settings: RunConfig,
    runs_dir: Path,
) -> int:
    """Reverify retained solver episodes without launching their Harness again.

    ``settings`` configure a Run of no agent, as ``orbit reverify`` composes them: each of its
    episodes takes the path any Run's episode takes, verifying the solver an earlier episode
    kept in place of an agent.
    """
    async with AsyncExitStack() as cleanup:
        providers = ProviderRegistry(settings)
        cleanup.push_async_callback(providers.close)
        try:
            authentication = resolve_authentication(settings.agent)
            harness = build_harness(settings)
            resolved = resolve(reference)
            tasks = _load(resolved.task_dir, force_build=settings.force_build)
            by_name = {str(task.spec.name): task for task in tasks}
            sources = retained_source_episodes(source_run)
            # A kept solver can hold what its agent received, so the Run's [agent.env] and MCP
            # headers are resolved for their credentials to be redacted; no command here
            # receives them.
            resolve_variables(tasks, settings, oracle=False, agent=True)
            await preflight_judges(tasks, settings.verification)
            matched = []
            for source in sources:
                task = by_name.get(str(source.lock.task.name))
                if task is None:
                    continue
                matched.append(task)
                declared, recorded = task.spec.image, source.lock.image.declaration
                if declared.kind is None and declared.ref == recorded.ref:
                    # The solver is reused, not prepared: its image is of the kind its run read.
                    declared = declared.model_copy(update={"kind": recorded.kind})
                    task.spec = task.spec.model_copy(update={"image": declared})
            # Task by Task: an image no registry answers for fails only the Task that names it.
            unique = list(dict.fromkeys(matched))
            outcomes = await asyncio.gather(
                *(resolve_image_kinds([task]) for task in unique), return_exceptions=True
            )
            unclassified: dict[str, BaseException] = {}
            for task, outcome in zip(unique, outcomes, strict=True):
                if isinstance(outcome, (OrbitError, OSError, ValueError)):
                    unclassified[str(task.spec.name)] = outcome
                elif isinstance(outcome, BaseException):
                    raise outcome
            # Each solver is the one its source episode kept, on the Provider that kept it, and
            # so is a snapshot verifier's, which is selected with its source below.
            _note(
                await providers.select(
                    [
                        task
                        for task in unique
                        if str(task.spec.name) not in unclassified
                        and task.spec.verify.environment_mode is not VerificationMode.SNAPSHOT
                    ],
                    solvers=False,
                )
            )
            services = await start_episode_services(settings, authentication, None, unique)
        except (OrbitError, OSError, ValueError) as error:
            typer.echo(str(error), err=True)
            return EXIT_BAD_REFERENCE
        cleanup.push_async_callback(services.stop)

        run_id = f"reverify-{uuid.uuid4().hex[:8]}"
        run_dir = runs_dir / run_id
        ledger = Ledger(run_dir)
        cleanup.callback(ledger.close)
        ledger.open_run(run_id, settings.config_hash)
        # The Fleet hears of each episode; its plan is of solvers, and a reverification boots
        # none.
        episodes = EpisodeRunner(
            settings,
            providers,
            harness,
            authentication,
            services,
            run_dir,
            ledger,
            providers.fleet,
            on_retry=_report_retry,
        )
        failures = 0
        planned: list[tuple[ManifestTask, RetainedEpisode, str, ProvenanceInputs]] = []
        for source in sources:
            source_result, source_lock, retained = source.result, source.lock, source.solver
            task = by_name.get(str(source_lock.task.name))
            if task is None:
                typer.echo(
                    f"source episode {source_result.episode_id} does not match the selected Task",
                    err=True,
                )
                failures += 1
                continue
            if (unread := unclassified.get(str(task.spec.name))) is not None:
                typer.echo(f"{task.spec.name}: {unread}", err=True)
                failures += 1
                continue
            if (
                source_lock.task.non_verifier_digest is None
                or task.non_verifier_digest != source_lock.task.non_verifier_digest
            ):
                typer.echo(
                    f"{task.spec.name}: content outside tests/ changed or source evidence is "
                    "missing; run the solver again",
                    err=True,
                )
                failures += 1
                continue
            if (
                source_lock.validation_rounds
                and source_lock.validation_stage == "tests"
                and task.task_digest != source_lock.task.content_digest
            ):
                # Its agent received tests/'s results, so tests/ is part of what it did.
                typer.echo(
                    f"{task.spec.name}: tests/ validated the source agent's rounds and the Task "
                    "changed since; run the solver again",
                    err=True,
                )
                failures += 1
                continue
            if task.spec.image != source_lock.image.declaration:
                typer.echo(
                    f"{task.spec.name}: its image differs from the source run's; "
                    "run the solver again",
                    err=True,
                )
                failures += 1
                continue
            try:
                observed_assets = observe_task_assets(task)
            except OrbitError as error:
                typer.echo(f"{task.spec.name}: {error}", err=True)
                failures += 1
                continue
            if not _same_assets(source_lock.asset, observed_assets):
                typer.echo(
                    f"{task.spec.name}: Task assets differ from the source run or are not "
                    "committed; run the solver again",
                    err=True,
                )
                failures += 1
                continue
            if source_lock.resources is None:
                typer.echo(f"{task.spec.name}: source RunLock has no solver allocation", err=True)
                failures += 1
                continue
            mode = task.spec.verify.environment_mode
            snapshot = mode is VerificationMode.SNAPSHOT
            # A separate verifier takes its solver running or as a snapshot.
            if mode is not VerificationMode.SEPARATE and snapshot != (
                retained.outcome == "snapshotted"
            ):
                typer.echo(
                    f"{task.spec.name}: "
                    + (
                        "its verifier boots from a snapshot of the source episode's solver, and "
                        f"episode {source_result.episode_id} kept its solver running instead; "
                        "run the solver again with sandbox_retention.solver = 'snapshot'"
                        if snapshot
                        else f"episode {source_result.episode_id} kept only a snapshot of its "
                        "solver, and its verification needs the solver running; run the solver "
                        "again with sandbox_retention.solver = 'keep'"
                    ),
                    err=True,
                )
                failures += 1
                continue
            if "verifier" in retained.roles and (
                task.spec.verify.environment_mode is not VerificationMode.SHARED
            ):
                typer.echo(
                    f"{task.spec.name}: episode {source_result.episode_id} kept the Sandbox its "
                    "shared verifier ran in, whose disk holds what that verifier changed, and "
                    f"{task.spec.verify.environment_mode} verification needs the solver as its "
                    "agent left it; run the solver again with this Task",
                    err=True,
                )
                failures += 1
                continue
            task = copy.copy(task)
            task.provider = source_lock.resources.effective.provider
            try:
                task.asset_observation = observed_assets
                task.prepared_image = await _reused_solver_image(task, source_lock, providers)
                if snapshot:
                    # Booted from the snapshot, which only the Provider that saved it holds.
                    _note(await providers.select([task], solvers=False))
                prepared = await prepare_verifier_image_result(
                    task, providers.get(task.verifier_provider or task.provider)
                )
                task.prepared_verifier_image = prepared.image if prepared is not None else None
            except OrbitError as error:
                typer.echo(str(error), err=True)
                failures += 1
                continue

            inputs = ProvenanceInputs(
                source=resolved.source,
                agent=source_lock.agent,
                gateway=source_lock.gateway,
                config_hash=settings.config_hash,
                timeouts=settings.timeouts,
                # What the agent whose state it verifies received.
                validation_rounds=source_lock.validation_rounds,
            )
            episode_id = f"{source_result.episode_id}-reverify-{uuid.uuid4().hex[:6]}"
            ledger.queue_episode(
                episode_id=episode_id,
                run_id=run_id,
                identity=episode_identity(
                    task.spec,
                    task_digest=task.task_digest,
                    image_digest=task.prepared_image.prepared_identity,
                    agent=f"reverify-{source_result.episode_id}",
                    seed=source_lock.seed,
                    reuse_hash=settings.reuse_hash,
                    assets=observed_assets,
                ),
                spec=task.spec,
            )
            planned.append((task, source, episode_id, inputs))
        try:
            await providers.preflight(
                [task for task, *_ in planned],
                solvers=False,
                reattaching=any(source.solver.outcome == "retained" for _, source, *_ in planned),
            )
        except OrbitError as error:
            typer.echo(str(error), err=True)
            return EXIT_BAD_REFERENCE
        for task, source, episode_id, inputs in planned:
            try:
                result = await episodes.run(
                    task, episode_id, inputs, EffectiveAgentResources(), reverifies=source
                )
            except OrbitError as error:
                typer.echo(f"{task.spec.name}: {error}", err=True)
                failures += 1
                continue
            _report(result)
            if result.verdict.status is not Status.COMPLETED:
                failures += 1
        typer.echo(f"reverification run: {run_dir}")
        return 0 if failures == 0 else EXIT_SOME_FAILED


async def _reused_solver_image(
    task: ManifestTask, lock: RunLock, providers: ProviderRegistry
) -> PreparedTaskImage:
    """The image of the solver ``lock`` recorded, which reverification reuses rather than
    builds again: each source episode owns its exact prepared image and provenance.

    The Fleet prepares images on its Nodes, which keep them under the key the Run gave
    them, so a solver of the Fleet's is named by that key again: its Node still holds the
    image, and the control plane checks the key as it hands the Sandbox over or boots its
    snapshot.
    """
    if task.provider == FleetProvider.name:
        return (await prepare_task_image_result(task, providers.get(task.provider))).image
    image = lock.image
    return PreparedTaskImage(
        kind=image.declaration.kind,
        source="solver-local" if image.source == "local" else "external-ref",
        input_identity=image.input_identity,
        image_source_identity=image.image_source_identity,
        runtime_ref=(
            image.prepared_identity
            if image.declaration.kind is ImageKind.CONTAINER
            else image.runtime_ref
        ),
        prepared_identity=image.prepared_identity,
        base_materials=image.base_materials,
        resolved_reference=image.resolved_reference,
        builder_identity=image.builder_identity,
    )


def _same_assets(recorded: AssetProvenance | None, current: TaskAssetObservation | None) -> bool:
    """Match clean Task inputs even when another Task advanced the dataset."""
    if recorded is None or current is None:
        return recorded is None and current is None
    return (
        not recorded.dirty
        and not current.dirty
        and recorded.commit is not None
        and current.commit is not None
        and (recorded.repository, recorded.task_path) == (current.repository, current.task_path)
        and (
            recorded.digest == current.digest
            if recorded.digest and current.digest
            else recorded.digest == current.digest and recorded.commit == current.commit
        )
    )


def _reusable_results(task: ManifestTask, paths: Sequence[Path]) -> Iterator[EpisodeResult]:
    """The ledger indexes candidates. The episode files decide whether they count."""
    assets = task.asset_observation
    if assets is not None and (assets.dirty or assets.commit is None):
        return
    for path in paths:
        try:
            result = read_episode_result(path)
        except (OSError, ValueError):
            typer.echo(f"cannot reuse {path}: missing or invalid episode records", err=True)
            continue
        if result.episode_id == path.name and result.verdict.status is Status.COMPLETED:
            yield result


def _check_reportable(result: EpisodeResult) -> bool:
    """Say whether this result could back a published number (Constitution III).

    Always said out loud, never silently enforced. Running a task from a local path is
    how authoring works and must stay frictionless, but the run still states plainly
    that the result is not publishable — the failure mode worth designing against is a
    number that quietly loses its provenance, not an author who is told about it.
    ``--require-reportable`` is what turns the statement into a gate.
    """
    if result.lock is None:
        typer.echo("  not reportable: no provenance was recorded", err=True)
        return False
    problems = result.lock.missing_for_report()
    for problem in problems:
        typer.echo(f"  not reportable: {problem}", err=True)
    return not problems


async def _calibrate(reference: str, settings: RunConfig, runs_dir: Path) -> int:
    """Run every calibration case of every selected Task, and record what each scored.

    ``settings`` configure a Run of the oracle, as ``orbit calibrate`` composes them: each case
    is an episode of that Run, which takes the path any Run's episode takes, with the oracle
    making the case's final state in place of an agent.
    """
    async with AsyncExitStack() as cleanup:
        providers = ProviderRegistry(settings)
        cleanup.push_async_callback(providers.close)
        try:
            if settings.verification.skip:
                raise ConfigError("calibration verifies every case: verification.skip cannot apply")
            authentication = resolve_authentication(settings.agent)
            harness = build_harness(settings)
            resolved = resolve(reference)
            tasks = _load(resolved.task_dir, force_build=settings.force_build, oracle=True)
            for task in tasks:
                # Every case checks validation/ too, or tests/ where it validates the agent's
                # rounds, on a snapshot of the same final state.
                task.validations = int(
                    task.validation_stage is Stage.VALIDATION or task.spec.validation_rounds > 0
                )
            resolve_variables(tasks, settings, oracle=True)
            await preflight_judges(tasks, settings.verification)
            await _prepare_images(tasks, providers)
            await providers.preflight(tasks)
            services = await start_episode_services(settings, authentication, None, tasks)
        except OrbitError as error:
            typer.echo(f"{error}", err=True)
            return EXIT_BAD_REFERENCE
        cleanup.push_async_callback(services.stop)

        run_id = f"calibrate-{uuid.uuid4().hex[:8]}"
        run_dir = runs_dir / run_id
        ledger = Ledger(run_dir)
        cleanup.callback(ledger.close)
        ledger.open_run(run_id, settings.config_hash)
        episodes = EpisodeRunner(
            settings,
            providers,
            harness,
            authentication,
            services,
            run_dir,
            ledger,
            await _plan_on_fleet(
                [(task, len(task.spec.calibration)) for task in tasks],
                providers,
                settings,
                label=run_id,
            ),
            on_retry=_report_retry,
        )
        resources = EffectiveAgentResources()
        failures = 0
        observations: list[TaskCalibrationObservation] = []
        # Cases are independent episodes in fresh Sandboxes, so as in `orbit run` only what
        # the host can hold bounds how many run at once; they start in the order
        # calibration.json lists them.
        gate = asyncio.Semaphore(settings.concurrency)

        async def calibrate_case(
            task: ManifestTask, case: CalibrationCase, episode_id: str, inputs: ProvenanceInputs
        ) -> CaseCalibrationObservation:
            # Only a case that ends normally gives its slot back: one that raises keeps it, so
            # no waiting case starts before the group cancels them all.
            await gate.acquire()
            result = await episodes.run(task, episode_id, inputs, resources, case=case.name)
            observed, case_failures = _calibration_check(case, result.verdict, result.run_dir)
            validation = (
                _validation_check(case, result.record, result.run_dir, task.validation_stage)
                if task.validates
                else None
            )
            observation = CaseCalibrationObservation(
                name=case.name,
                expect=case.expectations(),
                attempt=_calibration_attempt(result, run_dir),
                observed=observed,
                failures=case_failures,
                validation=validation,
                passed=not case_failures and (validation is None or validation.passed),
            )
            gate.release()
            typer.echo(_case_line(str(task.spec.name), observation, task.validation_stage))
            return observation

        queued = []
        for task in tasks:
            spec = task.spec
            cases = []
            for case in spec.calibration:
                # Every case is an oracle run of its directory: the same protocol, limits
                # and [solution].env as the Task's reference solution.
                oracle = OracleHarness(case.name)
                episode_id = f"{task_component(spec.name)}-{case.name}-{uuid.uuid4().hex[:8]}"
                inputs = ProvenanceInputs(
                    source=resolved.source,
                    agent=agent_provenance(oracle, "", settings, resources),
                    gateway=gateway_provenance(settings),
                    config_hash=settings.config_hash,
                    timeouts=settings.timeouts,
                )
                identity = episode_identity(
                    spec,
                    task_digest=task.task_digest,
                    image_digest=task.prepared_image.prepared_identity,
                    agent=f"calibration-{case.name}@{oracle.version()}",
                    seed=settings.seed,
                    reuse_hash=settings.reuse_hash,
                    assets=task.asset_observation,
                )
                ledger.queue_episode(
                    episode_id=episode_id,
                    run_id=run_id,
                    identity=identity,
                    spec=spec,
                )
                cases.append((case, episode_id, inputs))
            queued.append((task, cases))

        # A case that fails is recorded as such; an error no case can record cancels the
        # others and ends the calibration, as it did when cases ran one at a time.
        async with asyncio.TaskGroup() as group:
            running = [
                (task, [group.create_task(calibrate_case(task, *entry)) for entry in cases])
                for task, cases in queued
            ]
            for task, started in running:
                # Waiting, unlike awaiting a case, leaves a cancellation to the group,
                # which cancels every case at once.
                await asyncio.wait(started)
                observed = tuple(job.result() for job in started)
                passed = all(case.passed for case in observed)
                observations.append(
                    TaskCalibrationObservation(
                        name=str(task.spec.name),
                        spec_hash=task.spec.spec_hash,
                        cases=observed,
                        passed=passed,
                    )
                )
                failures += 0 if passed else 1
                as_expected = sum(case.passed for case in observed)
                typer.echo(
                    f"{'ok  ' if passed else 'FAIL'}  {task.spec.name}: "
                    f"{as_expected}/{len(observed)} cases as expected"
                )

        framework = framework_provenance()
        observation = CalibrationObservation(
            run_id=run_id,
            engine=CalibrationEngine(version=framework.version, commit=framework.commit),
            tasks=tuple(observations),
        )
        atomic_write_json(run_dir / "calibration.json", observation.model_dump(mode="json"))
        typer.echo(f"calibration run: {run_dir}")
        return 0 if failures == 0 else EXIT_SOME_FAILED


async def _prepare_only(reference: str, settings: RunConfig) -> int:
    try:
        resolved = resolve(reference)
        tasks = _load(resolved.task_dir, force_build=settings.force_build)
        for root in {task.folder.root for task in tasks}:
            findings = lint_repository(root, force_build=settings.force_build)
            if problems := [item for item in findings if item.severity == "error"]:
                raise TaskDefinitionError(
                    "lint: " + "; ".join(str(item) for item in problems)[:2000]
                )
        for task in tasks:
            # The images its own rounds need too, the validation verifier's among them.
            task.validations = task.spec.validation_rounds
        providers = ProviderRegistry(settings)
        try:
            if cluster := settings.sandbox.cluster:
                await resolve_image_kinds(tasks)
                provider = providers.get(cluster.workload_manager)
                assert isinstance(provider, ClusterProvider)
                provider.select_images(tasks)
                results = await _prepare_selected(tasks, providers)
            else:
                results = await _prepare_images(tasks, providers)
        finally:
            await providers.close()
    except OrbitError as error:
        typer.echo(str(error), err=True)
        return EXIT_BAD_REFERENCE

    selected = {
        (str(task.spec.name), role): provider
        for task in tasks
        for role, provider in (
            ("solver", task.provider),
            ("verifier", task.verifier_provider or task.provider),
            ("validation", task.verifier_provider or task.provider),
        )
    }
    for result in results:
        image = result.image
        source = "ref" if image.source == "external-ref" else "local"
        typer.echo(
            f"{result.task} {result.role} provider={selected[result.task, result.role]} "
            f"kind={image.kind} source={source} prepared={image.prepared_identity}"
        )
        for step in result.steps:
            suffix = " ".join(value for value in (step.identity, step.detail) if value is not None)
            typer.echo(f"  {step.name:<20} {step.outcome:<8} {suffix}".rstrip())
    return 0


def _load(path: Path, *, force_build: bool, oracle: bool = False) -> list[ManifestTask]:
    """The Tasks at ``path``, saying once where each departs from Orbit's form."""
    tasks = load_tasks(path, force_build=force_build)
    if oracle:
        missing = [str(task.folder.root) for task in tasks if not task.spec.calibration]
        if missing:
            raise ConfigError(
                "Oracle and calibration require a reference solution in solution/: "
                + ", ".join(missing)
            )
    for task in tasks:
        for warning in task.warnings:
            typer.echo(f"warning  {task.spec.name}: {warning}", err=True)
    return tasks


def _note(notices: tuple[str, ...]) -> None:
    """Say what a selection notes once, at the start of the Run it serves."""
    for notice in notices:
        typer.echo(f"note  {notice}", err=True)


async def _prepare_images(
    tasks: list[ManifestTask],
    providers: ProviderRegistry,
    continued: ContinuedEpisode | None = None,
) -> tuple[ImagePreparationResult, ...]:
    """Select a Provider for every Sandbox, refusing the selection if any is unserved, then
    prepare each image once for each Provider that runs it.

    A ``continued`` solver that boots from a snapshot needs one, and must be selected to the
    Provider that kept it, which alone holds its Sandbox or snapshot. A retention that cannot
    hold for a Task is refused first.
    """
    settings = providers.settings
    for task in tasks:
        check_retention(
            task.spec,
            settings.sandbox_retention,
            validates=task.validates,
            skip_verification=settings.verification.skip,
        )
    await resolve_image_kinds(tasks)
    _note(
        await providers.select(
            tasks,
            snapshots=providers.settings.sandbox_retention.solver == "snapshot"
            or (
                continued is not None
                and continued.retained is not None
                and continued.retained.outcome == "snapshotted"
            ),
        )
    )
    if continued is not None:
        continued.require_keeper(tasks[0])
    return await _prepare_selected(tasks, providers)


async def _prepare_selected(
    tasks: list[ManifestTask], providers: ProviderRegistry
) -> tuple[ImagePreparationResult, ...]:
    """Prepare the selected images with one shared builder on a cluster."""
    selected = providers.get(tasks[0].provider) if tasks and tasks[0].provider else None
    concurrency = selected.config.build_concurrency if isinstance(selected, ClusterProvider) else 1
    slots = asyncio.Semaphore(concurrency)
    locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
    by_source: dict[str, PreparedTaskImage] = {}
    by_identity: dict[tuple[str, ImageKind, str, tuple[str, ...]], PreparedTaskImage] = {}

    async def prepared(
        task: ManifestTask, role: ImageRole, provider: str
    ) -> ImagePreparationResult:
        spec = {
            "solver": task.spec.image,
            "verifier": task.spec.verify.image,
            "validation": task.spec.validation_spec.image,
        }[role]
        assert spec is not None
        key = content_hash(
            {
                "image": role,
                "provider": provider,
                "os": task.spec.os,
                "kind": spec.kind,
                "local": {
                    "solver": task.image_source_digest,
                    "verifier": task.verifier_image_source_digest,
                    "validation": task.validation_image_source_digest,
                }[role],
                "ref": spec.ref,
                "base_ref": spec.base_ref,
                "user": spec.user,
                "build_secrets": spec.build_secrets,
                "keep_alive": spec.keep_alive,
                "multinode": spec.multinode,
            }
        )
        async with locks[key], slots:
            image = None if spec.base_ref is not None else by_source.get(key)
            if image is not None:
                return _reused_result(task, role, image)
            result = await (
                prepare_task_image_result(task, providers.get(provider))
                if role == "solver"
                else prepare_verifier_image_result(task, providers.get(provider), role=role)
            )
            assert result is not None
            image = by_identity.setdefault(
                (provider, result.image.kind, result.image.prepared_identity, spec.build_secrets),
                result.image,
            )
            by_source[key] = image
            return result if image is result.image else _reused_result(task, role, image)

    async def verifier(
        task: ManifestTask,
        role: Literal["verifier", "validation"],
        results: list[ImagePreparationResult],
    ) -> PreparedTaskImage | None:
        """The image of a verifier of its own: its own, or the very one its solver runs."""
        placed = task.spec.validation_spec if role == "validation" else task.spec.verify
        if placed.environment_mode is VerificationMode.SHARED:
            return None
        assert task.verifier_provider is not None
        result = (
            await prepare_verifier_image_result(
                task, providers.get(task.verifier_provider), role=role
            )
            if placed.image is None
            else await prepared(task, role, task.verifier_provider)
        )
        assert result is not None
        results.append(result)
        return result.image

    async def one(task: ManifestTask) -> list[ImagePreparationResult]:
        results: list[ImagePreparationResult] = []
        assert task.provider is not None
        task.asset_observation = observe_task_assets(task)
        solver = await prepared(task, "solver", task.provider)
        results.append(solver)
        task.prepared_image = solver.image
        task.prepared_verifier_image = await verifier(task, "verifier", results)
        task.prepared_validation_image = (
            None
            if not validates_separately(task)
            else task.prepared_verifier_image
            if shares_verifier_image(task)
            else await verifier(task, "validation", results)
        )
        return results

    if not isinstance(selected, ClusterProvider):
        ordered = []
        for task in tasks:
            ordered.extend(await one(task))
        return tuple(ordered)

    # Duplicate sources wait outside the semaphore. A slow shared solver must
    # not block every slot while other Tasks have independent images to build.
    async with selected.build_images():
        pending = [asyncio.create_task(one(task)) for task in tasks]
        try:
            groups = await asyncio.gather(*pending)
            return tuple(result for group in groups for result in group)
        finally:
            for item in pending:
                item.cancel()
            await asyncio.gather(*pending, return_exceptions=True)


def _reused_result(
    task: ManifestTask, role: str, image: PreparedTaskImage
) -> ImagePreparationResult:
    return ImagePreparationResult(
        task=str(task.spec.name),
        role=role,
        image=image,
        steps=(
            ImagePreparationStep("lint", "executed"),
            ImagePreparationStep(
                "artifact-check",
                "reused",
                image.prepared_identity,
                image.runtime_ref,
            ),
        ),
    )


def _calibration_check(
    case: CalibrationCase, verdict: Verdict, episode_dir: Path
) -> tuple[dict[str, float | None], tuple[CalibrationNotice, ...]]:
    """What a case's episode observed of each value the case expects, and how it differs.

    ``reward`` is the episode's stored reward, already rounded. Any other path names a
    number of the Verification Result in ``episode_dir``, read only for this comparison.
    An episode that did not complete fails its case, since a failure is not a score.
    """
    if verdict.status is not Status.COMPLETED or verdict.rewards is None:
        message = f"the episode ended with {_episode_outcome(verdict)}"
        return {}, (CalibrationNotice(code="not_completed", message=message),)
    return _expected_values(
        case, verdict.rewards.get("reward"), episode_dir / "verification.json", validation=False
    )


def _validation_check(
    case: CalibrationCase, record: ResultRecord, episode_dir: Path, stage: Stage
) -> CalibrationCheck:
    """What ``stage``, the one that validates, gave a case's final state, which its episode
    ran once before ``tests/`` scored it, against ``expect_validation``, or ``expect``
    without one."""
    expect = case.expectations(validation=True)
    scored = next(iter(record.validation_rounds), None)
    observed: dict[str, float | None] = {}
    if scored is None:
        message = f"the episode ended with {record.status.value} before {stage}/ validated"
        failures: tuple[CalibrationNotice, ...] = (
            CalibrationNotice(code="not_completed", message=message),
        )
    elif scored.status is not Status.COMPLETED:
        failure = scored.failure
        detail = f" ({failure.error_type}: {failure.message})" if failure is not None else ""
        message = f"{stage}/ ended with {scored.status.value}{detail}"
        failures = (CalibrationNotice(code="not_completed", message=message),)
    else:
        path = episode_dir / "validation" / str(scored.index) / "verification.json"
        observed, failures = _expected_values(case, scored.reward, path, validation=True)
    return CalibrationCheck(
        expect=expect, observed=observed, failures=failures, passed=not failures
    )


def _expected_values(
    case: CalibrationCase, reward: float | None, result: Path, *, validation: bool
) -> tuple[dict[str, float | None], tuple[CalibrationNotice, ...]]:
    """Each value a case expects of one verifier's result, ``reward`` and the numbers the
    Verification Result at ``result`` holds at the other paths, and how they differ from it."""
    expect = case.expectations(validation=validation)
    document: object = {}
    if any(path != "reward" for path in expect):
        document = json.loads(result.read_text(encoding="utf-8")) if result.is_file() else {}
    observed: dict[str, float | None] = {}
    failures: list[CalibrationNotice] = []
    for path, expected in expect.items():
        value, absent = (reward, None) if path == "reward" else _result_value(document, path)
        if absent is not None:
            observed[path] = None
            message = f"{path} in the Verification Result {absent}"
            failures.append(CalibrationNotice(code="missing_value", message=message))
            continue
        if isinstance(value, bool) or not isinstance(value, int | float):
            observed[path] = None
            message = f"{path} in the Verification Result is not a number: {value!r:.80}"
            failures.append(CalibrationNotice(code="not_a_number", message=message))
            continue
        observed[path] = float(value)
        if not case.admits(path, value, validation=validation):
            message = f"{path} is {value}, expected {_expectation_text(expected)}"
            failures.append(CalibrationNotice(code="unexpected_value", message=message))
    return observed, tuple(failures)


def _result_value(document: object, path: str) -> tuple[object, str | None]:
    """The value at ``path`` in a Verification Result, else why it has none."""
    names = path.split(".")
    value = document
    for depth, name in enumerate(names):
        if not isinstance(value, dict):
            return None, f"is missing: {'.'.join(names[:depth])} is not an object"
        if name not in value:
            return None, "is missing"
        value = value[name]
    return value, None


def _expectation_text(expected: Expectation) -> str:
    return f"[{expected[0]}, {expected[1]}]" if isinstance(expected, tuple) else str(expected)


def _calibration_attempt(result: EpisodeResult, run_dir: Path) -> CalibrationAttempt:
    result_path = result.run_dir / "result.json"
    lock_path = result.run_dir / "lock.json" if result.lock is not None else None
    return CalibrationAttempt(
        episode_id=result.episode_id,
        status=result.verdict.status,
        rewards=result.verdict.rewards if result.verdict.status is Status.COMPLETED else None,
        lock_path=lock_path.relative_to(run_dir).as_posix() if lock_path else None,
        lock_digest=(
            f"sha256:{hashlib.sha256(lock_path.read_bytes()).hexdigest()}" if lock_path else None
        ),
        result_path=result_path.relative_to(run_dir).as_posix(),
    )


def _case_line(task: str, case: CaseCalibrationObservation, stage: Stage) -> str:
    """One case: the values it observed when it passed, or each way it failed, and those of
    its validation check by ``stage``."""

    def outcome(observed: dict[str, float | None], failures: tuple[CalibrationNotice, ...]) -> str:
        if failures:
            return "; ".join(notice.message for notice in failures)
        return ", ".join(f"{key}={value}" for key, value in observed.items())

    line = outcome(case.observed, case.failures)
    if case.validation is not None:
        line += f"; {stage}/: " + outcome(case.validation.observed, case.validation.failures)
    return f"{'ok  ' if case.passed else 'FAIL'}  {task} {case.name}: {line}"


def _episode_outcome(verdict: Verdict) -> str:
    if verdict.failure is not None:
        return f"{verdict.status.value} ({verdict.failure.error_class}: {verdict.failure.message})"
    return verdict.status.value


async def _plan_on_fleet(
    planned: Sequence[tuple[ManifestTask, int]],
    providers: ProviderRegistry,
    settings: RunConfig,
    *,
    label: str,
) -> FleetClient | None:
    """Tell the Fleet what this Run will ask for, each of its Tasks and how many episodes of
    it run, when any of them runs there.

    The plan only places images and shows progress, so a Fleet that cannot take it is
    reported and the Run goes on.
    """
    items = []
    for task, episodes in planned:
        if task.provider is None or task.prepared_image is None:
            continue
        provider = providers.get(task.provider)
        if not isinstance(provider, FleetProvider):
            continue
        items.append(
            provider.plan_item(
                task.spec.name,
                task.prepared_image,
                task.spec.os,
                task.spec.solver_network,
                task.spec.resources,
                episodes,
                verifier=(
                    task.spec.verify.resources.as_resources()
                    if task.spec.verify.environment_mode is VerificationMode.SNAPSHOT
                    and task.spec.verify.resources is not None
                    else None
                ),
                round_verifier=round_verifier_resources(task.spec, task.validations),
                verifier_network=task.spec.verify.network,
                round_verifier_network=task.spec.validation_spec.network,
                planned_saves=task.validations,
            )
        )
    fleet = providers.fleet
    if fleet is not None and items:
        plan = RunPlan(label=label, concurrency=settings.concurrency, items=tuple(items))
        try:
            reply = await fleet.plan(plan)
        except OrbitError as error:
            typer.echo(f"fleet: the plan was not accepted: {error}", err=True)
        else:
            for assignment in reply.assignments:
                nodes = ", ".join(node.name for node in assignment.nodes)
                typer.echo(f"fleet {assignment.image[:19]} -> {nodes}")
    return fleet


def _report_retry(result: EpisodeResult, retry: int, retries: int) -> None:
    failure = result.record.failure
    reason = f"{failure.error_type}: {failure.message}" if failure is not None else ""
    typer.echo(
        f"retry {retry}/{retries}  {result.episode_id}  after {result.record.status.value}: "
        + " ".join(reason.split())[:1000]
    )


def _report(result: EpisodeResult) -> None:
    verdict = result.verdict
    typer.echo(f"{verdict.status.value}  {result.episode_id}  ({result.duration_sec:.1f}s)")
    if verdict.rewards:
        typer.echo(f"  rewards: {verdict.rewards}")
    if verdict.verification_skipped:
        typer.echo("  no rewards: the Run skipped verification")
    if verdict.failure:
        typer.echo(f"  {verdict.failure.error_class}: {verdict.failure.message}")
    typer.echo(f"  run dir: {result.run_dir}")
