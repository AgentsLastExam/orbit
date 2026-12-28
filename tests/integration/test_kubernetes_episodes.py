"""Episodes on a Kubernetes cluster, each in a Job of its own, submitted from this host as
``orbit run`` submits them. ORBIT_TEST_KUBERNETES_CONFIG names the cluster's Run TOML; each
Task and its runs go below its ``shared_fs_dir``, which this host and every worker Pod see.
ORBIT_TEST_BATCH_GPUS=1 gives the solver a GPU, which it checks."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from orbit.core.config import load_run_config
from orbit.core.result import ResultRecord
from orbit.core.verdict import Status
from tests.support import write_task

pytestmark = [pytest.mark.integration, pytest.mark.needs_kubernetes]

_IMAGE = 'FROM python:3.12-slim-bookworm\nRUN useradd -m researcher\nCMD ["sleep", "infinity"]\n'
#: Checks the GPU the solver was given, by the image's own Python.
_GPU = """\
python3 - <<'PYTHON'
import ctypes as c
cuda = c.CDLL("libcuda.so.1")
count = c.c_int()
assert cuda.cuInit(0) == 0 and cuda.cuDeviceGetCount(c.byref(count)) == 0
assert count.value == 1, count.value
PYTHON
"""
#: The verifier's check of what the solver left, and its reward.
_VERIFY = """\
exec "$ORBIT_VERIFY_PYTHON" - <<'PYTHON'
from pathlib import Path
from orbit_verify import write
home = Path("/home/researcher")
assert (home / "answer").read_text().strip() == "solved"
write({"reward": 1.0})
PYTHON
"""


@pytest.fixture
def cluster() -> Iterator[tuple[Path, Path]]:
    """The Run TOML, and a directory of this test's below its ``shared_fs_dir``."""
    path = os.environ.get("ORBIT_TEST_KUBERNETES_CONFIG")
    if not path:
        pytest.skip("set ORBIT_TEST_KUBERNETES_CONFIG to a Run TOML for a Kubernetes cluster")
    config = load_run_config(run_path=Path(path))
    site = config.sandbox.kubernetes
    assert config.sandbox.providers == ("kubernetes",) and site is not None
    with TemporaryDirectory(dir=site.shared_fs_dir, prefix="orbit-test-") as shared:
        yield Path(path).resolve(), Path(shared)


def _run(config: Path, task: Path) -> ResultRecord:
    """Run ``task`` once with the oracle agent; its result, which completed."""
    runs = task.parent / "runs"
    done = subprocess.run(
        [sys.executable, "-m", "orbit.run.cli", "run", str(task), "--config", str(config),
         "--agent", "oracle", "--runs-dir", str(runs), "--run-id", "test",
         "--episode-retries", "0"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    paths = list((runs / "test").glob("*/result.json"))
    assert paths, done.stdout + done.stderr
    result = ResultRecord.model_validate_json(paths[0].read_text())
    assert result.status is Status.COMPLETED, result.failure
    assert result.rewards == {"reward": 1.0}
    assert {role for item in result.sandboxes for role in item.roles} == {"solver", "verifier"}
    assert all(item.outcome == "destroyed" for item in result.sandboxes)
    return result


def test_a_solver_and_its_snapshot_verifier_run_in_one_job(cluster) -> None:
    config, shared = cluster
    gpus = int(os.environ.get("ORBIT_TEST_BATCH_GPUS", "0"))
    for name, data in (("train", "solved"), ("answers", "secret")):
        root = shared / "shared" / name
        root.mkdir(parents=True)
        (root / "input").write_text(data)
    task = write_task(
        shared / "task",
        name="orbit/kubernetes-snapshot",
        dockerfile=_IMAGE,
        config={
            "environment": {
                "cpus": 2,
                "memory_mb": 2048,
                "gpus": gpus,
                "mounts": [{"source": "shared/train", "target": "/data/train"}],
            },
            "agent": {"user": "researcher"},
            "verifier": {
                "environment_mode": "snapshot",
                "environment": {
                    "gpus": 0,
                    "mounts": [{"source": "shared/answers", "target": "/data/answers"}],
                },
            },
        },
        solve="#!/bin/sh\nset -eu\n"
        + (_GPU if gpus else "")
        + "test ! -e /data/answers/input\n"
        + 'grep " /data/train " /proc/self/mountinfo | grep " ro[, ]"\n'
        + 'cat /data/train/input > "$HOME/answer"\n',
        test="#!/bin/sh\nset -eu\ngrep -qx secret /data/answers/input\n"
        + 'grep " /data/answers " /proc/self/mountinfo | grep " ro[, ]"\n'
        + _VERIFY,
    )
    result = _run(config, task)
    allocation = result.segments[0].allocation
    assert allocation.provider == "kubernetes" and allocation.runtime == "runsc"
    assert (allocation.gpu is not None) == bool(gpus)


def test_a_full_disk_fails_a_write_and_the_episode_goes_on(cluster) -> None:
    """A Sandbox's disk is its ``storage_mb`` and the 64 MiB Orbit adds: ``df`` shows that
    free, a write past it fails with ENOSPC, and the agent frees room and finishes, as on a
    machine whose disk filled."""
    config, shared = cluster
    task = write_task(
        shared / "full-disk",
        name="orbit/kubernetes-full-disk",
        dockerfile=_IMAGE + 'VOLUME ["/home/researcher"]\n',
        config={
            "environment": {"cpus": 1, "memory_mb": 2048, "storage_mb": 1024},
            "agent": {"user": "researcher"},
            "verifier": {"environment_mode": "snapshot"},
        },
        solve="""#!/bin/sh
set -eu
cd "$HOME"
df -B1M --output=avail / | tail -n 1 > room
python3 - > filled <<'PYTHON'
import os
written = 0
try:
    with open("/tmp/root-fill", "wb") as root:
        for _ in range(16):
            root.write(os.urandom(32 << 20))
            written += 32
        root.flush()
        os.fsync(root.fileno())
    with open("fill", "wb") as file:
        while written < 2048:
            file.write(os.urandom(32 << 20))
            file.flush()
            os.fsync(file.fileno())
            written += 32
except OSError as error:
    # A full overlay also has no space to flush stdout to the verifier's evidence file.
    os.unlink("fill")
    os.unlink("/tmp/root-fill")
    print(written, error.errno)
PYTHON
echo solved > answer
""",
        test="""#!/bin/sh
set -eu
cd /home/researcher
room=$(cat room)
read -r written errno < filled
test "$errno" = 28
test "$room" -ge 1024 && test "$room" -le 1152
test "$written" -ge $((room - 64)) && test "$written" -le "$room"
"""
        + _VERIFY,
    )
    _run(config, task)


@pytest.mark.parametrize("cpus", [2, 4])
def test_a_sandbox_counts_its_own_cpus(cluster, cpus: int) -> None:
    """Each Sandbox counts its own CPUs under a quota or a pinned CPU set."""
    config, shared = cluster
    task = write_task(
        shared / f"cpus-{cpus}",
        name=f"orbit/kubernetes-cpus-{cpus}",
        dockerfile=_IMAGE,
        config={
            "environment": {"cpus": cpus, "memory_mb": 2048},
            "agent": {"user": "researcher"},
            "verifier": {"environment_mode": "snapshot"},
        },
        solve='#!/bin/sh\nset -eu\ncd "$HOME"\nnproc > nproc\n'
        "python3 -c 'import os; print(os.cpu_count())' > cpu_count\necho solved > answer\n",
        test=f'#!/bin/sh\nset -eu\ncd /home/researcher\ntest "$(cat nproc)" = {cpus}\n'
        f'test "$(cat cpu_count)" = {cpus}\n' + _VERIFY,
    )
    _run(config, task)


@pytest.mark.parametrize("mode", ["separate", "snapshot"])
def test_a_verifier_gets_its_own_worker_when_resources_change(cluster, mode):
    config, shared = cluster
    task = write_task(
        shared / "resize",
        name="orbit/kubernetes-resize",
        dockerfile=_IMAGE,
        config={
            "artifacts": ["/home/researcher/answer"],
            "environment": {"cpus": 2, "memory_mb": 2048},
            "agent": {"user": "researcher"},
            "verifier": {"environment_mode": mode, "environment": {"cpus": 3, "memory_mb": 3072}},
        },
        solve='#!/bin/sh\nset -eu\ntest "$(nproc)" = 2\necho solved > "$HOME/answer"\n',
        test='#!/bin/sh\nset -eu\ntest "$(nproc)" = 3\n' + _VERIFY,
    )
    result = _run(config, task)
    assert len(result.segments) == 1
    assert result.segments[0].allocation.memory_limited
