"""Calibration: how a Task declares its cases, what each expects, and how a run checks them."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import closing
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import jsonschema
import pytest
from pydantic import ValidationError
from test_runtime_contracts import make_lock
from tests.support import edit_task_config, oracle_config
from typer.testing import CliRunner

from orbit.core.config import RunConfig
from orbit.core.errors import TaskDefinitionError
from orbit.core.harness import EffectiveAgentResources, HarnessSession
from orbit.core.result import FailureInfo, ResultRecord
from orbit.core.sandbox import ExecResult, PreparedTaskImage
from orbit.core.taskspec import CalibrationCase, ImageKind, OperatingSystem, TaskConfig
from orbit.core.verdict import Status, Verdict
from orbit.run.assets import asset_roots
from orbit.run.cli.main import app
from orbit.run.episode import EpisodeResult
from orbit.run.gateway.session import GatewaySession
from orbit.run.harnesses.builtin import OracleHarness
from orbit.run.lint import lint_repository
from orbit.run.providers import ProviderRegistry
from orbit.run.providers.cluster.job import CurrentAllocation
from orbit.run.recording import atomic_write_json
from orbit.run.scaffold import scaffold_task
from orbit.run.tasksets.manifest import load_tasks
from orbit_verify import read_result

pytestmark = pytest.mark.unit

DIGEST = "sha256:" + "a" * 64
SCHEMA = json.loads(
    (
        Path(__file__).resolve().parents[1] / "fixtures/calibration-observation-v1.schema.json"
    ).read_text()
)


@pytest.fixture(autouse=True)
def host_checks(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """These tests fake selection and preparation, so the leaves' checks on the Host go too,
    and are only counted."""
    checks = AsyncMock()
    monkeypatch.setattr(ProviderRegistry, "preflight", checks)
    return checks


def _case(**expect: object) -> CalibrationCase:
    return CalibrationCase.model_validate({"name": "case", "expect": expect})


def _config(*entries: dict[str, Any]) -> TaskConfig:
    return TaskConfig.model_validate(
        {"schema_version": "0.2", "task": {"name": "a/b"}, "calibration": list(entries)}
    )


@pytest.mark.parametrize(
    ("expected", "value", "admitted"),
    [
        (1, 1.0, True),
        (1, 0.99, False),
        ([0.4, 0.6], 0.4, True),
        ([0.4, 0.6], 0.6, True),
        ([0.4, 0.6], 0.61, False),
        ([0.4, 0.6], 0.39, False),
    ],
)
def test_an_exact_value_must_match_and_an_interval_is_closed(
    expected: object, value: float, admitted: bool
) -> None:
    assert _case(reward=expected).admits("reward", value) is admitted


@pytest.mark.parametrize(
    "expect",
    [
        {"reward": 0.57},
        {"reward": [0, 1]},
        {"reward": [0.401, 0.41]},
        {"reward": 0, "tflops": [600, 680.5]},
        {"reward": 1, "count": 3},
    ],
)
def test_a_case_accepts_what_a_stored_reward_and_a_result_can_meet(
    expect: dict[str, object],
) -> None:
    _case(**expect)


@pytest.mark.parametrize(
    ("expect", "problem"),
    [
        ({}, "must include reward"),
        ({"tflops": 600}, "must include reward"),
        ({"reward": True}, "expected a number"),
        ({"reward": "1"}, "expected a number"),
        ({"reward": 0, "tflops": [1, False]}, "expected a number"),
        ({"reward": 0, "tflops": float("inf")}, "finite"),
        ({"reward": 0, "": 1}, "at least 1 character"),
        ({"reward": [0.6, 0.4]}, "needs lo <= hi"),
        ({"reward": [0.4]}, r"written \[lo, hi\]"),
        ({"reward": [0.1, 0.2, 0.3]}, r"written \[lo, hi\]"),
        ({"reward": -0.1}, "from 0 through 1"),
        ({"reward": 1.5}, "from 0 through 1"),
        ({"reward": [0.5, 1.2]}, "from 0 through 1"),
        ({"reward": 0.125}, "at most two decimals"),
        ({"reward": [0.401, 0.409]}, "holds no two-decimal value"),
        ({"reward": {"value": 1}}, "reward is the stored reward"),
        ({"reward": 0, "gap": {"reward": "high"}}, r"expect\.gap\.reward\n.*expected a number"),
        ({"reward": 0, "gap": {"steps": [3]}}, r"expect\.gap\.steps\n.*written \[lo, hi\]"),
        ({"reward": 0, "gap": {}}, r"expect\.gap\n.*an empty table checks no number"),
        ({"reward": 0, "gap": {"steps": {}}}, r"expect\.gap\.steps\n.*an empty table"),
        ({"reward": 0, "gap.reward": 1}, "'gap.reward' holds a '.', which would make its path"),
        ({"reward": 0, "gap": {"a.b": 1}}, r"expect\.gap\n.*'a\.b' holds a '\.'"),
        ({"reward": 0, "gap": {"": 1}}, "at least 1 character"),
    ],
)
def test_a_case_refuses_what_no_stored_reward_or_number_could_meet(
    expect: dict[str, object], problem: str
) -> None:
    with pytest.raises(ValidationError, match=problem):
        _config({"name": "x", "expect": expect})


def test_a_table_expects_numbers_of_the_object_of_its_name_at_any_depth() -> None:
    case = _case(reward=1, gap={"reward": 0.8612, "steps": {"count": [3, 5]}}, ms=4.5)
    assert case.expectations() == {
        "reward": 1.0,
        "gap.reward": 0.8612,
        "gap.steps.count": (3.0, 5.0),
        "ms": 4.5,
    }
    assert case.admits("gap.steps.count", 4) and case.admits("gap.reward", 0.8612)
    assert not case.admits("gap.reward", 0.86)
    # Only the top-level reward is the stored reward: a nested one is an ordinary number.
    assert _case(reward=0, gap={"reward": 12.345}).admits("gap.reward", 12.345)


def _calibration_toml(task: Path, expect: str) -> CalibrationCase:
    """The case ``solution`` of ``task`` once its ``task.toml`` ends with ``expect``."""
    path = task / "task.toml"
    path.write_text(f'{path.read_text()}\n[[calibration]]\nname = "solution"\n{expect}\n')
    return load_tasks(task)[0].spec.calibration[0]


def test_dotted_keys_and_tables_write_the_same_expectation(tmp_path: Path) -> None:
    forms = [
        "expect = { reward = 0.95, gap_closing.reward = [0.84, 0.88] }",
        "expect = { reward = 0.95, gap_closing = { reward = [0.84, 0.88] } }",
        "[calibration.expect]\nreward = 0.95\ngap_closing.reward = [0.84, 0.88]",
    ]
    cases = [
        _calibration_toml(scaffold_task(tmp_path / str(index)), form)
        for index, form in enumerate(forms)
    ]
    assert cases[0].expect == {"reward": 0.95, "gap_closing": {"reward": (0.84, 0.88)}}
    assert all(case == cases[0] for case in cases)
    assert cases[0].expectations() == {"reward": 0.95, "gap_closing.reward": (0.84, 0.88)}
    # A quoted key holding a '.' could be one name or a path; a load error names the path.
    task = scaffold_task(tmp_path / "quoted")
    with pytest.raises(TaskDefinitionError, match=r"calibration\.0\.expect: the name 'gap\.r"):
        _calibration_toml(task, 'expect = { reward = 1, "gap.reward" = 0.5 }')
    task = scaffold_task(tmp_path / "text")
    with pytest.raises(TaskDefinitionError, match=r"calibration\.0\.expect\.gap\.reward: expected"):
        _calibration_toml(task, 'expect = { reward = 1, gap.reward = "high" }')


@pytest.mark.parametrize(
    ("entry", "problem"),
    [
        ({"name": "Upper", "expect": {"reward": 0}}, "pattern"),
        ({"name": "x", "expect": {"reward": 0}, "agent": "oracle"}, "Extra inputs"),
    ],
)
def test_a_case_is_a_slug_and_an_expectation(entry: dict[str, Any], problem: str) -> None:
    with pytest.raises(ValidationError, match=problem):
        _config(entry)


def test_solution_comes_first_and_an_entry_only_overrides_its_default() -> None:
    assert [(case.name, case.expect) for case in _config().calibration_cases] == [
        ("solution", {"reward": 1.0}),
    ]
    config = _config(
        {"name": "hardcoded-output", "expect": {"reward": 0}},
        {"name": "solution", "expect": {"reward": [0.0, 0.05], "tflops": [600, 680]}},
        {"name": "missing-summary", "expect": {"reward": [0.4, 0.6]}},
    )
    assert [(case.name, case.expect) for case in config.calibration_cases] == [
        ("solution", {"reward": (0.0, 0.05), "tflops": (600.0, 680.0)}),
        ("hardcoded-output", {"reward": 0.0}),
        ("missing-summary", {"reward": (0.4, 0.6)}),
    ]
    with pytest.raises(ValidationError, match="names must be unique"):
        _config({"name": "x", "expect": {"reward": 0}}, {"name": "x", "expect": {"reward": 1}})


def _with_case(task: Path, name: str, entry: str = "solve.sh") -> None:
    directory = task / "calibration" / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / entry).write_text("#!/usr/bin/env bash\n")


def _declare(task: Path, *names: str) -> None:
    edit_task_config(
        task, {"calibration": [{"name": name, "expect": {"reward": 0.5}} for name in names]}
    )


def test_declared_cases_follow_the_solution_which_needs_no_entry(tmp_path: Path) -> None:
    task = scaffold_task(tmp_path / "demo")
    edit_task_config(
        task,
        {
            "calibration": [
                {"name": "partial", "expect": {"reward": 0.5}},
                {"name": "nop", "expect": {"reward": 0}},
            ]
        },
    )
    _with_case(task, "partial")
    # No name is reserved: a case that leaves the start state is an ordinary one.
    _with_case(task, "nop")
    loaded = load_tasks(task)[0]
    assert [(case.name, case.expect) for case in loaded.spec.calibration] == [
        ("solution", {"reward": 1.0}),
        ("partial", {"reward": 0.5}),
        ("nop", {"reward": 0.0}),
    ]
    assert loaded.folder.case_dir("partial") == task / "calibration/partial"
    assert loaded.folder.case_dir("solution") == task / "solution"
    assert lint_repository(task) == []


@pytest.mark.parametrize(
    ("arrange", "problem"),
    [
        (
            lambda task: _declare(task, "partial"),
            r"missing required Task file\(s\): calibration/partial/solve\.sh",
        ),
        (
            lambda task: _with_case(task, "stray"),
            r"calibration/stray/ needs a \[\[calibration\]\] entry",
        ),
        (
            lambda task: _with_case(task, "nop"),
            r"calibration/nop/ needs a \[\[calibration\]\] entry",
        ),
        (
            lambda task: shutil.rmtree(task / "solution"),
            r"missing required Task file\(s\): solution/solve\.sh",
        ),
    ],
    ids=(
        "declared-without-directory",
        "directory-without-entry",
        "no-reserved-name",
        "no-reference-solution",
    ),
)
def test_a_case_and_its_directory_come_together(
    tmp_path: Path, arrange: Callable[[Path], None], problem: str
) -> None:
    task = scaffold_task(tmp_path / "demo")
    arrange(task)
    with pytest.raises(TaskDefinitionError, match=problem):
        load_tasks(task)
    assert any(re.search(problem, str(finding)) for finding in lint_repository(task))


def test_the_reference_solution_is_where_harbor_keeps_it(tmp_path: Path) -> None:
    task = scaffold_task(tmp_path / "demo")
    (task / "calibration").mkdir()
    (task / "solution").rename(task / "calibration/solution")
    problem = (
        "calibration/solution/ is not a calibration case; the reference solution lives in solution/"
    )
    with pytest.raises(TaskDefinitionError, match=problem):
        load_tasks(task)
    findings = {finding.path: finding.message for finding in lint_repository(task)}
    assert findings[task / "calibration/solution"].startswith(
        "the reference solution lives in solution/"
    )
    assert any(message == "no solution/solve.sh" for message in findings.values())


def _file_in_calibration(task: Path) -> None:
    (task / "calibration/README.md").write_text("Why each case scores as it does.\n")


def _linked_case(task: Path) -> None:
    _declare(task, "partial")
    (task / "calibration/partial").symlink_to(task / "solution", target_is_directory=True)


def _linked_file(task: Path) -> None:
    (task / "calibration/notes.md").symlink_to(task / "instruction.md")


def _calibration_link(task: Path) -> None:
    # Within the Task, since a link out of it fails the Task as it loads.
    elsewhere = task / "tests/cases"
    (task / "calibration").rename(elsewhere)
    (task / "calibration").symlink_to(elsewhere, target_is_directory=True)


@pytest.mark.parametrize(
    ("arrange", "path"),
    [
        (_file_in_calibration, "calibration/README.md"),
        (_linked_case, "calibration/partial"),
        (_linked_file, "calibration/notes.md"),
        (_calibration_link, "calibration"),
    ],
    ids=("file", "linked-case", "linked-file", "calibration-link"),
)
def test_calibration_holds_only_case_directories(
    tmp_path: Path, arrange: Callable[[Path], None], path: str
) -> None:
    task = scaffold_task(tmp_path / "demo")
    (task / "calibration").mkdir()
    arrange(task)
    load_tasks(task)
    (finding,) = lint_repository(task)
    assert finding.path == task / path


def test_a_windows_case_runs_solve_ps1(tmp_path: Path) -> None:
    task = scaffold_task(tmp_path / "demo")
    (task / "environment/Dockerfile").unlink()
    (task / "solution/solve.sh").rename(task / "solution/solve.ps1")
    (task / "tests/test.sh").rename(task / "tests/test.ps1")
    edit_task_config(task, {"environment": {"os": "windows", "image": "/srv/windows.qcow2"}})
    _declare(task, "partial")
    _with_case(task, "partial")
    with pytest.raises(TaskDefinitionError, match=r"calibration/partial/solve\.ps1"):
        load_tasks(task)
    _with_case(task, "partial", "solve.ps1")
    assert [case.name for case in load_tasks(task)[0].spec.calibration][-1] == "partial"


def test_each_case_keeps_assets_in_its_directory(tmp_path: Path) -> None:
    task = scaffold_task(tmp_path / "demo")
    _declare(task, "partial")
    _with_case(task, "partial")
    before = load_tasks(task)[0]
    assert {"calibration/partial/assets", "solution/assets"} <= set(asset_roots(task))
    asset = task / "calibration/partial/assets/reference.bin"
    asset.parent.mkdir()
    asset.write_bytes(b"large")
    assert load_tasks(task)[0].task_digest == before.task_digest
    (task / "calibration/partial/solve.sh").write_text("#!/usr/bin/env bash\ntrue\n")
    assert load_tasks(task)[0].task_digest != before.task_digest


class _ExecSandbox:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    async def exec(self, argv: list[str], **kwargs: Any) -> ExecResult:
        self.calls.append((argv, kwargs))
        return ExecResult(exit_code=0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operating_system", "home", "stage", "entry"),
    [
        (OperatingSystem.LINUX, "/home/user", "/home/user/.orbit-solution", "solve.sh"),
        (
            OperatingSystem.WINDOWS,
            "C:\\Users\\user",
            "C:\\Users\\user\\.orbit-solution",
            "solve.ps1",
        ),
    ],
)
async def test_the_oracle_runs_its_solution_in_its_stage_directory(
    operating_system: OperatingSystem, home: str, stage: str, entry: str
) -> None:
    sandbox = _ExecSandbox()
    session = HarnessSession(
        episode_id="e", gateway_url="", token="t", model="", os=operating_system, home=home
    )
    await OracleHarness("partial").launch("", sandbox, session, timeout_sec=5)  # type: ignore[arg-type]
    ((argv, kwargs),) = sandbox.calls
    assert argv[-1].endswith(entry) and argv[-1].startswith(stage)
    assert kwargs["cwd"] == stage
    assert kwargs["env"] == {"ORBIT_HOME": home, "ORBIT_STAGE_DIR": stage}


#: What a case's episode ends with: the result its verifier wrote, or how it failed.
Outcome = Mapping[str, object] | Status


async def _calibrate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    entries: list[dict[str, Any]],
    outcomes: Mapping[str, Outcome],
    *,
    retries: int = 0,
    concurrency: int = 1,
    durations: Mapping[str, float] | None = None,
    names: tuple[str, ...] = ("demo",),
) -> tuple[int, list[dict[str, Any]], list[str], list[str], int]:
    """Calibrate a collection of scaffolded Tasks, one for each of ``names``, each declaring
    ``entries``, with faked episodes.

    Each case's episode lasts as ``durations`` says, by default no time, and ends as
    ``outcomes`` says, by default with full marks; a verifier's result is stored rounded, as
    the engine stores it. Returns the exit code, the Tasks' calibration records, the console
    lines, the cases each episode ran in the order they started, and the most episodes that
    ran at once.
    """
    task_cli = import_module("orbit.run.cli.tasks")
    for name in names:
        task = scaffold_task(tmp_path / "tasks" / name)
        if entries:
            edit_task_config(task, {"calibration": entries})
        for entry in entries:
            if entry["name"] != "solution":
                _with_case(task, entry["name"])
    ran: list[str] = []
    running = peak = 0
    lock = make_lock()

    async def prepare(tasks, _providers, _continued=None):  # type: ignore[no-untyped-def]
        for item in tasks:
            item.prepared_image = PreparedTaskImage(
                kind=ImageKind.CONTAINER,
                source="solver-local",
                input_identity=DIGEST,
                image_source_identity=DIGEST,
                runtime_ref="orbit-task:fixture",
                prepared_identity=DIGEST,
            )
        return ()

    async def execute(_task, protocol, _providers, **kwargs):  # type: ignore[no-untyped-def]
        nonlocal running, peak
        harness = protocol.harness
        assert isinstance(harness, OracleHarness) and protocol.agent_enabled
        case = harness.case
        ran.append(case)
        running += 1
        peak = max(peak, running)
        try:
            await asyncio.sleep((durations or {}).get(case, 0))
        finally:
            running -= 1
        episode_id = kwargs["episode_id"]
        directory = kwargs["run_dir"] / episode_id
        directory.mkdir(parents=True, exist_ok=True)
        now = datetime.now(UTC)
        outcome = outcomes.get(case, {"reward": 1.0})
        if isinstance(outcome, Status):
            failure = FailureInfo(error_type="ProviderStartError", message="no sandbox")
            record = ResultRecord(
                episode_id=episode_id,
                status=outcome,
                failure=failure,
                started_at=now,
                finished_at=now,
            )
            atomic_write_json(directory / "result.json", record)
            verdict = Verdict.failed(outcome, RuntimeError("no sandbox"), phase="provision")
            return EpisodeResult(episode_id, verdict, directory, 0, record)
        result = read_result(json.dumps({"reward": outcome["reward"]}), json.dumps(dict(outcome)))
        rewards = {"reward": result["reward"]}
        record = ResultRecord(
            episode_id=episode_id,
            status=Status.COMPLETED,
            rewards=rewards,
            started_at=now,
            finished_at=now,
        )
        atomic_write_json(directory / "result.json", record)
        atomic_write_json(directory / "lock.json", lock)
        (directory / "verification.json").write_text(json.dumps(result))
        return EpisodeResult(episode_id, Verdict.completed(rewards), directory, 0, record, lock)

    monkeypatch.setattr(task_cli, "_prepare_images", prepare)
    monkeypatch.setattr(task_cli, "run_episode", execute)
    code = await task_cli._calibrate(
        str(tmp_path / "tasks"),
        oracle_config(episode_retries=retries, concurrency=concurrency),
        tmp_path / "runs",
    )
    (path,) = (tmp_path / "runs").glob("calibrate-*/calibration.json")
    record = json.loads(path.read_text())
    jsonschema.validate(record, SCHEMA)
    return code, record["tasks"], capsys.readouterr().out.splitlines(), ran, peak


def _by_name(observed: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {case["name"]: case for case in observed["cases"]}


@pytest.mark.asyncio
async def test_calibrate_runs_the_solution_then_each_case_in_file_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, (observed,), output, ran, peak = await _calibrate(
        tmp_path,
        monkeypatch,
        capsys,
        [
            {"name": "hardcoded-output", "expect": {"reward": 0}},
            {"name": "partial", "expect": {"reward": [0.4, 0.6], "tflops": [600, 680]}},
            {"name": "start-state", "expect": {"reward": 0}},
            {"name": "solution", "expect": {"reward": [0.9, 1]}},
        ],
        {
            "hardcoded-output": {"reward": 1.0},
            "partial": {"reward": 0.5, "tflops": 640},
            "start-state": {"reward": 0.0},
        },
        retries=1,
    )
    assert code == 2
    # Every case is an oracle run of its own directory, one at a time by default, the
    # solution first wherever its entry stands, and a completed case outside its expectation
    # is not retried.
    assert ran == ["solution", "hardcoded-output", "partial", "start-state"]
    assert peak == 1
    assert observed["name"] == "agentslastexam/demo"
    assert observed["passed"] is False
    cases = _by_name(observed)
    assert list(cases) == ran
    assert [case["passed"] for case in cases.values()] == [True, False, True, True]
    assert cases["solution"]["expect"] == {"reward": [0.9, 1.0]}
    assert cases["partial"]["expect"] == {"reward": [0.4, 0.6], "tflops": [600.0, 680.0]}
    assert cases["partial"]["observed"] == {"reward": 0.5, "tflops": 640.0}
    assert [notice["code"] for notice in cases["hardcoded-output"]["failures"]] == [
        "unexpected_value"
    ]
    for case in cases.values():
        assert case["attempt"]["lock_digest"].startswith("sha256:")
    assert output[:5] == [
        "ok    agentslastexam/demo solution: reward=1.0",
        "FAIL  agentslastexam/demo hardcoded-output: reward is 1.0, expected 0.0",
        "ok    agentslastexam/demo partial: reward=0.5, tflops=640.0",
        "ok    agentslastexam/demo start-state: reward=0.0",
        "FAIL  agentslastexam/demo: 3/4 cases as expected",
    ]


@pytest.mark.asyncio
async def test_calibrate_runs_up_to_its_concurrency_and_records_cases_in_file_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    entries = [{"name": name, "expect": {"reward": 1}} for name in ("slow", "quick", "broken")]
    entries.append({"name": "last", "expect": {"reward": 1}})
    durations = {"solution": 0.6, "slow": 0.3}

    def results(observed: dict[str, Any]) -> list[tuple[object, ...]]:
        return [
            (case["name"], case["passed"], case["observed"], case["failures"])
            for case in observed["cases"]
        ]

    runs = {
        concurrency: await _calibrate(
            tmp_path / str(concurrency),
            monkeypatch,
            capsys,
            entries,
            {"broken": Status.ENV_ERROR},
            concurrency=concurrency,
            durations=durations,
        )
        for concurrency in (1, 3)
    }
    code, (observed,), output, ran, peak = runs[3]
    # Three cases run at once and start in file order; each line is printed as its case
    # ends, and calibration.json keeps file order and one case's failure to itself.
    assert peak == 3
    assert ran == ["solution", "slow", "quick", "broken", "last"]
    assert [case["name"] for case in observed["cases"]] == ran
    assert [line.split()[2].rstrip(":") for line in output[:5]] == [
        "quick",
        "broken",
        "last",
        "slow",
        "solution",
    ]
    assert output[5] == "FAIL  agentslastexam/demo: 4/5 cases as expected"
    sequential = runs[1]
    assert sequential[3] == ran and sequential[4] == 1
    assert (code, results(observed)) == (sequential[0], results(sequential[1][0]))


@pytest.mark.asyncio
async def test_one_concurrency_bounds_the_cases_of_every_task_calibrated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, observed, output, ran, peak = await _calibrate(
        tmp_path,
        monkeypatch,
        capsys,
        [{"name": "a", "expect": {"reward": 1}}],
        {},
        concurrency=3,
        durations={"solution": 0.3},
        names=("one", "two"),
    )
    assert code == 0
    # Both Tasks' solutions and the first Task's other case fill the three slots, and the
    # second Task's other case starts once one is free; each Task is recorded in its order.
    assert (peak, ran) == (3, ["solution", "a", "solution", "a"])
    assert [(task["name"], [case["name"] for case in task["cases"]]) for task in observed] == [
        ("agentslastexam/one", ["solution", "a"]),
        ("agentslastexam/two", ["solution", "a"]),
    ]
    assert [line for line in output if line.endswith("as expected")] == [
        "ok    agentslastexam/one: 2/2 cases as expected",
        "ok    agentslastexam/two: 2/2 cases as expected",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrency", [1, 2])
@pytest.mark.parametrize("stop", ["cancel", "error"])
async def test_a_stopped_calibration_starts_no_case_that_was_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, concurrency: int, stop: str
) -> None:
    """Calibration stops when it is cancelled, or when the solution's episode raises an error
    no case records; either way every case that holds a slot ends with it, and none frees
    one for a case still waiting."""
    task_cli = import_module("orbit.run.cli.tasks")
    task = scaffold_task(tmp_path / "demo")
    edit_task_config(
        task, {"calibration": [{"name": name, "expect": {"reward": 1}} for name in "abc"]}
    )
    for name in "abc":
        _with_case(task, name)
    ran: list[str] = []

    async def prepare(tasks, _providers, _continued=None):  # type: ignore[no-untyped-def]
        for item in tasks:
            item.prepared_image = PreparedTaskImage(
                kind=ImageKind.CONTAINER,
                source="solver-local",
                input_identity=DIGEST,
                image_source_identity=DIGEST,
                runtime_ref="orbit-task:fixture",
                prepared_identity=DIGEST,
            )
        return ()

    async def execute(_task, protocol, _providers, **_kwargs):  # type: ignore[no-untyped-def]
        ran.append(protocol.harness.case)
        if stop == "error" and protocol.harness.case == "solution":
            while len(ran) < concurrency:
                await asyncio.sleep(0)
            raise RuntimeError("no case records this")
        await asyncio.Event().wait()

    monkeypatch.setattr(task_cli, "_prepare_images", prepare)
    monkeypatch.setattr(task_cli, "run_episode", execute)
    calibration = asyncio.create_task(
        task_cli._calibrate(str(task), oracle_config(concurrency=concurrency), tmp_path / "runs")
    )
    if stop == "cancel":
        while len(ran) < concurrency:
            await asyncio.sleep(0)
        calibration.cancel()
        with pytest.raises(asyncio.CancelledError):
            await calibration
    else:
        with pytest.RaisesGroup(RuntimeError):
            await calibration
    started = ["solution", "a", "b", "c"][:concurrency]
    assert ran == started
    # Every case was queued before any held a slot, and marked running only once it did.
    (database,) = (tmp_path / "runs").glob("calibrate-*/ledger.db")
    with closing(sqlite3.connect(database)) as ledger:
        rows = ledger.execute("SELECT episode_id, status FROM episodes").fetchall()
    assert {
        episode.removeprefix("agentslastexam.demo-").rpartition("-")[0]: status
        for episode, status in rows
    } == {case: "running" if case in started else "queued" for case in ("solution", *"abc")}


@pytest.mark.asyncio
async def test_a_case_whose_episode_fails_is_not_completed_and_the_rest_still_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, (observed,), _, ran, _ = await _calibrate(
        tmp_path,
        monkeypatch,
        capsys,
        [{"name": "partial", "expect": {"reward": 0.5}}],
        {"solution": Status.ENV_ERROR, "partial": {"reward": 0.5}},
        retries=1,
    )
    assert code == 2
    assert ran == ["solution", "solution", "partial"]
    cases = _by_name(observed)
    attempt = cases["solution"]["attempt"]
    assert (attempt["status"], attempt["rewards"]) == ("env_error", None)
    assert (attempt["lock_path"], attempt["lock_digest"]) == (None, None)
    assert cases["solution"]["observed"] == {}
    assert [notice["code"] for notice in cases["solution"]["failures"]] == ["not_completed"]
    assert cases["partial"]["passed"] is True


@pytest.mark.asyncio
async def test_a_case_meets_its_expectation_by_the_stored_reward_and_the_results_numbers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    measured = {"reward": [0.4, 0.6], "tflops": [600, 680]}
    entries = {
        "rounds-down": ({"reward": [0.4, 0.6]}, {"reward": 0.6049}),
        "rounds-up": ({"reward": [0.4, 0.6]}, {"reward": 0.605}),
        "exact-number": ({"reward": 0.5, "count": 3}, {"reward": 0.5, "count": 3}),
        "measured": (measured, {"reward": 0.5, "tflops": 612.5}),
        "missing": (measured, {"reward": 0.5}),
        "text": ({"reward": 0.5, "label": 1}, {"reward": 0.5, "label": "fast"}),
        "boolean": ({"reward": 0.5, "flag": 1}, {"reward": 0.5, "flag": True}),
    }
    code, (observed,), _, _, _ = await _calibrate(
        tmp_path,
        monkeypatch,
        capsys,
        [{"name": name, "expect": expect} for name, (expect, _) in entries.items()],
        {name: outcome for name, (_, outcome) in entries.items()},
    )
    assert code == 2
    cases = _by_name(observed)
    assert {
        name: (
            cases[name]["observed"],
            [notice["code"] for notice in cases[name]["failures"]],
        )
        for name in entries
    } == {
        "rounds-down": ({"reward": 0.6}, []),
        "rounds-up": ({"reward": 0.61}, ["unexpected_value"]),
        "exact-number": ({"reward": 0.5, "count": 3.0}, []),
        "measured": ({"reward": 0.5, "tflops": 612.5}, []),
        "missing": ({"reward": 0.5, "tflops": None}, ["missing_value"]),
        "text": ({"reward": 0.5, "label": None}, ["not_a_number"]),
        "boolean": ({"reward": 0.5, "flag": None}, ["not_a_number"]),
    }


@pytest.mark.asyncio
async def test_a_case_checks_a_number_at_its_path_in_the_verification_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    expect = {"reward": 0.5, "gap": {"reward": [0.84, 0.88], "steps": 3}}
    outcomes = {
        "nested": {"reward": 0.5, "gap": {"reward": 0.8612, "steps": 3}},
        "outside": {"reward": 0.5, "gap": {"reward": 0.9, "steps": 3}},
        "missing": {"reward": 0.5, "gap": {"steps": 3}},
        "not-an-object": {"reward": 0.5, "gap": 0.86},
        "text": {"reward": 0.5, "gap": {"reward": "close", "steps": 3}},
    }
    code, (observed,), output, _, _ = await _calibrate(
        tmp_path,
        monkeypatch,
        capsys,
        [{"name": name, "expect": expect} for name in outcomes],
        outcomes,
    )
    assert code == 2
    cases = _by_name(observed)
    # Each number is reported by its path, and a nested reward keeps its precision.
    assert cases["nested"]["expect"] == {"reward": 0.5, "gap.reward": [0.84, 0.88], "gap.steps": 3}
    assert {
        name: (
            cases[name]["observed"],
            [(notice["code"], notice["message"]) for notice in cases[name]["failures"]],
        )
        for name in outcomes
    } == {
        "nested": ({"reward": 0.5, "gap.reward": 0.8612, "gap.steps": 3.0}, []),
        "outside": (
            {"reward": 0.5, "gap.reward": 0.9, "gap.steps": 3.0},
            [("unexpected_value", "gap.reward is 0.9, expected [0.84, 0.88]")],
        ),
        "missing": (
            {"reward": 0.5, "gap.reward": None, "gap.steps": 3.0},
            [("missing_value", "gap.reward in the Verification Result is missing")],
        ),
        "not-an-object": (
            {"reward": 0.5, "gap.reward": None, "gap.steps": None},
            [
                (
                    "missing_value",
                    f"gap.{name} in the Verification Result is missing: gap is not an object",
                )
                for name in ("reward", "steps")
            ],
        ),
        "text": (
            {"reward": 0.5, "gap.reward": None, "gap.steps": 3.0},
            [("not_a_number", "gap.reward in the Verification Result is not a number: 'close'")],
        ),
    }
    line = "ok    agentslastexam/demo nested: reward=0.5, gap.reward=0.8612, gap.steps=3.0"
    assert line in output


def test_calibrate_accepts_run_level_judge_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cli = import_module("orbit.run.cli.main")
    config = tmp_path / "verification.toml"
    config.write_text(
        "[verification.llm]\n"
        'provider = "openai"\n'
        'dialect = "openai-responses"\n'
        'model = "gpt-test"\n'
        'reasoning_effort = "medium"\n'
    )
    observed = {}

    async def fake_calibrate(reference, settings, runs_dir):  # type: ignore[no-untyped-def]
        observed.update(reference=reference, settings=settings, runs_dir=runs_dir)
        return 0

    monkeypatch.setattr(cli, "_calibrate", fake_calibrate)
    result = CliRunner().invoke(
        app,
        [
            "calibrate",
            "task",
            "--config",
            str(config),
            "--set",
            'verification.llm.reasoning_effort="high"',
            "--runs-dir",
            str(tmp_path / "runs"),
        ],
    )

    assert result.exit_code == 0, result.output
    assert observed["reference"] == "task"
    assert observed["settings"].verification.llm.reasoning_effort == "high"
    assert observed["runs_dir"] == tmp_path / "runs"


def test_calibrate_runs_the_oracle_whatever_agent_the_configuration_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A configuration for an agent that signs in to its subscription calibrates all the
    same: its cases' episodes, here and in a cluster's jobs, resolve the oracle's
    authentication."""
    from orbit.run.subscription import resolve_authentication

    cli = import_module("orbit.run.cli.main")
    config = tmp_path / "run.toml"
    config.write_text('[agent]\nname = "claude-code"\nauthentication = "subscription"\n')
    seen: list[RunConfig] = []

    async def fake_calibrate(_reference, settings, _runs_dir):  # type: ignore[no-untyped-def]
        seen.append(settings)
        return 0

    monkeypatch.setattr(cli, "_calibrate", fake_calibrate)
    result = CliRunner().invoke(app, ["calibrate", "task", "--config", str(config)])
    assert result.exit_code == 0, result.output
    ((settings,),) = (seen,)
    assert settings.agent.name == "oracle"
    assert resolve_authentication(settings.agent).mode == "api-key"


def test_calibrate_runs_one_case_at_a_time_unless_its_flag_says_otherwise(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """As for `orbit run`, the flag sets the concurrency: a run configuration that raises
    `concurrency` leaves calibration at one case at a time."""
    cli = import_module("orbit.run.cli.main")
    config = tmp_path / "run.toml"
    config.write_text("concurrency = 4\n")
    seen: list[int] = []

    async def fake_calibrate(_reference, settings, _runs_dir):  # type: ignore[no-untyped-def]
        seen.append(settings.concurrency)
        return 0

    monkeypatch.setattr(cli, "_calibrate", fake_calibrate)
    for flags in ([], ["--concurrency", "3"]):
        result = CliRunner().invoke(app, ["calibrate", "task", "--config", str(config), *flags])
        assert result.exit_code == 0, result.output
    assert seen == [1, 3]


@pytest.mark.asyncio
@pytest.mark.parametrize(("policy", "expected"), [("host", True), ("none", False)])
async def test_calibration_passes_artifact_policy_to_episodes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    write_task_repo,  # type: ignore[no-untyped-def]
    policy: str,
    expected: bool,
) -> None:
    repository = write_task_repo("calibration-artifacts")
    task_cli = import_module("orbit.run.cli.tasks")
    digest = "sha256:" + "a" * 64

    async def fake_prepare(tasks, _providers, _continued=None):  # type: ignore[no-untyped-def]
        for task in tasks:
            task.prepared_image = PreparedTaskImage(
                kind=ImageKind.CONTAINER,
                source="solver-local",
                input_identity=digest,
                image_source_identity=digest,
                runtime_ref="orbit-task:fixture",
                prepared_identity=digest,
            )
        return ()

    class EpisodeReached(Exception):
        pass

    async def fake_episode(*_args, **kwargs):  # type: ignore[no-untyped-def]
        assert kwargs["collect_artifacts"] is expected
        assert kwargs["seed"] == 42
        raise EpisodeReached

    monkeypatch.setattr(task_cli, "_prepare_images", fake_prepare)
    monkeypatch.setattr(task_cli, "run_episode", fake_episode)
    settings = oracle_config(seed=42, artifacts={"collect": policy})
    with pytest.RaisesGroup(EpisodeReached):
        await task_cli._calibrate(str(repository), settings, tmp_path / "runs")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "network",
    [
        {"network_mode": "allowlist", "allowed_hosts": ["example.com"]},
        {"network_mode": "blocklist", "blocked_hosts": ["pypi.org"]},
    ],
)
@pytest.mark.parametrize("table", ["agent", "verifier"])
@pytest.mark.parametrize("command", ["calibrate", "run"])
async def test_an_oracle_run_gives_a_listed_task_its_egress_proxy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    write_task_repo,  # type: ignore[no-untyped-def]
    host_checks: AsyncMock,
    command: str,
    table: str,
    network: dict[str, object],
) -> None:
    """An oracle run calls no model, yet the oracle meets the agent's network, and the
    verifier its own, a list included: the episode gets the proxy and a registry for its
    egress session whichever of them has the list."""
    repository = write_task_repo("oracle-list", config={table: network})
    task_cli = import_module("orbit.run.cli.tasks")
    digest = "sha256:" + "a" * 64

    async def fake_prepare(tasks, _providers, _continued=None):  # type: ignore[no-untyped-def]
        for task in tasks:
            task.prepared_image = PreparedTaskImage(
                kind=ImageKind.CONTAINER,
                source="solver-local",
                input_identity=digest,
                image_source_identity=digest,
                runtime_ref="orbit-task:fixture",
                prepared_identity=digest,
            )
        return ()

    class EpisodeReached(Exception):
        pass

    seen: dict[str, object] = {}

    async def fake_episode(task, *_args, **kwargs):  # type: ignore[no-untyped-def]
        seen["gateway"] = kwargs["gateway"]
        network = task.spec.network if table == "agent" else task.spec.verify.network
        session = kwargs["session_registry"].open(
            GatewaySession(
                episode_id=kwargs["episode_id"],
                model="",
                purpose="egress",
                policy=network,
            )
        )
        port = int(kwargs["proxy_url"].rpartition(":")[2])
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            f"CONNECT pypi.org:443 HTTP/1.1\r\nProxy-Authorization: Bearer {session.token}"
            "\r\n\r\n".encode()
        )
        seen["status"] = (await reader.readline()).decode()
        writer.close()
        raise EpisodeReached

    monkeypatch.setattr(task_cli, "_prepare_images", fake_prepare)
    monkeypatch.setattr(task_cli, "run_episode", fake_episode)
    if command == "calibrate":
        with pytest.RaisesGroup(EpisodeReached):
            await task_cli._calibrate(str(repository), oracle_config(), tmp_path / "runs")
    else:
        oracle = RunConfig.model_validate({"agent": {"name": "oracle"}})
        await task_cli._run_one(str(repository), oracle, tmp_path / "runs")
    assert seen["gateway"] is None
    # Its leaves were checked on this Host, once, before the episode.
    ((checked,), _) = host_checks.await_args
    assert [task.spec.name for task in checked] == ["agentslastexam/demo"]
    assert host_checks.await_count == 1
    # The proxy knows the episode's session, and holds it to the Task's list.
    assert str(seen["status"]).split()[1] == "403", seen["status"]


# --- a case runs as a Run's episode does ---


async def _prepared(tasks, _providers, _continued=None):  # type: ignore[no-untyped-def]
    for task in tasks:
        task.prepared_image = PreparedTaskImage(
            kind=ImageKind.CONTAINER,
            source="solver-local",
            input_identity=DIGEST,
            image_source_identity=DIGEST,
            runtime_ref="orbit-task:fixture",
            prepared_identity=DIGEST,
        )
    return ()


def _scored(protocol: Any, kwargs: dict[str, Any], reward: float = 1.0) -> EpisodeResult:
    """A completed episode's records, as ``run_episode`` leaves them, scoring ``reward``, the
    validation check its protocol asks for included."""
    from orbit.core.result import ValidationRound

    episode_id = kwargs["episode_id"]
    directory = kwargs["run_dir"] / episode_id
    directory.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    checked = ValidationRound(
        index=1, status=Status.COMPLETED, reward=reward, started_at=now, finished_at=now
    )
    record = ResultRecord(
        episode_id=episode_id,
        status=Status.COMPLETED,
        rewards={"reward": reward},
        started_at=now,
        finished_at=now,
        validation_rounds=(checked,) if protocol.check_validation else (),
    )
    lock = make_lock()
    atomic_write_json(directory / "result.json", record)
    atomic_write_json(directory / "lock.json", lock)
    return EpisodeResult(
        episode_id, Verdict.completed({"reward": reward}), directory, 0, record, lock
    )


def _two_cases(path: Path) -> Path:
    task = scaffold_task(path)
    edit_task_config(task, {"calibration": [{"name": "partial", "expect": {"reward": 0.5}}]})
    _with_case(task, "partial")
    return task


@pytest.mark.asyncio
async def test_a_case_runs_here_as_an_oracle_runs_episode_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reference solution's episode is an episode of `orbit run --agent oracle`: the same
    protocol, Providers and episode settings reach it, and the Fleet hears of both alike."""
    task_cli = import_module("orbit.run.cli.tasks")
    task = _two_cases(tmp_path / "demo")
    seen: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    planned: dict[str, list[tuple[str, int]]] = {}
    reported: dict[str, list[str]] = {}
    command = ""

    class Fleet:
        async def report_episode(self, episode_id: str, task: str, status: str) -> None:
            reported[command].append(status)

    async def plan(tasks, _providers, _settings, *, label):  # type: ignore[no-untyped-def]
        planned[command] = [(str(task.spec.name), count) for task, count in tasks]
        return Fleet()

    async def execute(_task, protocol, providers, **kwargs):  # type: ignore[no-untyped-def]
        harness = protocol.harness
        state = {**vars(protocol), "harness": (type(harness), harness.case)}
        # Each episode has its own id and records; an agent's resources are the agent's, and
        # a case's oracle, which stands in for it, gets none.
        own = {"episode_id", "run_dir", "provenance", "phase_callback", "agent_resources"}
        settings = {key: value for key, value in kwargs.items() if key not in own}
        seen[command].append((state, {**settings, "providers": type(providers)}))
        reward = 0.5 if harness.case == "partial" else 1.0
        return _scored(protocol, kwargs, reward)

    monkeypatch.setattr(task_cli, "_prepare_images", _prepared)
    monkeypatch.setattr(task_cli, "run_episode", execute)
    monkeypatch.setattr(task_cli, "_plan_on_fleet", plan)
    settings = oracle_config(seed=7, episode_retries=1)
    for command in ("run", "calibrate"):
        seen[command], reported[command] = [], []
        if command == "run":
            code = await task_cli._run_one(str(task), settings, tmp_path / "runs")
        else:
            code = await task_cli._calibrate(str(task), settings, tmp_path / "runs")
        assert code == 0
    ((solution,), (calibrated_solution, partial)) = seen["run"], seen["calibrate"]
    assert calibrated_solution == solution
    assert partial[0]["harness"] == (OracleHarness, "partial")
    assert planned == {
        "run": [("agentslastexam/demo", 1)],
        "calibrate": [("agentslastexam/demo", 2)],
    }
    assert reported == {
        "run": ["running", "completed"],
        "calibrate": ["running", "completed", "running", "completed"],
    }


@pytest.fixture
def cluster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A Slurm cluster stand-in whose every job runs Orbit's `episode-job` in this process as
    it is submitted, with its episode faked, unless it is the first job of a case in ``lose``,
    whose node fails first. Holds the jobs; what each job's episode ran: the oracle's case,
    whether it validates once, how many times its Sandboxes plan to, and whether it got no
    agent's resources; and an oracle Run's configuration of the cluster."""
    task_cli = import_module("orbit.run.cli.tasks")
    episodes = import_module("orbit.run.providers.cluster.episodes")
    jobs: list[Any] = []
    ran: list[tuple[str, bool, int, bool]] = []
    lose: set[str] = set()

    class Job:
        def __init__(self, directory: Path) -> None:
            self.directory, self.id = directory, str(100 + len(jobs))
            self.job_label = f"slurm job {self.id}"
            self.submitted: dict[str, Any] = {}
            self.cancelled: bool | None = None

        def stage(self, _spec: object, *, name: str) -> None:
            self.directory.mkdir(mode=0o700, parents=True)

        async def submit(self, **kwargs: Any) -> None:
            self.submitted = kwargs
            self.spec = episodes.read_spec(self.directory)
            if self.spec.case in lose:
                lose.discard(self.spec.case)
                return
            await task_cli.episode_job(self.directory)

        async def state(self) -> str:
            return ""

        async def ended(self) -> str:
            return "NODE_FAIL"

        async def pending_reason(self) -> str:
            return ""

        async def stop(self, *, cancel: bool = False) -> None:
            self.cancelled = cancel

    def create_job(_config: object, _partition: object) -> Job:
        jobs.append(Job(tmp_path / "cache" / f"job-{len(jobs)}"))
        return jobs[-1]

    async def engine(_site: object) -> Path:
        return Path("/engine/python3")

    def allocation(_site: object, **size: Any) -> CurrentAllocation:
        held = {name: size[name] for name in ("cpus", "memory_mb", "gpus")}
        return CurrentAllocation(jobs[-1].id, ("node0",), **held, deadline=None, partition="cpu")

    async def execute(task, protocol, _providers, **kwargs):  # type: ignore[no-untyped-def]
        bare = kwargs["agent_resources"] == EffectiveAgentResources()
        ran.append((protocol.harness.case, protocol.check_validation, task.validations, bare))
        return _scored(protocol, kwargs, 0.5 if protocol.harness.case == "partial" else 1.0)

    monkeypatch.setattr(episodes, "create_job", create_job)
    monkeypatch.setattr(episodes, "SETTLE_SEC", 0)
    monkeypatch.setattr(episodes, "POLL_SEC", 0)
    monkeypatch.setattr(task_cli, "engine", engine)
    monkeypatch.setattr(task_cli, "current_allocation", allocation)
    monkeypatch.setattr(task_cli, "_prepare_images", _prepared)
    monkeypatch.setattr(task_cli, "run_episode", execute)
    # The job loads the Host's credentials into its environment, which this test's own is.
    (tmp_path / "host.env").write_text("")
    monkeypatch.setenv("ORBIT_ENV_FILE", str(tmp_path / "host.env"))
    slurm = {
        "shared_fs_dir": str(tmp_path / "cache"),
        "partitions": [{"name": "cpu", "max_cpus": 16, "max_memory_mb": 32768}],
    }
    settings = oracle_config(episode_retries=1, sandbox={"providers": ["slurm"], "slurm": slurm})
    return SimpleNamespace(jobs=jobs, ran=ran, lose=lose, settings=settings)


def _calibration(runs: Path) -> dict[str, Any]:
    (path,) = runs.glob("calibrate-*/calibration.json")
    (observed,) = json.loads(path.read_text())["tasks"]
    return observed


@pytest.mark.asyncio
async def test_on_a_cluster_each_case_runs_in_its_own_job_as_a_runs_episode_does(
    tmp_path: Path, cluster: SimpleNamespace
) -> None:
    task_cli = import_module("orbit.run.cli.tasks")
    task, runs = _two_cases(tmp_path / "demo"), tmp_path / "runs"
    assert await task_cli._run_one(str(task), cluster.settings, runs) == 0
    cluster.lose.add("partial")
    assert await task_cli._calibrate(str(task), cluster.settings, runs) == 0
    episode, solution, lost, partial = cluster.jobs
    # Each attempt of each case is one job, submitted as the oracle Run's episode was, and
    # told the same but for its case.
    assert [job.spec.case for job in cluster.jobs] == [None, "solution", "partial", "partial"]
    for job in (solution, lost, partial):
        assert job.submitted == episode.submitted
        own = {"run_dir", "episode_id", "provenance", "case"}
        assert job.spec.model_dump(exclude=own) == episode.spec.model_dump(exclude=own)
    assert episode.submitted["argv"][-2:] == ["episode-job", "."]
    # In its job, each case's oracle ran in the agent's place, with none of an agent's
    # resources; the attempt whose node failed was cancelled and retried in a job of its own,
    # and each job that ran removed the Host's credentials as it read them.
    assert cluster.ran == [
        ("solution", False, 0, False),
        ("solution", False, 0, True),
        ("partial", False, 0, True),
    ]
    assert [job.cancelled for job in cluster.jobs] == [False, False, True, False]
    assert [(job.directory / "credentials.env").exists() for job in cluster.jobs] == [
        False,
        False,
        True,
        False,
    ]
    observed = _calibration(runs)
    assert observed["passed"] is True
    cases = _by_name(observed)
    assert [case["observed"] for case in cases.values()] == [{"reward": 1.0}, {"reward": 0.5}]
    assert [case["attempt"]["status"] for case in cases.values()] == ["completed", "completed"]


@pytest.mark.asyncio
async def test_on_a_cluster_a_cases_job_validates_its_final_state_once(
    tmp_path: Path, cluster: SimpleNamespace
) -> None:
    task_cli = import_module("orbit.run.cli.tasks")
    task, runs = _two_cases(tmp_path / "demo"), tmp_path / "runs"
    edit_task_config(task, {"agent": {"validation_rounds": 1}})
    assert await task_cli._calibrate(str(task), cluster.settings, runs) == 0
    assert [job.spec.validations for job in cluster.jobs] == [1, 1]
    assert cluster.ran == [("solution", True, 1, True), ("partial", True, 1, True)]
    cases = _by_name(_calibration(runs))
    assert [case["validation"]["passed"] for case in cases.values()] == [True, True]
