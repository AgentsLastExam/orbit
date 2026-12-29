"""Run a Harbor oracle with uploaded and image-owned tests."""

import json
from pathlib import Path

import pytest

from orbit.run.cli.tasks import _run_one
from tests.support import oracle_config, write_task

pytestmark = [pytest.mark.integration, pytest.mark.needs_docker]


@pytest.mark.asyncio
@pytest.mark.parametrize("bundled", [False, True])
async def test_harbor_inputs_and_image_workdir(tmp_path: Path, bundled: bool) -> None:
    root = write_task(
        tmp_path / "hello",
        config={
            "schema_version": "1.4",
            "verifier": {"environment_mode": "separate" if bundled else "shared"},
        },
        dockerfile="FROM ubuntu:24.04\nRUN useradd -m user && mkdir /job\nWORKDIR /job\n",
        solve="""set -eu
test "$PWD" = /job
test -f /solution/solve.sh
test ! -e /solution/excluded
test ! -e /tests/test.sh
echo ok > /logs/artifacts/answer
""",
        test=None
        if bundled
        else """set -eu
test "$PWD" = /job
test ! -e /tests/local.txt
test -f /tests/fixtures/expected.txt
test ! -e /tests/fixtures/other.txt
cmp /tests/fixtures/expected.txt /logs/artifacts/answer
echo 1 > /logs/verifier/reward.txt
""",
    )
    (root / "solution/.harborignore").write_text("excluded\n")
    (root / "solution/excluded").touch()
    tests = root / "tests"
    if bundled:
        tests.mkdir()
        (tests / "Dockerfile").write_text(
            "FROM ubuntu:24.04\nRUN useradd -m user\nWORKDIR /grader\nCOPY check /tests/test.sh\n"
        )
        (tests / "check").write_text("""set -eu
test "$PWD" = /grader
test ! -e /solution/solve.sh
test "$(cat /logs/artifacts/answer)" = ok
echo 1 > /logs/verifier/reward.txt
""")
    else:
        (tests / ".harborignore").write_text("*.txt\n")
        (tests / "local.txt").touch()
        (tests / "fixtures").mkdir()
        (tests / "fixtures/.harborignore").write_text("!expected.txt\n")
        (tests / "fixtures/expected.txt").write_text("ok\n")
        (tests / "fixtures/other.txt").touch()
    settings = oracle_config(sandbox={"providers": ["docker:runc"]})
    runs = tmp_path / "runs"
    assert await _run_one(str(root), settings, runs, run_id="harbor") == 0
    (record,) = (runs / "harbor").glob("*/verification.json")
    assert json.loads(record.read_text())["reward"] == 1


@pytest.mark.asyncio
async def test_indirect_nonzero_exit_leaves_only_diagnostic_evidence(tmp_path: Path) -> None:
    root = write_task(
        tmp_path / "crash",
        config={"schema_version": "1.4"},
        dockerfile="FROM ubuntu:24.04\nRUN useradd -m user\n",
        solve="true\n",
        test="echo 0 > /logs/verifier/reward.txt\nbash -c 'exit 1'\n",
    )
    settings = oracle_config(sandbox={"providers": ["docker:runc"]})
    runs = tmp_path / "runs"
    assert await _run_one(str(root), settings, runs, run_id="crash") != 0
    (diagnostic,) = (runs / "crash").glob("*/logs/verifier/reward.txt")
    assert diagnostic.read_text().strip() == "0"
    assert not list((runs / "crash").glob("*/verification.json"))


@pytest.mark.asyncio
async def test_native_grading_preserves_image_owned_tests(tmp_path: Path) -> None:
    root = write_task(
        tmp_path / "native",
        dockerfile=(
            "FROM ubuntu:24.04\n"
            "RUN useradd -m user && mkdir /tests && echo original > /tests/test.sh\n"
            'CMD ["sleep", "infinity"]\n'
        ),
        solve="true\n",
        test="""set -eu
test "$PWD" = /opt/orbit/tests
test "$(cat /tests/test.sh)" = original
echo 1 > /logs/verifier/reward.txt
""",
    )
    settings = oracle_config(sandbox={"providers": ["docker:runc"]})
    runs = tmp_path / "runs"
    assert await _run_one(str(root), settings, runs, run_id="native") == 0
    (record,) = (runs / "native").glob("*/verification.json")
    assert json.loads(record.read_text())["reward"] == 1
