"""The dispatcher's side of running episodes as batch jobs, against a scheduler stand-in."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import ClassVar
from unittest.mock import AsyncMock

import pytest
from tests.unit.test_subscription_auth import codex_profile, isolated_auth_root

from orbit.core.config import RunConfig, SlurmProviderConfig
from orbit.core.errors import SubscriptionUnavailableError
from orbit.core.result import ResultRecord
from orbit.core.verdict import Status
from orbit.run.harnesses.codex_cli import CodexCliHarness
from orbit.run.provenance import agent_provenance
from orbit.run.providers.cluster import episodes
from orbit.run.subscription import resolve_authentication

pytestmark = pytest.mark.unit


class FakeJob:
    """A job whose run is the ``behaviour`` the test gives it, as soon as it is submitted."""

    made: ClassVar[list[FakeJob]] = []

    def __init__(self, root: Path, behaviour) -> None:
        self.name = f"orbit-{len(FakeJob.made):04d}"
        self.directory = root / self.name
        self.id = str(100 + len(FakeJob.made))
        self.workload_manager = "slurm"
        self.job_label = f"slurm job {self.id}"
        self.behaviour = behaviour
        self.submitted: dict | None = None
        self.stopped = False
        FakeJob.made.append(self)

    def stage(self, spec, *, name="allocation.json") -> None:
        self.directory.mkdir(mode=0o700)

    async def submit(self, **kwargs) -> None:
        self.submitted = kwargs
        self.behaviour(self)

    async def state(self) -> str:
        return ""

    async def ended(self) -> str:
        return "NODE_FAIL"

    async def pending_reason(self) -> str:
        return "Resources"

    async def stop(self, *, cancel: bool = False) -> None:
        self.stopped = True
        self.cancelled = cancel


def _spec(tmp_path: Path, **update) -> episodes.EpisodeJobSpec:
    return episodes.EpisodeJobSpec(
        run_dir=str(tmp_path / "runs" / "r1"),
        episode_id="org.task-0001",
        task=str(tmp_path / "task"),
        task_digest="sha256:" + "0" * 64,
        config=RunConfig().model_dump(mode="json"),
        auth_root=str(tmp_path / ".orbit" / "auth"),
        provenance={},
        prepared={},
        validation_rounds=0,
        validations=0,
        cpus=2,
        memory_mb=4096,
        gpus=0,
        nodes=1,
        walltime_minutes=60,
        **update,
    )


@pytest.fixture
def dispatch(tmp_path, monkeypatch):
    FakeJob.made = []
    behaviours: list = []

    def create_job(config, partition, alternatives):
        return FakeJob(tmp_path / "cache", behaviours.pop(0))

    (tmp_path / "cache").mkdir()
    monkeypatch.setattr(episodes, "create_job", create_job)
    monkeypatch.setattr(episodes, "SETTLE_SEC", 0)
    monkeypatch.setattr(episodes, "POLL_SEC", 0)
    config = SlurmProviderConfig(shared_fs_dir=str(tmp_path / "cache"))
    size = type(
        "Size",
        (),
        {
            "partition": None,
            "alternatives": (),
            "cpus": 3,
            "memory_mb": 6656,
            "gpus": 0,
            "nodes": 1,
            "storage_mb": 20480,
        },
    )
    return episodes.Dispatcher(config, Path("/engine/python3")), size, behaviours


def _finishes(kind: str, result: bool = False):
    def run(job: FakeJob) -> None:
        spec = episodes.read_spec(job.directory)
        handed = job.directory / episodes.CONTINUATION
        job.received = json.loads(handed.read_text()) if spec.continuation else None
        if result:
            episode = Path(spec.run_dir) / spec.episode_id
            episode.mkdir(parents=True, exist_ok=True)
            (episode / "result.json").write_text("{}")
        if kind == "continuation":
            (job.directory / episodes.CONTINUATION).write_text(
                json.dumps({"cut": len(FakeJob.made)})
            )
        episodes.finish(job.directory, kind, "it broke" if kind == "error" else "")

    return run


async def test_an_attempt_is_one_job_that_writes_the_result(tmp_path, dispatch):
    dispatcher, size, behaviours = dispatch
    behaviours.append(_finishes("result", result=True))
    await dispatcher.attempt(_spec(tmp_path), size, "ORBIT_X_API_KEY=k\n")
    (job,) = FakeJob.made
    assert job.submitted["argv"] == [
        "/engine/python3", "-I", "-m", "orbit.run.cli", "episode-job", ".",
    ]  # fmt: skip
    submitted = (job.submitted[name] for name in ("cpus", "memory_mb", "minutes", "storage_mb"))
    assert tuple(submitted) == (3, 6656, 60, 20480)
    credentials = job.directory / episodes.CREDENTIALS
    assert stat.S_IMODE(credentials.stat().st_mode) == 0o600
    # It wrote its outcome and ends by itself: it is waited for, not cancelled.
    assert job.stopped and not job.cancelled


async def test_each_hand_off_continues_in_a_new_job_from_the_last_continuation(tmp_path, dispatch):
    dispatcher, size, behaviours = dispatch
    behaviours += [
        _finishes("continuation"),
        _finishes("continuation"),
        _finishes("result", result=True),
    ]
    earlier = str(tmp_path / "runs" / "r0" / "earlier")
    spec = _spec(
        tmp_path, continue_from=earlier, message="Now add tests.", restore_native_logs=True
    )
    await dispatcher.attempt(spec, size, "")
    first, second, third = FakeJob.made
    assert episodes.read_spec(first.directory).continuation is None
    assert first.received is None
    # Every job goes on continuing the same earlier episode, with the same message, from
    # the same state.
    for job in FakeJob.made:
        read = episodes.read_spec(job.directory)
        assert (read.continue_from, read.message, read.restore_native_logs) == (
            earlier,
            "Now add tests.",
            True,
        )
    for job, cut in ((second, 1), (third, 2)):
        assert episodes.read_spec(job.directory).continuation == episodes.CONTINUATION
        assert job.received == {"cut": cut}
        # It holds the episode's tokens.
        handed = job.directory / episodes.CONTINUATION
        assert stat.S_IMODE(handed.stat().st_mode) == 0o600
    assert all(job.stopped for job in FakeJob.made)


@pytest.mark.parametrize("skip", [False, True])
async def test_a_job_lost_without_its_outcome_fails_the_attempt(tmp_path, dispatch, skip):
    dispatcher, size, behaviours = dispatch
    behaviours.append(lambda job: None)
    config = RunConfig.model_validate({"verification": {"skip": skip}})
    spec = _spec(tmp_path).model_copy(update={"config": config.model_dump(mode="json")})
    await dispatcher.attempt(spec, size, "")
    record = ResultRecord.model_validate_json(
        (Path(spec.run_dir) / spec.episode_id / "result.json").read_text()
    )
    assert record.status is Status.ENV_ERROR
    assert "NODE_FAIL" in record.failure.message
    # A Run that skipped verification says so even of an attempt that left no result.
    assert record.verification_skipped is skip
    assert FakeJob.made[0].cancelled


async def test_a_job_that_fails_says_why_in_the_result(tmp_path, dispatch):
    dispatcher, size, behaviours = dispatch
    behaviours.append(_finishes("error"))
    spec = _spec(tmp_path)
    await dispatcher.attempt(spec, size, "")
    record = ResultRecord.model_validate_json(
        (Path(spec.run_dir) / spec.episode_id / "result.json").read_text()
    )
    assert record.failure.message == "it broke"


def test_episode_jobs_do_not_need_build_credentials(tmp_path):
    env = tmp_path / ".env"
    env.write_text(" ORBIT_HF_TOKEN = from-file\nORBIT_BUILD_SECRETS=hf_token\n")
    names = {"ORBIT_HF_TOKEN": "from-env", "ORBIT_BUILD_SECRETS": "hf_token"}
    assert not episodes.credentials(env, names).strip()
    # An explicit Gateway key remains available to the episode Host.
    text = episodes.credentials(env, names, required=("ORBIT_HF_TOKEN",))
    assert "ORBIT_HF_TOKEN=from-env" in text and "ORBIT_BUILD_SECRETS" not in text


def test_credentials_carry_the_env_file_and_the_overrides_of_this_process(tmp_path):
    env = tmp_path / ".env"
    env.write_text("ORBIT_ANTHROPIC_API_KEY=from-file\nTASK_TOKEN=t\n")
    text = episodes.credentials(env, {"ORBIT_ANTHROPIC_API_KEY": "from-env"})
    from orbit.run.secrets import read_env_file

    (tmp_path / "out.env").write_text(text)
    assert read_env_file(tmp_path / "out.env") == {
        "ORBIT_ANTHROPIC_API_KEY": "from-env",
        "TASK_TOKEN": "t",
    }


@pytest.mark.asyncio
async def test_cluster_gateway_reopens_only_the_dispatched_solver_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from orbit.run import execution
    from orbit.run.solver import solver_subscription

    directory = isolated_auth_root(tmp_path, monkeypatch)
    profile = directory / "codex-cli" / "auth.json"
    codex_profile(profile)
    monkeypatch.delenv("ORBIT_OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(execution, "engine", AsyncMock(return_value=Path("/usr/bin/python3")))
    settings = RunConfig.model_validate(
        {
            "sandbox": {
                "providers": ["slurm"],
                "slurm": {"partitions": [{"name": "cpu", "max_cpus": 4, "max_memory_mb": 8192}]},
            },
            "agent": {"name": "codex-cli", "model": "solver"},
            "gateway": {"provider": "openai", "dialect": "openai-responses"},
        }
    )
    harness = CodexCliHarness()
    auth = resolve_authentication(settings.agent)
    observed = agent_provenance(
        harness,
        "solver",
        settings,
        authentication=auth.provenance(source="run", cli_version=harness.version()),
    )
    services = await execution.start_episode_services(
        settings, auth, await solver_subscription(auth, settings, harness), []
    )
    job_env = tmp_path / "job" / "credentials.env"
    job_env.parent.mkdir()
    job_env.write_text(services.secrets)
    assert "refresh-1" not in services.secrets
    # The job finds the dispatcher's logins where its spec records them, not beside its own
    # credentials file.
    shared = Path(str(execution.auth_root().resolve()))
    monkeypatch.setenv("ORBIT_ENV_FILE", str(job_env))
    assert execution.auth_root() != shared
    reopened = execution._job_authentication(settings, observed, shared)
    credential = await solver_subscription(reopened, settings, harness)
    assert (await credential.headers())["ChatGPT-Account-ID"] == "account-1"
    assert reopened.profile_slot_id == observed.authentication.profile_slot_id

    # A profile appearing in a worker must not upgrade an API-key solver, and a missing
    # dispatched profile cannot downgrade a subscription solver even with a valid API key.
    keyed = observed.model_copy(
        update={
            "authentication": observed.authentication.model_copy(
                update={"effective": "api-key", "profile_slot_id": None}
            )
        }
    )
    assert execution._job_authentication(settings, keyed, shared).mode == "api-key"
    monkeypatch.setenv("ORBIT_OPENAI_API_KEY", "different-account")
    with pytest.raises(SubscriptionUnavailableError):
        execution._job_authentication(settings, observed, tmp_path / "missing")


def test_a_cluster_is_the_runs_only_provider():
    slurm = {"partitions": [{"name": "cpu", "max_cpus": 4, "max_memory_mb": 8192}]}
    RunConfig.model_validate({"sandbox": {"providers": ["slurm"], "slurm": slurm}})
    with pytest.raises(ValueError, match="only Provider"):
        RunConfig.model_validate(
            {"sandbox": {"providers": ["slurm", "docker:runc"], "slurm": slurm}}
        )


async def test_restarting_the_submitter_reconnects_without_a_second_create(tmp_path, monkeypatch):
    from orbit.core.config import KubernetesProviderConfig, KubernetesQueue
    from orbit.run.providers.cluster.kubernetes import KubernetesJob
    from orbit.run.providers.cluster.provider import EpisodeJob

    pool = KubernetesQueue(name="cpu", max_cpus=8, max_memory_mb=32768)
    config = KubernetesProviderConfig(
        namespace="team",
        shared_claim="private",
        shared_fs_dir=str(tmp_path / "cache"),
        partitions=(pool,),
        kind="Pod",
    )
    spec = _spec(tmp_path)
    Path(spec.run_dir).mkdir(parents=True)
    dispatcher = episodes.Dispatcher(config, Path("/engine/python3"))
    size = EpisodeJob(pool, 2, 4096, 0, 1, 0)
    marker = dispatcher.pending(Path(spec.run_dir), spec.episode_id)
    staged = dispatcher._stage(spec, size, "", None, marker)
    (staged.directory / "submitting").write_text("1")
    seen = []

    async def finish(job, queue_timeout):
        assert job.directory == staged.directory
        seen.append(job.id)
        return episodes.Outcome(kind="result")

    async def stop(job, *, cancel):
        assert not cancel and not marker.exists()
        seen.append(job.id)

    monkeypatch.setattr(dispatcher, "_outcome", finish)
    monkeypatch.setattr(KubernetesJob, "stop", stop)
    await dispatcher.attempt(spec, size, "")
    assert seen == [staged.name, staged.name]


def test_episode_job_receives_only_the_selected_search_key(tmp_path):
    from orbit.run.execution import _protected

    env = tmp_path / ".env"
    env.write_text("ORBIT_SERPER_API_KEY=serper\nORBIT_TAVILY_API_KEY=tavily\n")
    names = {"ORBIT_SERPER_API_KEY": "unused"}
    assert not episodes.credentials(env, names, required=_protected(RunConfig()))
    settings = RunConfig.model_validate(
        {"agent": {"mcp_servers": [{"builtin": "web-search", "provider": "tavily"}]}}
    )
    assert (
        episodes.credentials(env, names, required=_protected(settings))
        == "ORBIT_TAVILY_API_KEY=tavily\n"
    )
