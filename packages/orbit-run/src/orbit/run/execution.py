"""Dispatch Run episodes locally or to cluster jobs and record their outcomes."""

from __future__ import annotations

import contextlib
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from orbit.core.config import (
    KubernetesProviderConfig,
    RunConfig,
    RunTimeouts,
    SandboxRetentionConfig,
)
from orbit.core.episode import EpisodeContinuation, Phase
from orbit.core.errors import (
    ConfigError,
    ProviderCapabilityError,
)
from orbit.core.harness import EffectiveAgentResources, Harness
from orbit.core.lock import (
    AgentProvenance,
    AgentVariableProvenance,
    GatewayProvenance,
    RunLock,
    TaskSource,
)
from orbit.core.result import ResultRecord
from orbit.core.sandbox import (
    PreparedTaskImage,
    Provider,
)
from orbit.core.taskspec import VerificationMode
from orbit.core.verdict import FailureInfo as VerdictFailure
from orbit.core.verdict import Status, Verdict
from orbit.run.agent_resources import declared_mcp_headers
from orbit.run.checkpoints import Checkpoints
from orbit.run.episode import (
    EpisodeResult,
    run_episode,
    run_episode_with_retries,
)
from orbit.run.gateway.proxy import EgressProxy
from orbit.run.gateway.server import Gateway
from orbit.run.gateway.session import Limits, SessionRegistry
from orbit.run.harnesses.builtin import OracleHarness
from orbit.run.ledger import Ledger
from orbit.run.protocol.episode_protocol import (
    EpisodeProtocol,
    Resume,
)
from orbit.run.provenance import (
    ProvenanceInputs,
)
from orbit.run.providers import ProviderRegistry, episode_needs
from orbit.run.providers.cluster import ClusterProvider
from orbit.run.providers.cluster.engine import engine
from orbit.run.providers.cluster.episodes import (
    CONTINUATION,
    CREDENTIALS,
    Dispatcher,
    EpisodeJobSpec,
    credentials,
    finish,
    read_spec,
    write_private,
)
from orbit.run.providers.cluster.managers import current_allocation
from orbit.run.providers.fleet import FleetClient
from orbit.run.retained import (
    RetainedEpisode,
    build_resume,
    load_continued_episode,
    retained_source_episodes,
)
from orbit.run.secrets import (
    find_env_file,
    host_credentials,
    load_env,
    provider_credentials,
    resolve_task_variables,
)
from orbit.run.solver import build_harness, solver_subscription, task_agent_resources
from orbit.run.subscription import (
    ResolvedAuthentication,
    SubscriptionCredential,
    auth_root,
    resolve_authentication,
)
from orbit.run.tasksets.manifest import ManifestTask, load_tasks
from orbit.run.verification import resolve_judge_subscription

#: A reverification keeps the solver it verifies, its source episode's, and only its own
#: verifiers go.
_REVERIFIED = SandboxRetentionConfig(solver="keep", verifier="destroy")


@dataclass
class _Services:
    """What a Run's episodes reach from the process that runs them: on this Host, the Gateway
    and the egress proxy; where the Run uses a cluster, the dispatcher of their jobs, each of
    which starts its own, and the Host's credentials it gives them."""

    gateway: Gateway | None = None
    gateway_url: str = ""
    judge_subscriptions: dict[str, SubscriptionCredential] = field(default_factory=dict)
    limits: Limits | None = None
    proxy: EgressProxy | None = None
    sessions: SessionRegistry | None = None
    dispatcher: Dispatcher | None = None
    secrets: str = ""

    async def stop(self) -> None:
        if self.proxy is not None:
            await self.proxy.stop()
        if self.gateway is not None:
            await self.gateway.stop()


async def start_episode_services(
    settings: RunConfig,
    authentication: ResolvedAuthentication,
    subscription: SubscriptionCredential | None,
    tasks: list[ManifestTask],
) -> _Services:
    """What the Run's episodes reach: :func:`_services` on this Host, or, where the Run uses a
    cluster, the dispatcher of the jobs that run them there."""
    site = settings.sandbox.cluster
    if site is None:
        return await _services(settings, authentication, subscription, tasks)
    # Each episode's job runs its own Gateway; the selected credential is checked here.
    if settings.agent.name not in {"oracle", "nop"} and authentication.mode == "api-key":
        provider_credentials(
            settings.gateway.provider,
            dialect=settings.gateway.dialect,
            base_url=settings.gateway.base_url,
            key_var=settings.gateway.api_key_env,
        )
    return _Services(
        dispatcher=Dispatcher(site, await engine(site)),
        secrets=credentials(
            find_env_file(), host_credentials(_protected(settings)), required=_protected(settings)
        ),
    )


async def _services(
    settings: RunConfig,
    authentication: ResolvedAuthentication,
    subscription: SubscriptionCredential | None,
    tasks: list[ManifestTask],
    *,
    host: str | None = None,
    auth_directory: Path | None = None,
) -> _Services:
    """Start the Gateway the Run's agent or Judges call through, bound at ``host``, and the
    egress proxy its Tasks' networks need."""
    host = host or _gateway_host()
    services = _Services()
    # Tasks can name different Agent Judges. Only the same CLI and version share a login.
    logins: dict[tuple[str, str], SubscriptionCredential] = {}
    needs_gateway = False
    for task in tasks:
        verification = settings.verification.for_task(task.spec)
        needs_gateway |= verification.needs_gateway
        judge = verification.agent_judge
        if verification.skip or judge is None or judge.authentication != "subscription":
            continue
        key = (judge.adapter, judge.version)
        if key not in logins:
            login = await resolve_judge_subscription(verification, directory=auth_directory)
            assert login is not None
            logins[key] = login
        services.judge_subscriptions[task.id] = logins[key]
    if settings.agent.name not in {"oracle", "nop"}:
        if authentication.mode == "subscription":
            assert subscription is not None
            services.gateway = Gateway(subscription=subscription, host=host)
        else:
            api_key, upstream = provider_credentials(
                settings.gateway.provider,
                dialect=settings.gateway.dialect,
                base_url=settings.gateway.base_url,
                key_var=settings.gateway.api_key_env,
            )
            services.gateway = Gateway(
                api_key=api_key, upstream=upstream, dialect=settings.gateway.dialect, host=host
            )
        services.gateway_url = await services.gateway.start()
        services.limits = Limits(
            **{
                key: None if value == "unlimited" else value
                for key, value in settings.gateway.limits.model_dump().items()
            }
        )
    elif needs_gateway:
        # An oracle or a reverification can need a Gateway for the Judges alone.
        services.gateway = Gateway(host=host)
        services.gateway_url = await services.gateway.start()
    services.proxy, services.sessions = await _egress_proxy(tasks, services.gateway, host)
    return services


def _protected(settings: RunConfig) -> tuple[str | None, ...]:
    """The Host credentials explicitly selected by this Run."""
    return (
        settings.gateway.api_key_env,
        settings.sandbox.daytona.api_key_env,
        *(search.key_env for source in settings.agent.mcp_servers if (search := source.web_search)),
    )


def _protocol(
    harness: Harness,
    settings: RunConfig,
    task: ManifestTask,
    rounds: int,
    resume: Resume | None,
    case: str | None = None,
) -> EpisodeProtocol:
    """The protocol of an episode of ``settings``' Run, where it runs or in its cluster's job:
    of ``harness``, the Run's agent, or, in an episode that calibrates ``task``, of the oracle
    that runs the calibration ``case`` in its place and validates once on its final state
    where ``task`` validates."""
    return EpisodeProtocol(
        harness if case is None else OracleHarness(case),
        max_steps=settings.agent.max_steps,
        timeouts=settings.timeouts,
        resume=resume,
        validation_rounds=rounds,
        check_validation=case is not None and task.validates,
        instruction_prefix=settings.agent.instruction_prefix,
        instruction_suffix=settings.agent.instruction_suffix,
        append_run_info=settings.agent.append_run_info,
        skip_verification=settings.verification.skip,
    )


async def _episode(
    task: ManifestTask,
    settings: RunConfig,
    providers: ProviderRegistry,
    services: _Services,
    *,
    harness: Harness,
    authentication: ResolvedAuthentication,
    run_dir: Path,
    episode_id: str,
    inputs: ProvenanceInputs,
    agent_resources: EffectiveAgentResources,
    resume: Resume | None,
    case: str | None,
    reverifies: RetainedEpisode | None,
    phase_callback: Callable[[Phase], None] | None = None,
    continuation: EpisodeContinuation | None = None,
    checkpoints: Checkpoints | None = None,
) -> EpisodeResult | EpisodeContinuation:
    """Run one episode of ``settings``' Run in this process, here or in its cluster's job:
    of ``harness``, the Run's agent, of the oracle of a calibration ``case`` in its place, or,
    in its place, the verification of the solver an earlier episode kept, which it
    ``reverifies``: that episode's seed is its own, and the solver stays as it was kept."""
    protocol = (
        _protocol(harness, settings, task, inputs.validation_rounds, resume, case)
        if reverifies is None
        else reverifies.protocol(task, settings, providers, services.gateway_url)
    )
    return await run_episode(
        task,
        protocol,
        providers,
        run_dir=run_dir,
        gateway_url=services.gateway_url,
        model=settings.agent.model,
        gateway=services.gateway,
        session_registry=services.sessions,
        limits=services.limits,
        seed=settings.seed if reverifies is None else reverifies.lock.seed,
        collect_artifacts=settings.artifacts.collect == "host",
        provenance=inputs,
        proxy_url=services.proxy.url if services.proxy is not None else "",
        agent_resources=agent_resources,
        episode_id=episode_id,
        phase_callback=phase_callback,
        logging_policy=settings.logging,
        verification_config=settings.verification,
        judge_subscription=services.judge_subscriptions.get(task.id),
        sandbox_retention=settings.sandbox_retention if reverifies is None else _REVERIFIED,
        desktop_resolution=settings.desktop_resolution,
        destroy_failed_sandboxes=settings.episode_retries > 0 or reverifies is not None,
        authentication=authentication.mode,
        profile_slot_id=authentication.profile_slot_id,
        continuation=continuation,
        checkpoints=checkpoints,
    )


@dataclass
class EpisodeRunner:
    """How the episodes of a Run run, ``orbit run``'s, ``orbit calibrate``'s or ``orbit
    reverify``'s alike: here, on the Providers the Run selected, or, where it uses a cluster,
    each attempt in jobs of its own there, which run it whole."""

    settings: RunConfig
    providers: ProviderRegistry
    harness: Harness
    """The Run's agent."""
    authentication: ResolvedAuthentication
    services: _Services
    run_dir: Path
    ledger: Ledger
    fleet: FleetClient | None
    on_retry: Callable[[EpisodeResult, int, int], None]
    resume: Resume | None = None
    continue_from: Path | None = None
    """The earlier episode's directory whose kept solver and session ``resume`` continues."""
    message: str | None = None
    restore_native_logs: bool = False
    """Whether ``resume`` gives a new solver the earlier episode's native logs."""

    async def run(
        self,
        task: ManifestTask,
        episode_id: str,
        inputs: ProvenanceInputs,
        agent_resources: EffectiveAgentResources,
        *,
        case: str | None = None,
        reverifies: RetainedEpisode | None = None,
    ) -> EpisodeResult:
        """Run ``task``'s episode ``episode_id``, queued in the ledger, retried as the Run
        allows, and record how it ended there and on the Fleet. In place of the Run's agent,
        an episode that calibrates ``task`` runs the oracle of the calibration ``case``, and
        one that ``reverifies`` an earlier episode verifies the solver it kept."""
        settings, services = self.settings, self.services

        async def execute() -> EpisodeResult:
            if services.dispatcher is not None:
                return await _dispatched(
                    services.dispatcher,
                    self.providers.get(services.dispatcher.config.workload_manager),
                    task,
                    settings,
                    run_dir=self.run_dir,
                    episode_id=episode_id,
                    inputs=inputs,
                    secrets=services.secrets,
                    continue_from=self.continue_from,
                    message=self.message,
                    restore_native_logs=self.restore_native_logs,
                    case=case,
                    reverifies=reverifies.directory if reverifies is not None else None,
                )
            result = await _episode(
                task,
                settings,
                self.providers,
                services,
                harness=self.harness,
                authentication=self.authentication,
                run_dir=self.run_dir,
                episode_id=episode_id,
                inputs=inputs,
                agent_resources=agent_resources,
                resume=self.resume,
                case=case,
                reverifies=reverifies,
                phase_callback=lambda phase: self.ledger.update_phase(episode_id, phase.value),
            )
            assert isinstance(result, EpisodeResult), "no Provider of a local Run hands off"
            return result

        self.ledger.mark_running(episode_id)
        if self.fleet is not None:
            await self.fleet.report_episode(episode_id, task.spec.name, "running")
        result = await run_episode_with_retries(
            execute,
            # A continuation changes the kept solver it adopts, and a shared verifier the
            # source solver it verifies in; another attempt would start from a different
            # state. A snapshot stays as it was.
            retries=(
                0
                if (self.resume is not None and self.resume.attach is not None)
                or (
                    reverifies is not None
                    and task.spec.verify.environment_mode is VerificationMode.SHARED
                )
                else settings.episode_retries
            ),
            on_retry=self.on_retry,
        )
        self.ledger.finish_episode(result.episode_id, result.record)
        if self.fleet is not None:
            await self.fleet.report_episode(
                episode_id, task.spec.name, _fleet_outcome(result.verdict.status)
            )
        return result


async def _dispatched(
    dispatcher: Dispatcher,
    provider: Provider,
    task: ManifestTask,
    settings: RunConfig,
    *,
    run_dir: Path,
    episode_id: str,
    inputs: ProvenanceInputs,
    secrets: str,
    continue_from: Path | None,
    message: str | None,
    restore_native_logs: bool,
    case: str | None,
    reverifies: Path | None,
) -> EpisodeResult:
    """Run one attempt of an episode in its cluster's jobs, and read its result."""
    assert isinstance(provider, ClusterProvider)
    solver, separate = episode_needs(task, settings)
    prepared = [
        image
        for image in (
            task.prepared_image,
            task.prepared_verifier_image,
            task.prepared_validation_image,
        )
        if image is not None
    ]
    size = provider.episode_job(solver, separate, prepared)
    if size is None:
        raise ProviderCapabilityError(
            f"no {provider.name} queue holds an episode of {task.spec.name}"
        )
    run_dir.mkdir(parents=True, exist_ok=True)
    spec = EpisodeJobSpec(
        run_dir=str(run_dir.resolve()),
        episode_id=episode_id,
        task=str(task.folder.root.resolve()),
        task_digest=task.task_digest,
        config=settings.model_dump(mode="json"),
        auth_root=str(auth_root().resolve()),
        provenance={
            "source": inputs.source.model_dump(mode="json"),
            "agent": inputs.agent.model_dump(mode="json"),
            "gateway": inputs.gateway.model_dump(mode="json"),
            "config_hash": inputs.config_hash,
            "timeouts": inputs.timeouts.model_dump(mode="json"),
        },
        prepared={
            role: image.model_dump(mode="json")
            for role, image in (
                ("solver", task.prepared_image),
                ("verifier", task.prepared_verifier_image),
                ("validation", task.prepared_validation_image),
            )
            if image is not None
        },
        validation_rounds=inputs.validation_rounds,
        validations=task.validations,
        case=case,
        reverifies=str(reverifies) if reverifies is not None else None,
        cpus=size.cpus,
        memory_mb=size.memory_mb,
        gpus=size.gpus,
        nodes=size.nodes,
        walltime_minutes=dispatcher.config.walltime_minutes,
        continue_from=str(continue_from.expanduser().resolve()) if continue_from else None,
        message=message,
        restore_native_logs=restore_native_logs,
    )
    if isinstance(provider.config, KubernetesProviderConfig):
        stages = {}
        for name, stage in (
            ("verifying", task.spec.verify),
            ("validating", task.spec.validation_spec),
        ):
            if stage.resources is None or (name == "validating" and not task.validations):
                continue
            resources = stage.resources.as_resources()
            needs = solver.model_copy(
                update={
                    "resources": resources,
                    "verifier": None,
                    "network_mode": stage.network.mode,
                }
            )
            next_job = provider.episode_job(needs, prepared=prepared)
            if next_job is None:
                raise ProviderCapabilityError(
                    f"no Kubernetes queue holds {name} for {task.spec.name}"
                )
            stages[name] = next_job
        await dispatcher.attempt(spec, size, secrets, stages=stages)
    else:
        await dispatcher.attempt(spec, size, secrets)
    return read_episode_result(run_dir / episode_id)


def read_episode_result(episode: Path) -> EpisodeResult:
    """The result an episode's job wrote."""
    record = ResultRecord.model_validate_json((episode / "result.json").read_text())
    lock = (
        RunLock.model_validate_json((episode / "lock.json").read_text())
        if (episode / "lock.json").is_file()
        else None
    )
    return EpisodeResult(
        episode_id=record.episode_id,
        verdict=Verdict(
            status=record.status,
            rewards=record.rewards,
            metrics=record.metrics,
            failure=VerdictFailure(
                error_class=record.failure.error_type,
                message=record.failure.message,
                phase=record.failure.phase,
            )
            if record.failure is not None
            else None,
            verification_skipped=record.verification_skipped,
        ),
        run_dir=episode,
        duration_sec=(record.finished_at - record.started_at).total_seconds(),
        record=record,
        lock=lock,
    )


def _job_authentication(
    settings: RunConfig, observed: AgentProvenance, directory: Path | None
) -> ResolvedAuthentication:
    agent = settings.agent
    if agent.name in {"oracle", "nop"}:
        # A reverification records its source agent, but runs no solver.
        return resolve_authentication(agent)
    # An auto choice is already decided on the dispatcher. Reopen the same profile
    # on the compute Host, with the provenance the dispatcher recorded.
    locked = observed.authentication
    resolved = resolve_authentication(
        agent.model_copy(update={"authentication": locked.effective}), directory=directory
    )
    if resolved.profile_slot_id != locked.profile_slot_id:
        raise ConfigError("the episode's Gateway job cannot use the recorded subscription profile")
    return resolved


async def episode_job(directory: Path) -> int:
    """Run the part of an episode one of its cluster's jobs holds, as the dispatcher asked in
    ``directory``: the whole episode from its start, or from where the previous job's wall
    time stopped it; then say how it ended."""
    started = datetime.now(UTC)
    directory = directory.resolve()
    spec = read_spec(directory)
    env_file = directory / CREDENTIALS
    os.environ["ORBIT_ENV_FILE"] = str(env_file)
    load_env(env_file, override=True)
    provider: ClusterProvider | None = None
    services = _Services()
    try:
        settings = RunConfig.model_validate(spec.config)
        site = settings.sandbox.cluster
        if site is None:
            raise ConfigError("an episode's job runs only on a cluster")
        for seen in (spec.run_dir, spec.task):
            if not Path(seen).is_dir():
                raise ConfigError(
                    f"this node does not see {seen}: the Run's directory and its Tasks "
                    "belong on the cluster's shared file system"
                )
        observed_agent = AgentProvenance.model_validate(spec.provenance["agent"])
        authentication = _job_authentication(settings, observed_agent, Path(spec.auth_root))
        harness = build_harness(settings)
        subscription = await solver_subscription(authentication, settings, harness)
        (task,) = [
            each
            for each in load_tasks(Path(spec.task), force_build=settings.force_build)
            if each.task_digest == spec.task_digest
        ]
        task.validations = spec.validations
        task.provider = task.verifier_provider = site.workload_manager
        images = {
            role: PreparedTaskImage.model_validate(image) for role, image in spec.prepared.items()
        }
        task.prepared_image = images["solver"]
        task.prepared_verifier_image = images.get("verifier")
        task.prepared_validation_image = images.get("validation")
        oracle = settings.agent.name == "oracle"
        resolve_variables([task], settings, oracle=oracle, agent=not oracle)
        # Everything the file holds is in this process now; it lies on a shared file system.
        env_file.unlink(missing_ok=True)
        source = TaskSource.model_validate(spec.provenance["source"])
        # A calibration case's oracle and a reverification are no agent: neither gets an
        # agent's resources.
        agent_resources = (
            EffectiveAgentResources()
            if spec.case is not None or spec.reverifies is not None
            else task_agent_resources(task, settings, source)
        )
        inputs = ProvenanceInputs(
            source=source,
            agent=observed_agent,
            gateway=GatewayProvenance.model_validate(spec.provenance["gateway"]),
            config_hash=spec.provenance["config_hash"],
            timeouts=RunTimeouts.model_validate(spec.provenance["timeouts"]),
            validation_rounds=spec.validation_rounds,
        )
        provider = ClusterProvider(
            site,
            current=current_allocation(
                site,
                cpus=spec.cpus,
                memory_mb=spec.memory_mb,
                gpus=spec.gpus,
                walltime_minutes=spec.walltime_minutes,
                started_at=started,
            ),
        )
        # Sandboxes reach the Gateway through their control channel, which this process
        # opens: nothing outside the node needs to reach it.
        services = await _services(
            settings,
            authentication,
            subscription,
            [task],
            host="127.0.0.1",
            auth_directory=Path(spec.auth_root),
        )
        continuation = (
            EpisodeContinuation.model_validate_json((directory / spec.continuation).read_text())
            if spec.continuation is not None
            else None
        )
        registry = ProviderRegistry(settings, {site.workload_manager: provider})
        resume = (
            build_resume(
                load_continued_episode(
                    Path(spec.continue_from),
                    [task],
                    settings,
                    restore_native_logs=spec.restore_native_logs,
                ),
                task,
                settings,
                harness,
                registry,
                spec.message,
            )
            if spec.continue_from is not None
            else None
        )
        outcome = await _episode(
            task,
            settings,
            registry,
            services,
            harness=harness,
            authentication=authentication,
            run_dir=Path(spec.run_dir),
            episode_id=spec.episode_id,
            inputs=inputs,
            agent_resources=agent_resources,
            resume=resume,
            case=spec.case,
            reverifies=(
                retained_source_episodes(Path(spec.reverifies))[0]
                if spec.reverifies is not None
                else None
            ),
            continuation=continuation,
            checkpoints=Checkpoints(directory) if spec.can_recover(site) else None,
        )
        if isinstance(outcome, EpisodeContinuation):
            # It holds the episode's tokens: for the next job alone.
            write_private(directory / CONTINUATION, outcome.model_dump_json())
        await provider.close()
        finish(directory, "continuation" if isinstance(outcome, EpisodeContinuation) else "result")
        return 0
    except Exception as error:
        logging.getLogger("orbit.execution").exception("the episode's job failed")
        if provider is not None:
            with contextlib.suppress(Exception):
                await provider.close()
        finish(directory, "error", f"{type(error).__name__}: {error}")
        return 1
    finally:
        await services.stop()
        env_file.unlink(missing_ok=True)


async def _egress_proxy(
    tasks: list[ManifestTask], gateway: Gateway | None, host: str | None = None
) -> tuple[EgressProxy | None, SessionRegistry | None]:
    """The egress proxy when a Task's agent or a verifier, of ``tests/`` or of its rounds, has
    a proxied policy, an allowlist or a blocklist, and the sessions only it serves.

    The oracle meets the agent's network, a proxied one included, and a verifier its own, so
    the proxy starts whether or not anything calls a model. With a Gateway it shares the
    Gateway's registry, where each episode opens its egress session; without one, the
    episodes open theirs in a registry of the proxy's own.
    """
    if not any(
        policy.proxied
        for task in tasks
        for policy in (
            task.spec.network,
            task.spec.verify.network,
            task.spec.validation_spec.network,
        )
    ):
        return None, None
    registry = gateway.sessions if gateway is not None else SessionRegistry()
    proxy = EgressProxy(registry, host=host or _gateway_host())
    await proxy.start()
    return proxy, None if gateway is not None else registry


def resolve_variables(
    tasks: list[ManifestTask], settings: RunConfig, *, oracle: bool, agent: bool = False
) -> tuple[tuple[AgentVariableProvenance, ...], tuple[AgentVariableProvenance, ...]] | None:
    """Every Task's variables, and with ``agent`` the Run's ``[agent.env]`` and its MCP
    servers' headers, before any image, Sandbox or model call; see ``secrets``. Return where
    each ``[agent.env]`` value and each header came from, or ``None`` without ``agent``."""
    resolved = resolve_task_variables(
        tasks,
        oracle=oracle,
        protected=host_credentials(_protected(settings)),
        agent=settings.agent.env if agent else None,
        agent_mcp_headers=declared_mcp_headers(settings.agent.mcp_servers) if agent else None,
    )
    return resolved if agent else None


def _fleet_outcome(status: Status) -> str:
    if status is Status.COMPLETED:
        return "completed"
    return "infrastructure" if status is Status.ENV_ERROR else "failed"


def _gateway_host() -> str:
    """Bind where a sandbox can reach us.

    Every sandbox is in a different network namespace from this process, so loopback is
    never an address one of them can dial: a container on an isolated bridge reaches the
    host at its gateway address, a QEMU VM through the runner holding it, and a macOS VM
    at the Mac's address on Tart's NAT network. Binding to all interfaces is what makes the
    deny-all topology usable.

    This used to bind loopback for anything that was not Docker, which was true when the
    VM backend ran qemu on the host with slirp — the guest's own NAT delivered to the
    host's loopback. It stopped being true when the VM moved inside a runner, and nothing
    noticed, because every VM test until now used the oracle and never asked for a model.

    What keeps this safe is not the bind address: a request without a live per-episode
    bearer token is refused, and those tokens die with their episode.
    """
    return "0.0.0.0"
