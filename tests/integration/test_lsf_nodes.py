"""From an LSF submit host, dispatch a parallel episode and restore every rank.

ORBIT_TEST_LSF_CONFIG names the site. ORBIT_TEST_BATCH_GPUS selects whole GPUs per
host in the solver (zero by default). The snapshot verifier is CPU-only on every host.
"""

from __future__ import annotations

import json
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
from orbit.run.providers.cluster.job import cache
from tests.integration.test_batch_episodes import _DEVICES
from tests.support import write_task

pytestmark = [pytest.mark.integration, pytest.mark.needs_lsf]


@pytest.fixture
def site(nodes: int) -> Iterator[tuple[Path, Path, int]]:
    if not (path := os.environ.get("ORBIT_TEST_LSF_CONFIG")):
        pytest.skip("set ORBIT_TEST_LSF_CONFIG on the LSF submit host")
    config_path = Path(path).resolve()
    config = load_run_config(run_path=config_path)
    lsf = config.sandbox.lsf
    assert config.sandbox.providers == ("lsf",) and lsf
    gpus = int(os.environ.get("ORBIT_TEST_BATCH_GPUS", "0"))
    assert gpus >= 0
    if not any(queue.max_nodes >= nodes and queue.max_gpus >= gpus for queue in lsf.partitions):
        pytest.skip(f"configure an LSF queue with {nodes} eligible execution hosts")
    with TemporaryDirectory(dir=cache(lsf), prefix="lsf-nodes-") as shared:
        yield config_path, Path(shared), gpus


@pytest.mark.parametrize("nodes", [2, 3])
def test_dispatched_episode_restores_each_execution_hosts_snapshot(site, nodes: int) -> None:
    config_path, shared, gpus = site
    task = write_task(
        shared / "task",
        name="orbit/lsf-nodes",
        config={
            "environment": {"nodes": nodes, "cpus": 2, "memory_mb": 2048, "gpus": gpus},
            "agent": {"user": "researcher"},
            "verifier": {
                "environment_mode": "snapshot",
                "environment": {"nodes": nodes, "gpus": 0},
            },
        },
        dockerfile=(
            'FROM python:3.12-slim-bookworm\nRUN useradd -m researcher\nCMD ["sleep", "infinity"]\n'
        ),
        solve="""#!/bin/sh
set -eu
cp "$(dirname "$0")/rank.sh" /shared/rank.sh
sh /shared/rank.sh
head -c 131072 /dev/urandom > "$HOME/input"
for peer in $(echo "$ORBIT_NODES" | tr ',' ' '); do
    if [ "$peer" != node0 ]; then
        ssh "$peer" sh /shared/rank.sh
        ssh "$peer" cat < "$HOME/input" | cmp "$HOME/input" -
    fi
done
""",
        test="""#!/bin/sh
set -eu
test "$(cat /home/researcher/rank)" = 0
test -s /home/researcher/input
for peer in $(echo "$ORBIT_NODES" | tr ',' ' '); do
    if [ "$peer" != node0 ]; then
        test "$(ssh "$peer" cat /home/researcher/rank)" = "${peer#node}"
        ssh "$peer" test ! -e /home/researcher/input
        ssh "$peer" 'test -z "$(ls /dev/nvidia[0-9]* 2>/dev/null)"'
    fi
done
exec "$ORBIT_VERIFY_PYTHON" - <<'PYTHON'
import os
from pathlib import Path
from orbit_verify import write
assert not list(Path("/dev").glob("nvidia[0-9]*"))
hosts = os.environ["ORBIT_NODES"].split(",")
files = [Path("/shared") / f"devices-{i}" for i in range(len(hosts))]
write({"reward": 1.0, "devices": [p.read_text().splitlines() for p in files]})
PYTHON
""",
    )
    (task / "solution" / "rank.sh").write_text(
        f"set -eu\nset -- {gpus}\n"
        + _DEVICES
        + 'echo "$ORBIT_NODE_RANK" > "$HOME/rank"\n'
        + 'if [ "$1" -gt 0 ]; then nvidia-smi --query-gpu=uuid --format=csv,noheader; fi'
        + ' > "/shared/devices-$ORBIT_NODE_RANK"\n'
    )
    runs = shared / "runs"
    outcome = subprocess.run(
        [
            sys.executable,
            "-m",
            "orbit.run.cli",
            "run",
            str(task),
            "--config",
            str(config_path),
            "--agent",
            "oracle",
            "--runs-dir",
            str(runs),
            "--run-id",
            "lsf-nodes",
            "--episode-retries",
            "0",
        ],
        cwd=shared,
        text=True,
        capture_output=True,
    )
    results = list((runs / "lsf-nodes").glob("*/result.json"))
    assert len(results) == 1, outcome.stdout + outcome.stderr
    result = ResultRecord.model_validate_json(results[0].read_text())
    assert result.status is Status.COMPLETED, result.failure
    assert outcome.returncode == 0, outcome.stderr
    assert result.rewards == {"reward": 1.0}
    assert {role for box in result.sandboxes for role in box.roles} == {"solver", "verifier"}
    assert all(box.outcome == "destroyed" for box in result.sandboxes)
    allocation = result.segments[0].allocation
    assert allocation.provider == "lsf" and allocation.runtime == "runsc"
    assert len(set(allocation.nodes)) == nodes
    devices = json.loads((results[0].parent / "verification.json").read_text())["devices"]
    assert [len(rank) for rank in devices] == [gpus] * nodes
    if gpus:
        observed = tuple(device for rank in devices for device in rank)
        assert len(set(observed)) == nodes * gpus
        assert allocation.gpu
        recorded = allocation.gpu.provider_addresses
        assert len(recorded) == nodes * gpus
        for rank, ids in enumerate(devices):
            assert set(ids) == set(recorded[rank * gpus : (rank + 1) * gpus])
    else:
        assert allocation.gpu is None
