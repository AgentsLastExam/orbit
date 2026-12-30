"""A Run that skips verification: the agent works, its evidence and solver are kept as the Run
asks, and nothing scores it."""

from __future__ import annotations

from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from tests.support import (
    ROUNDS_WORK,
    RoundsProvider,
    TurnsHarness,
    Verifiers,
    provider_registry,
    rounds_task,
)
from tests.unit.test_exporters import fixture
from tests.unit.test_judge_preflight import LLM
from tests.unit.test_runtime_contracts import DIGEST, make_lock
from typer.testing import CliRunner

from orbit.core.config import RunConfig, SandboxRetentionConfig
from orbit.core.errors import ConfigError, PhaseTimeoutError
from orbit.core.result import ResultRecord
from orbit.core.sandbox import PreparedTaskImage, ResolvedImage, SandboxRole
from orbit.core.verdict import Status, Verdict
from orbit.run.cli.tasks import _report
from orbit.run.episode import EpisodeResult, _Artifacts, check_retention, run_episode
from orbit.run.execution import _services, read_episode_result
from orbit.run.exporters import prime_verifiers_record, scalar_reward
from orbit.run.gateway.server import Gateway
from orbit.run.ledger import Ledger
from orbit.run.protocol.episode_protocol import (
    EpisodeProtocol,
    ReverificationProtocol,
    SolverSnapshot,
    validation_rounds,
)
from orbit.run.provenance import ProvenanceInputs
from orbit.run.retained import retained_source_episodes
from orbit.run.scaffold import scaffold_task
from orbit.run.tasksets.manifest import ManifestTask

pytestmark = pytest.mark.unit

IMAGE = PreparedTaskImage(
    kind="container",
    source="external-ref",
    input_identity=DIGEST,
    runtime_ref="image@" + DIGEST,
    prepared_identity=DIGEST,
    resolved_reference="image@" + DIGEST,
)
SKIPPED = RunConfig.model_validate({"verification": {"skip": True, "llm": LLM}})


def _task(tmp_path: Path, mode: str = "shared") -> ManifestTask:
    """A Task whose agent would receive two validation rounds and whose verifier runs in
    ``mode``."""
    task = rounds_task(tmp_path, rounds=2, mode=mode)
    task.prepared_image = IMAGE
    return task


async def _skipping(
    tmp_path: Path,
    provider: RoundsProvider,
    task: ManifestTask,
    harness: TurnsHarness,
    *,
    episode: dict[str, Any] | None = None,
    **kept: str,
) -> Any:
    lock = make_lock()
    rounds = validation_rounds(task, harness, None, skip_verification=True)
    return await run_episode(
        task,
        EpisodeProtocol(harness, validation_rounds=rounds, skip_verification=True),
        provider_registry(provider),
        run_dir=tmp_path / "runs",
        sandbox_retention=SandboxRetentionConfig(**kept),  # type: ignore[arg-type]
        **(episode or {}),
        provenance=ProvenanceInputs(
            source=lock.task.source,
            agent=lock.agent,
            gateway=lock.gateway,
            config_hash=lock.config_hash,
            framework=lock.framework,
            validation_rounds=rounds,
        ),
    )


# --- the episode ---


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["shared", "separate", "snapshot"])
async def test_the_agent_works_and_no_verifier_runs_or_scores_it(
    tmp_path: Path, verifiers: Verifiers, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    collected: list[object] = []

    async def collect(self: _Artifacts, sandbox: object, path: str, *_: Any, **__: Any) -> None:
        collected.append(path)

    # A separate verifier would have the agent's artifacts copied for it.
    monkeypatch.setattr(_Artifacts, "collect", collect)
    provider, harness = RoundsProvider(), TurnsHarness()
    result = await _skipping(tmp_path, provider, _task(tmp_path, mode), harness)

    assert result.verdict.status is Status.COMPLETED, result.verdict.failure
    assert result.verdict.rewards is None and result.verdict.verification_skipped
    record = result.record
    assert record.rewards is None and record.verification_skipped
    # One turn, no validation round, and no verifier Sandbox, stage or score.
    assert len(harness.prompts) == 1
    # Nor do its terms tell the agent that its work is submitted or scored.
    assert "submit" not in harness.prompts[0] and "scored" not in harness.prompts[0]
    assert record.validation_rounds == ()
    assert verifiers.runs == []
    (solver,) = provider.requests
    assert solver.role is not SandboxRole.VERIFIER and solver.planned_saves == 0
    assert not any(path.startswith("/opt/orbit/tests") for path in provider.sandboxes[0].files)
    assert not (result.run_dir / "verification.json").exists()
    assert collected == []
    # What the agent did is recorded as in any episode.
    assert (result.run_dir / "trajectory.jsonl").is_file()
    assert record.continuation is not None
    # The RunLock says so, and no report accepts it.
    lock = result.lock
    assert lock is not None and lock.verification.skipped and lock.validation_rounds == 0
    assert "the Run skipped verification, so nothing scored the episode" in (
        lock.missing_for_report()
    )
    assert all(sandbox.destroyed for sandbox in provider.sandboxes)


@pytest.mark.asyncio
async def test_a_stopped_agent_keeps_its_status_without_a_score(
    tmp_path: Path, verifiers: Verifiers
) -> None:
    provider = RoundsProvider()
    harness = TurnsHarness(stops={1: PhaseTimeoutError("agent", 600)})
    result = await _skipping(tmp_path, provider, _task(tmp_path), harness)

    assert result.verdict.status is Status.TIMEOUT
    assert result.record.rewards is None and result.record.verification_skipped
    assert verifiers.runs == []
    # What it left is captured all the same.
    assert (result.run_dir / "trajectory.jsonl").is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("retention", "outcome"), [("keep", "retained"), ("snapshot", "snapshotted")]
)
async def test_the_solver_is_kept_as_retention_asks_whatever_the_verification_mode(
    tmp_path: Path, verifiers: Verifiers, retention: str, outcome: str
) -> None:
    """Snapshot verification saves the solver for its verifier, so it refuses to keep it
    running; a Run that skips verification saves nothing, and keeps it."""
    task = _task(tmp_path, "snapshot")
    with pytest.raises(ConfigError, match="cannot be 'keep'"):
        check_retention(task.spec, SandboxRetentionConfig(solver="keep"))
    provider = RoundsProvider()
    result = await _skipping(tmp_path, provider, task, TurnsHarness(), solver=retention)

    assert result.verdict.status is Status.COMPLETED, result.verdict.failure
    (kept,) = result.record.sandboxes
    assert (kept.roles, kept.outcome) == (("solver",), outcome)
    assert len(provider.snapshots) == (retention == "snapshot")
    # Listed with the kept solvers a later Run continues or reverifies, as its verification
    # allows.
    assert [source.directory.name for source in retained_source_episodes(tmp_path / "runs")] == [
        result.episode_id
    ]


@pytest.mark.asyncio
async def test_reverification_scores_a_solver_whose_run_skipped_verification(
    tmp_path: Path, verifiers: Verifiers
) -> None:
    provider, task = RoundsProvider(), _task(tmp_path, "snapshot")
    skipped = await _skipping(tmp_path, provider, task, TurnsHarness(), solver="snapshot")
    (handle,) = provider.snapshots
    assert provider.snapshots[handle][ROUNDS_WORK] == b"line\n"
    lock = make_lock()
    assert lock.resources is not None
    task.prepared_verifier_image = IMAGE
    source = SolverSnapshot(
        handle=handle,
        episode_id=skipped.episode_id,
        resolved_image=ResolvedImage(
            kind="container",
            prepared_identity=DIGEST,
            observed_identity=DIGEST,
            observed_ref="snapshot",
        ),
        allocation=lock.resources.effective,
    )

    result = await run_episode(
        task,
        ReverificationProtocol(source, skipped.run_dir, None),
        provider_registry(provider),
        run_dir=tmp_path / "reverified",
        sandbox_retention=SandboxRetentionConfig(solver="keep", verifier="destroy"),
    )

    assert result.verdict.status is Status.COMPLETED, result.verdict.failure
    assert result.record.rewards == {"reward": 0.333}
    assert not result.record.verification_skipped
    assert verifiers.runs == [("/opt/orbit/tests", provider.sandboxes[-1].sandbox_id)]


@pytest.mark.asyncio
async def test_no_judge_is_checked_or_given_a_session(
    tmp_path: Path, verifiers: Verifiers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A verifier that calls a Judge never runs, so the Run needs none configured and the
    episode opens no Judge session."""
    task_cli = import_module("orbit.run.cli.tasks")
    episode_module = import_module("orbit.run.episode")
    root = scaffold_task(tmp_path / "judged")
    (root / "tests" / "judged.py").write_text('from orbit_verify import judge\njudge("llm", "q")\n')
    prepared = AsyncMock(side_effect=ConfigError("images are prepared next"))
    monkeypatch.setattr(task_cli, "_prepare_images", prepared)
    skipping = RunConfig.model_validate({"verification": {"skip": True}})
    assert await task_cli._run_one(str(root), skipping, tmp_path / "runs") == (
        task_cli.EXIT_BAD_REFERENCE
    )
    prepared.assert_awaited_once()

    opened: list[object] = []
    monkeypatch.setattr(episode_module, "open_judge_sessions", lambda *args, **_: opened.append(1))
    judges = {"gateway": Gateway(host="127.0.0.1"), "verification_config": SKIPPED.verification}
    result = await _skipping(
        tmp_path, RoundsProvider(), _task(tmp_path), TurnsHarness(), episode=judges
    )
    assert result.verdict.status is Status.COMPLETED, result.verdict.failure
    assert opened == []
    # Nor does a Run of no agent start a Gateway for its Judges.
    nop = SKIPPED.model_copy(update={"agent": SKIPPED.agent.model_copy(update={"name": "nop"})})
    services = await _services(nop, None, None, [])
    assert services.gateway is None


@pytest.mark.asyncio
async def test_calibration_refuses_to_skip_verification(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    task_cli = import_module("orbit.run.cli.tasks")
    root = scaffold_task(tmp_path / "task")
    code = await task_cli._calibrate(str(root), SKIPPED, tmp_path / "runs")
    assert code == task_cli.EXIT_BAD_REFERENCE
    assert "calibration verifies every case" in capsys.readouterr().err
    assert not (tmp_path / "runs").exists()


def test_a_shared_solver_keeps_no_time_back_for_a_verifier_that_will_not_run(
    tmp_path: Path,
) -> None:
    """On a Provider that holds a Sandbox until a deadline, a shared solver's run stops short
    of it by what ``tests/`` would take there; a Run that skips verification runs on."""
    ctx: Any = SimpleNamespace(spec=_task(tmp_path).spec)
    sandbox: Any = SimpleNamespace()
    harness = TurnsHarness()
    verified = EpisodeProtocol(harness)._kept_for_verification(ctx, sandbox)
    skipped = EpisodeProtocol(harness, skip_verification=True)._kept_for_verification(ctx, sandbox)
    assert (verified, skipped) == (ctx.spec.timeouts.verify, 0.0)


# --- configuration ---


def test_skipping_verification_skips_the_tasks_and_the_runs_validation_rounds(
    tmp_path: Path,
) -> None:
    task, harness = _task(tmp_path), TurnsHarness()
    assert validation_rounds(task, harness, None) == 2
    assert validation_rounds(task, harness, None, skip_verification=True) == 0
    assert validation_rounds(task, harness, 5, skip_verification=True) == 0


def test_the_run_option_skips_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    cli = import_module("orbit.run.cli.main")
    given: list[RunConfig] = []

    async def run_one(reference: str, settings: RunConfig, *args: object) -> int:
        given.append(settings)
        return 0

    monkeypatch.setattr(cli, "_run_one", run_one)
    for options in ([], ["--skip-verification"]):
        ran = CliRunner().invoke(cli.app, ["run", "task", *options])
        assert ran.exit_code == 0, ran.output
    verified, skipped = given
    assert (verified.verification.skip, skipped.verification.skip) == (False, True)
    # An episode completed without verification is not reused by a Run that verifies.
    assert verified.reuse_hash != skipped.reuse_hash


# --- what reads the result ---


def _result(**fields: Any) -> ResultRecord:
    moment = datetime(2026, 12, 1, tzinfo=UTC)
    return ResultRecord(episode_id="e", started_at=moment, finished_at=moment, **fields)


def test_only_a_skipped_verification_leaves_a_completed_result_without_rewards() -> None:
    assert _result(status=Status.COMPLETED, verification_skipped=True).rewards is None
    with pytest.raises(ValidationError, match="rewards unless its Run skipped verification"):
        _result(status=Status.COMPLETED)
    with pytest.raises(ValidationError, match="skipped verification has no rewards"):
        _result(status=Status.COMPLETED, rewards={"reward": 0.0}, verification_skipped=True)
    assert Verdict.unverified().verification_skipped
    with pytest.raises(ValidationError, match="skipped verification has no rewards"):
        Verdict(status=Status.COMPLETED, rewards={"reward": 1.0}, verification_skipped=True)
    stopped = Verdict.failed(
        Status.TIMEOUT, PhaseTimeoutError("agent", 1), verification_skipped=True
    )
    assert stopped.rewards is None and stopped.verification_skipped


def test_an_export_gives_a_skipped_episode_no_score_not_zero() -> None:
    def aggregate(rewards: dict[str, float]) -> float:
        return rewards["reward"]

    failure = {"error_type": "PhaseTimeoutError", "message": "agent"}
    for fields in (
        {"status": Status.COMPLETED},
        {"status": Status.TIMEOUT, "failure": failure},
    ):
        with pytest.raises(ValueError, match="its Run skipped verification"):
            scalar_reward(_result(verification_skipped=True, **fields), aggregate)
    # Without the skip, a stopped agent's missing reward is its zero.
    assert scalar_reward(_result(status=Status.TIMEOUT, failure=failure), aggregate) == 0.0


def test_a_training_export_marks_its_empty_rewards_as_unverified() -> None:
    trajectory, scored = fixture()
    assert "verification_skipped" not in prime_verifiers_record(trajectory, scored)["info"]["orbit"]
    skipped = scored.model_copy(update={"rewards": None, "verification_skipped": True})
    record = prime_verifiers_record(trajectory, skipped)
    assert record["rewards"] == {} and record["info"]["orbit"]["verification_skipped"] is True


def test_the_ledger_resumes_past_an_unverified_episode_and_the_console_says_why(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record = _result(status=Status.COMPLETED, verification_skipped=True)
    episode = tmp_path / "e"
    episode.mkdir()
    (episode / "result.json").write_text(record.model_dump_json())
    result = read_episode_result(episode)
    assert result.verdict == Verdict.unverified()

    ledger = Ledger(tmp_path)
    ledger.open_run("run", "sha256:" + "0" * 64)
    ledger.start_episode(episode_id="e", run_id="run", identity="i", spec=_task(tmp_path).spec)
    ledger.finish_episode("e", record)
    (row,) = ledger.episodes("run")
    assert row.succeeded and row.rewards is None
    assert ledger.completed_identities() == {"i"}
    ledger.close()

    _report(EpisodeResult("e", result.verdict, episode, 1.0, record))
    assert "no rewards: the Run skipped verification" in capsys.readouterr().out
