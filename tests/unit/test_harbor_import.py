"""The same static import applies to every caller, before a Provider is needed."""

from pathlib import Path

import pytest
from tests.support import write_task
from typer.testing import CliRunner

from orbit.core.errors import TaskDefinitionError
from orbit.run.cli.main import app
from orbit.run.lint import lint_repository
from orbit.run.tasksets.manifest import load_task_folder, load_tasks

pytestmark = pytest.mark.unit


def test_import_resolves_legacy_resources_and_preserves_raw_inputs(tmp_path: Path) -> None:
    task = write_task(tmp_path / "simple", instruction="# Canary string\n\nAnswer\n# canary\n")
    manifest = task / "task.toml"
    raw = """version = "1.0"
source = "example"
artifacts = [{source = "/logs/artifacts/", service = "main", exclude = ["*.tmp"]}]
[environment]
docker_image = "example/solver:v1"
cpus = 2.0
memory = "1.5G"
storage = "128M"
[verifier.environment]
memory = "524288K"
storage = "2G"
mcp_servers = []
os = "Linux"
"""
    manifest.write_text(raw)
    loaded = load_task_folder(task)
    spec = loaded.spec
    assert spec.instruction == "Answer\n# canary\n"
    assert spec.metadata["source"] == "example"
    assert spec.image.ref == "example/solver:v1"
    assert spec.resources.memory_mb == 1536 and spec.resources.storage_mb == 128
    assert spec.verify.resources is not None
    assert spec.verify.resources.memory_mb == 512 and spec.verify.resources.storage_mb == 2048
    assert spec.inputs and spec.inputs.tests_source == "upload"
    (artifact,) = spec.artifacts
    assert artifact.exclude == ("*.tmp",) and artifact.destination == "logs/artifacts"
    built = load_tasks(task, force_build=True)[0]
    assert built.image_source_digest and built.spec.image.ref is None
    assert built.spec.spec_hash != spec.spec_hash
    assert manifest.read_text() == raw
    assert built.task_digest == loaded.task_digest
    assert any("no-network" in warning for warning in loaded.warnings)


def test_bundled_verifier_does_not_require_a_local_script(tmp_path: Path) -> None:
    root = write_task(
        tmp_path / "test",
        test=None,
        config={"schema_version": "1.4", "verifier": {"environment": {"docker_image": "grader:1"}}},
    )
    spec = load_task_folder(root).spec
    assert spec.inputs and spec.inputs.tests_source == "image"
    assert [item.source for item in spec.artifacts] == ["/logs/artifacts"]
    assert not [f for f in lint_repository(root) if f.severity == "error"]


@pytest.mark.parametrize("version", ["0.2", "1.4"])
def test_no_solution_is_an_error_only_when_needed(tmp_path: Path, version: str) -> None:
    root = write_task(tmp_path / "task", config={"schema_version": version}, solve=None)
    assert not load_task_folder(root).spec.calibration
    assert not [f for f in lint_repository(root) if f.severity == "error"]
    for args in (["run", str(root), "--agent", "oracle"], ["calibrate", str(root)]):
        result = CliRunner().invoke(app, args)
        assert result.exit_code != 0 and "reference solution" in result.output


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[environment]\ncpus=1.5", "whole CPUs"),
        ('[environment]\nmemory="2G"\nmemory_mb=1', "conflicts"),
        ('[environment]\nstorage="1TB"', "environment.storage"),
        ("[agent]\nuser=1001", "account name"),
        ('steps=[{name="first"}]', "steps is not supported"),
        ('artifacts=[{source="/data",service="db"}]', "artifact service"),
        ('[environment]\nos="windows"', "Linux containers"),
    ],
)
def test_incompatible_inputs_fail_before_preparation(
    tmp_path: Path, text: str, message: str
) -> None:
    root = write_task(tmp_path / "task")
    (root / "task.toml").write_text(text)
    with pytest.raises(TaskDefinitionError, match=message):
        load_tasks(root)


def test_collection_reports_all_unsupported_tasks_before_any_build(tmp_path: Path) -> None:
    for name, end in (("one", 'exit "${rc}"'), ("two", "exit $rc"), ("three", "exit 1")):
        write_task(
            tmp_path / name,
            name="demo/" + name,
            config={"schema_version": "1.4"},
            test=f"grader\nrc=$?\necho 0 > /logs/verifier/reward.txt\n{end}\n",
        )
    root = write_task(tmp_path / "four", config={"schema_version": "1.3"})
    (root / "environment/compose.yml").touch()
    other = write_task(tmp_path / "five", config={"schema_version": "1.3"})
    (other / "trajectory.json").touch()
    for args in (["lint"], ["prepare"], ["run", "--agent", "nop"]):
        result = CliRunner().invoke(app, [*args, str(tmp_path)])
        assert result.exit_code != 0
        assert result.output.count("tests/test.sh:4") == 3, result.output
        if args == ["lint"]:
            assert "5 problem(s)" in result.output
        assert "compose.yml" in result.output and "trajectory.json" in result.output


def test_grading_failure_and_native_scripts_are_not_reinterpreted(tmp_path: Path) -> None:
    root = write_task(tmp_path / "task", test="echo 0 > /logs/verifier/reward.txt\nexit 1\n")
    assert load_task_folder(root).spec.inputs is None
    (root / "task.toml").write_text('schema_version = "1.4"')
    entry = root / "tests/test.sh"
    entry.write_text("if ! echo 1 > /logs/verifier/reward.txt; then\n exit 5\nfi\n")
    assert load_task_folder(root).harbor
    entry.write_text("if ! grader; then\n exit 2\nfi\necho 0 > /logs/verifier/reward.txt\nexit 0\n")
    assert load_task_folder(root).harbor
    (root / "tests/.harborignore").write_text("*.sh\n")
    with pytest.raises(TaskDefinitionError, match="excluded"):
        load_task_folder(root)


def test_unsupported_overlay_does_not_silently_lose_inputs(tmp_path: Path) -> None:
    root = write_task(tmp_path / "task", dockerfile=None)
    (root / "task.toml").write_text('[environment]\ndocker_image = "solver:v1"')
    assert load_task_folder(root).spec.image.ref == "solver:v1"
    (root / "environment").mkdir()
    (root / "environment/build.sh").touch()
    with pytest.raises(TaskDefinitionError, match="environment/ upload"):
        load_task_folder(root)


def test_static_checks_include_nested_ignore_rules_and_inline_exit(tmp_path: Path) -> None:
    root = write_task(tmp_path / "task", config={"schema_version": "1.4"})
    (root / "tests/data").mkdir()
    ignore = root / "tests/data/.harborignore"
    ignore.write_bytes(b"\xff")
    with pytest.raises(TaskDefinitionError, match="invalid ignore file"):
        load_task_folder(root)
    ignore.unlink()
    entry = root / "tests/test.sh"
    entry.write_text('echo 0 | tee "/logs/verifier/reward.txt"; exit 1\n')
    with pytest.raises(TaskDefinitionError, match=r"test\.sh:1"):
        load_task_folder(root)
    entry.write_text("rc=$?\nrc=0\necho 0 > /logs/verifier/reward.txt\nexit $rc\n")
    assert load_task_folder(root).harbor
