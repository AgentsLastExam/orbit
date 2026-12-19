import os
from pathlib import Path

import pytest
from tests.support import SlurmStandIn, edit_task_config, nop_config

from orbit.core.result import SandboxOutcome
from orbit.run.execution import _REVERIFIED
from orbit.run.retained import RetainedEpisode
from orbit.run.scaffold import scaffold_task
from orbit.run.tasksets.manifest import load_tasks

pytestmark = pytest.mark.unit


def _kept(handle: str) -> SandboxOutcome:
    return SandboxOutcome(
        roles=("solver",),
        requested="keep",
        outcome="retained",
        provider=handle.partition(":")[0],
        handle=handle,
    )


@pytest.mark.parametrize(
    "relative",
    [
        "instruction.md",
        "environment/Dockerfile",
        "environment/setup/setup.sh",
        "other.txt",
    ],
)
def test_non_verifier_change_requires_new_solver(tmp_path: Path, relative: str):
    root = scaffold_task(tmp_path / "task")
    before = load_tasks(root)[0].non_verifier_digest
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(target.read_text() + "\n# changed\n" if target.exists() else "new")
    assert load_tasks(root)[0].non_verifier_digest != before


def test_calibration_cases_preserve_source_identity(tmp_path: Path):
    """No case, the reference solution included, reaches an evaluated agent, so a cheating
    case added while tests/ is fixed leaves the runs that exposed the cheat reverifiable."""
    root = scaffold_task(tmp_path / "task")
    before = load_tasks(root)[0].non_verifier_digest
    (root / "solution/solve.sh").write_text("#!/usr/bin/env bash\ntrue\n")
    edit_task_config(
        root,
        {
            "solution": {"env": {"REGION": "eu"}},
            "calibration": [{"name": "hardcoded-output", "expect": {"reward": 0}}],
        },
    )
    (root / "calibration/hardcoded-output").mkdir(parents=True)
    (root / "calibration/hardcoded-output/solve.sh").write_text("true\n")
    assert load_tasks(root)[0].non_verifier_digest == before
    edit_task_config(root, {"agent": {"timeout_sec": 301}})
    assert load_tasks(root)[0].non_verifier_digest != before


@pytest.mark.parametrize(
    "relative",
    [
        "tests/test.sh",
        "tests/assets/input",
        "environment/assets/input",
        "solution/assets/input",
    ],
)
def test_verifier_and_asset_changes_preserve_source_identity(tmp_path: Path, relative: str):
    """Asset bytes are identified by their commit, which reverification compares separately."""
    root = scaffold_task(tmp_path / "task")
    before = load_tasks(root)[0].non_verifier_digest
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("new verifier material")
    assert load_tasks(root)[0].non_verifier_digest == before


def test_loading_a_task_never_reads_asset_bytes(tmp_path: Path):
    root = scaffold_task(tmp_path / "task")
    unreadable = root / "environment" / "assets" / "large.bin"
    unreadable.parent.mkdir(parents=True)
    unreadable.write_bytes(b"x")
    unreadable.chmod(0)
    try:
        task = load_tasks(root)[0]
        assert task.non_verifier_digest.startswith("sha256:")
        assert task.task_digest.startswith("sha256:")
    finally:
        unreadable.chmod(0o600)


def test_timestamps_do_not_change_content_identity(tmp_path: Path):
    root = scaffold_task(tmp_path / "task")
    before = load_tasks(root)[0].non_verifier_digest
    os.utime(root / "environment/Dockerfile", (1, 1))
    assert load_tasks(root)[0].non_verifier_digest == before
    (root / "instruction.md").chmod(0o755)
    assert load_tasks(root)[0].non_verifier_digest != before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["outside", "missing_record", "image", "assets", "tests", "tests_unchanged"]
)
async def test_reverify_refuses_changed_or_unrecorded_inputs_before_attaching(
    tmp_path, monkeypatch, capsys, change
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from tests.unit.test_runtime_contracts import make_lock

    from orbit.run.cli import tasks as task_cli

    root = scaffold_task(tmp_path / "task")
    task = load_tasks(root)[0]
    lock = make_lock()
    declaration = task.spec.image
    if change == "image":
        # Declared otherwise when the solver ran, though no Task file changed since.
        declaration = declaration.model_copy(update={"user": "other"})
    lock = lock.model_copy(
        update={
            "task": lock.task.model_copy(
                update={
                    "name": task.spec.name,
                    "non_verifier_digest": None
                    if change == "missing_record"
                    else task.non_verifier_digest,
                }
            ),
            "image": lock.image.model_copy(update={"declaration": declaration}),
        }
    )
    if change.startswith("tests"):
        # tests/ validated the source agent's rounds, so its results reached that agent.
        lock = lock.model_copy(
            update={
                "task": lock.task.model_copy(update={"content_digest": task.task_digest}),
                "validation_rounds": 1,
                "validation_stage": "tests",
            }
        )
    if change == "tests":
        (root / "tests/test.sh").write_text("#!/usr/bin/env bash\nexit 0\n")
    if change == "tests_unchanged":
        # The Task is as it was, so the next check, of the image, refuses it instead.
        lock = lock.model_copy(
            update={
                "image": lock.image.model_copy(
                    update={"declaration": declaration.model_copy(update={"user": "other"})}
                )
            }
        )
    if change == "outside":
        instruction = root / "instruction.md"
        instruction.write_text(instruction.read_text() + "\nDifferent solver task")
    if change == "assets":
        # The source run had no assets; uncommitted ones cannot be proven unchanged.
        asset = root / "environment" / "assets" / "seed.json"
        asset.parent.mkdir(parents=True)
        asset.write_text("{}")
    monkeypatch.setattr(
        task_cli,
        "retained_source_episodes",
        lambda _: (
            RetainedEpisode(
                tmp_path / "source", SimpleNamespace(episode_id="old"), lock, _kept("docker:old")
            ),
        ),
    )
    attach = AsyncMock(side_effect=AssertionError("must reject before attachment"))
    monkeypatch.setattr("orbit.run.retained.attach_retained", attach)
    code = await task_cli._reverify(str(root), tmp_path / "source", nop_config(), tmp_path / "runs")
    assert code == 2
    attach.assert_not_called()
    refusal = {
        "outside": "content outside tests/ changed",
        "missing_record": "content outside tests/ changed",
        "image": "its image differs from the source run's",
        "assets": "Task assets differ from the source run",
        "tests": "tests/ validated the source agent's rounds and the Task changed since",
        "tests_unchanged": "its image differs from the source run's",
    }
    err = capsys.readouterr().err
    assert refusal[change] in err
    if change == "tests_unchanged":
        assert "tests/ validated" not in err


@pytest.mark.asyncio
async def test_reverify_takes_the_solver_kind_from_its_run_and_reads_only_the_verifier(
    tmp_path, monkeypatch
):
    """A reused solver is not prepared again, so its registry is not read either: the
    tag may be gone, or name another kind of image by now."""
    from types import SimpleNamespace

    from tests.unit.test_runtime_contracts import DIGEST, make_lock

    from orbit.core.errors import ProviderStartError
    from orbit.core.taskspec import ImageKind
    from orbit.run.cli import tasks as task_cli

    root = scaffold_task(tmp_path / "task")
    (root / "environment/Dockerfile").unlink()
    config = root / "task.toml"
    config.write_text(
        config.read_text()
        .replace("[environment]\n", '[environment]\nimage = "ghcr.io/acme/solver:1"\n')
        .replace("[verifier]\n", '[verifier]\nenvironment_mode = "separate"\n')
        + '\n[verifier.environment]\nimage = "ghcr.io/acme/verifier:1"\n'
    )
    task = load_tasks(root)[0]
    assert task.spec.image.kind is None and task.spec.verify.image is not None
    recorded = task.spec.image.model_copy(update={"kind": ImageKind.VM})
    lock = make_lock()
    lock = lock.model_copy(
        update={
            "task": lock.task.model_copy(
                update={"name": task.spec.name, "non_verifier_digest": task.non_verifier_digest}
            ),
            "image": lock.image.model_copy(
                update={
                    "declaration": recorded,
                    "source": "ref",
                    "image_source_identity": None,
                    "resolved_reference": f"ghcr.io/acme/solver@{DIGEST}",
                }
            ),
        }
    )
    monkeypatch.setattr(
        task_cli,
        "retained_source_episodes",
        lambda _: (
            RetainedEpisode(
                tmp_path / "source", SimpleNamespace(episode_id="old"), lock, _kept("qemu:old")
            ),
        ),
    )
    monkeypatch.setattr(task_cli, "observe_task_assets", lambda task: None)
    read: list[str] = []

    async def classify(reference: str) -> ImageKind:
        read.append(reference)
        return ImageKind.CONTAINER

    prepared: list[tuple[object, object, object]] = []

    async def prepare_verifier(task, providers):  # type: ignore[no-untyped-def]
        prepared.append((task.spec.image, task.spec.verify.image.kind, task.prepared_image.kind))
        raise ProviderStartError("stop before the verifier starts")

    monkeypatch.setattr("orbit.run.task_images.classify_image", classify)
    monkeypatch.setattr(task_cli, "prepare_verifier_image_result", prepare_verifier)
    code = await task_cli._reverify(str(root), tmp_path / "source", nop_config(), tmp_path / "runs")
    assert code == 2
    assert read == ["ghcr.io/acme/verifier:1"]
    assert prepared == [(recorded, ImageKind.CONTAINER, ImageKind.VM)]


@pytest.mark.asyncio
async def test_reverify_fails_only_the_task_whose_image_no_registry_answers_for(
    tmp_path, monkeypatch, capsys
):
    """One unreachable image is that Task's failure, not the whole reverification's."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from tests.unit.test_runtime_contracts import make_lock

    from orbit.core.errors import ProviderStartError
    from orbit.run.cli import tasks as task_cli

    root = scaffold_task(tmp_path / "task")
    config = root / "task.toml"
    config.write_text(
        config.read_text().replace("[verifier]\n", '[verifier]\nenvironment_mode = "separate"\n')
        + '\n[verifier.environment]\nimage = "ghcr.io/acme/gone:1"\n'
    )
    task = load_tasks(root)[0]
    lock = make_lock()
    lock = lock.model_copy(
        update={
            "task": lock.task.model_copy(
                update={"name": task.spec.name, "non_verifier_digest": task.non_verifier_digest}
            ),
            "image": lock.image.model_copy(update={"declaration": task.spec.image}),
        }
    )
    monkeypatch.setattr(
        task_cli,
        "retained_source_episodes",
        lambda _: (
            RetainedEpisode(
                tmp_path / "source", SimpleNamespace(episode_id="old"), lock, _kept("docker:old")
            ),
        ),
    )

    async def unreachable(reference: str) -> object:
        raise ProviderStartError(f"cannot read the manifest of {reference}")

    monkeypatch.setattr("orbit.run.task_images.classify_image", unreachable)
    prepare = AsyncMock(side_effect=AssertionError("its verifier was prepared"))
    monkeypatch.setattr(task_cli, "prepare_verifier_image_result", prepare)
    code = await task_cli._reverify(str(root), tmp_path / "source", nop_config(), tmp_path / "runs")
    assert code == task_cli.EXIT_SOME_FAILED
    prepare.assert_not_called()
    (refusal,) = capsys.readouterr().err.splitlines()
    assert refusal.startswith(f"{task.spec.name}: ")
    assert refusal.endswith("cannot read the manifest of ghcr.io/acme/gone:1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "kept", "refusal"),
    [
        ("snapshot", "retained", "kept its solver running instead"),
        ("snapshot", "unserved", "its verifier boots from the snapshot docker:runc keeps"),
        ("separate", "shared", "kept the Sandbox its shared verifier ran in"),
        ("snapshot", "shared-snapshot", "kept the Sandbox its shared verifier ran in"),
    ],
)
async def test_reverify_refuses_a_source_its_verification_cannot_use(
    tmp_path, monkeypatch, capsys, mode, kept, refusal
):
    """A snapshot verifier needs its source's solver snapshot, on a Provider that serves it,
    and shared verification the solver running; a separate verifier takes either. A verifier
    of its own needs the solver as its agent left it, not a Sandbox a shared verifier
    changed."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from tests.support import edit_task_config
    from tests.unit.test_runtime_contracts import make_lock

    from orbit.run.cli import tasks as task_cli

    root = scaffold_task(tmp_path / "task")
    # docker:runc gives no perf, which this snapshot verifier asks for.
    environment = {"container_features": ["perf"]} if kept == "unserved" else {"cpus": 1}
    edit_task_config(root, {"verifier": {"environment_mode": mode, "environment": environment}})
    task = load_tasks(root)[0]
    lock = make_lock()
    lock = lock.model_copy(
        update={
            "task": lock.task.model_copy(
                update={"name": task.spec.name, "non_verifier_digest": task.non_verifier_digest}
            ),
            "image": lock.image.model_copy(update={"declaration": task.spec.image}),
        }
    )
    running = kept in {"retained", "shared"}
    outcome = SandboxOutcome(
        roles=("solver", "verifier") if kept.startswith("shared") else ("solver",),
        requested="keep" if running else "snapshot",
        outcome="retained" if running else "snapshotted",
        provider="docker",
        handle="docker:old" if running else "docker:snapshot:old",
    )
    monkeypatch.setattr(
        task_cli,
        "retained_source_episodes",
        lambda _: (
            RetainedEpisode(tmp_path / "source", SimpleNamespace(episode_id="old"), lock, outcome),
        ),
    )
    monkeypatch.setattr(task_cli, "observe_task_assets", lambda task: None)
    attach = AsyncMock(side_effect=AssertionError("must reject before attachment"))
    monkeypatch.setattr("orbit.run.retained.attach_retained", attach)
    episode = AsyncMock(side_effect=AssertionError("must reject before any episode"))
    monkeypatch.setattr("orbit.run.execution.run_episode", episode)
    code = await task_cli._reverify(str(root), tmp_path / "source", nop_config(), tmp_path / "runs")
    assert code == task_cli.EXIT_SOME_FAILED
    attach.assert_not_called()
    episode.assert_not_called()
    assert refusal in capsys.readouterr().err


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["snapshot", "separate"])
async def test_a_fleet_solver_is_reverified_with_the_image_its_nodes_keep(tmp_path, mode):
    """The Fleet prepares images on its Nodes, under the key the Run gives them: a solver
    of the Fleet's, reused by a verifier that boots from its snapshot or from its image, is
    named by that key again, which the Fleet then accepts."""
    from types import SimpleNamespace

    from tests.support import edit_task_config
    from tests.unit.test_runtime_contracts import make_lock

    from orbit.core.config import RunConfig
    from orbit.run.cli import tasks as task_cli
    from orbit.run.providers import ProviderRegistry
    from orbit.run.providers.fleet import FleetProvider
    from orbit.run.task_images import prepare_verifier_image_result

    root = scaffold_task(tmp_path / "task")
    edit_task_config(root, {"verifier": {"environment_mode": mode, "environment": {"cpus": 1}}})
    task = load_tasks(root)[0]
    fleet = FleetProvider(SimpleNamespace(recipes={}))  # type: ignore[arg-type]
    registry = ProviderRegistry(RunConfig())
    registry._instances["fleet"] = fleet
    task.provider = task.verifier_provider = "fleet"
    image = await task_cli._reused_solver_image(task, make_lock(), registry)
    assert await fleet.prepare_image(image) is image
    task.prepared_image = image
    reused = await prepare_verifier_image_result(task, fleet)
    assert reused is not None and await fleet.prepare_image(reused.image) is image


@pytest.mark.asyncio
async def test_on_a_cluster_each_reverification_runs_in_a_job_of_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reverification is an episode of a Run, and takes the path one takes: on a cluster,
    each kept solver it verifies is verified in a job of its own, which boots the verifier
    from the snapshot its source episode wrote out, with that episode's seed, and leaves the
    snapshot as it was."""
    from unittest.mock import AsyncMock

    from test_episode_retries import write_result
    from test_runtime_contracts import make_lock

    from orbit.core.result import ResultRecord
    from orbit.core.verdict import Status
    from orbit.run.cli import tasks as task_cli
    from orbit.run.protocol.episode_protocol import ReverificationProtocol, SolverSnapshot
    from orbit.run.providers import ProviderRegistry
    from orbit.run.recording import atomic_write_json

    cluster = SlurmStandIn(tmp_path, monkeypatch)
    root = scaffold_task(tmp_path / "task")
    config = root / "task.toml"
    config.write_text(config.read_text() + 'environment_mode = "snapshot"\n')
    task = load_tasks(root)[0]
    for seed, name in enumerate(("first", "second"), start=11):
        source = write_result(tmp_path / "source" / name, Status.COMPLETED, 1)
        kept = SandboxOutcome(
            roles=("solver",),
            requested="snapshot",
            outcome="snapshotted",
            provider="slurm",
            handle=f"slurm:{name}/0",
        )
        record: ResultRecord = source.record.model_copy(update={"sandboxes": (kept,)})
        atomic_write_json(source.run_dir / "result.json", record)
        lock = make_lock(seed=seed)
        allocation = lock.resources.effective.model_copy(update={"provider": "slurm"})
        lock = lock.model_copy(
            update={
                "task": lock.task.model_copy(
                    update={"name": task.spec.name, "non_verifier_digest": task.non_verifier_digest}
                ),
                "resources": lock.resources.model_copy(update={"effective": allocation}),
            }
        )
        atomic_write_json(source.run_dir / "lock.json", lock)
    ran: list[tuple[str, str, int, object]] = []

    async def execute(_task, protocol, _providers, **kwargs):  # type: ignore[no-untyped-def]
        assert isinstance(protocol, ReverificationProtocol)
        assert isinstance(protocol.solver, SolverSnapshot)
        ran.append(
            (
                protocol.solver.handle,
                protocol.source_run_dir.name,
                kwargs["seed"],
                kwargs["sandbox_retention"],
            )
        )
        return write_result(kwargs["run_dir"] / kwargs["episode_id"], Status.COMPLETED, 1)

    monkeypatch.setattr(ProviderRegistry, "preflight", AsyncMock())
    monkeypatch.setattr(task_cli, "prepare_verifier_image_result", AsyncMock(return_value=None))
    monkeypatch.setattr("orbit.run.execution.run_episode", execute)
    settings = nop_config(sandbox=cluster.sandbox)
    code = await task_cli._reverify(str(root), tmp_path / "source", settings, tmp_path / "runs")
    assert code == 0
    # One job for each source, each running Orbit's episode-job and told only the source.
    assert [Path(job.spec.reverifies).name for job in cluster.jobs] == ["first", "second"]
    assert all(job.submitted["argv"][-2:] == ["episode-job", "."] for job in cluster.jobs)
    assert all(job.spec.case is None for job in cluster.jobs)
    kept_as_it_was = _REVERIFIED
    assert ran == [
        ("slurm:first/0", "first", 11, kept_as_it_was),
        ("slurm:second/0", "second", 12, kept_as_it_was),
    ]
    (run,) = (tmp_path / "runs").glob("reverify-*")
    assert sorted(
        path.parent.name.rpartition("-reverify-")[0] for path in run.glob("*/result.json")
    ) == [
        "first",
        "second",
    ]
