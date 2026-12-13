"""Harbor's task.toml fields, end to end in Docker Sandboxes."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from orbit.core.config import RunConfig
from orbit.core.lock import TaskSource
from orbit.core.verdict import Status
from orbit.run.episode import run_episode
from orbit.run.harnesses.builtin import OracleHarness
from orbit.run.protocol.episode_protocol import EpisodeProtocol
from orbit.run.provenance import ProvenanceInputs, agent_provenance, gateway_provenance
from orbit.run.providers.docker import DockerProvider
from orbit.run.tasksets.manifest import load_tasks
from tests.support import CONTAINER_BASE, provider_registry, write_task

pytestmark = [pytest.mark.integration, pytest.mark.needs_docker]

WORK = "/home/user/work"
DOCKERFILE = f"FROM {CONTAINER_BASE}\nRUN install -d -o user -g user {WORK}\n"
#: A Harbor verifier: absolute paths, the working directory it was given, and reward.txt.
HARBOR_TEST = f"""#!/usr/bin/env bash
set -eu
if [ "$(id -un)" = user ] && [ "$PWD" = {WORK} ] && [ "$(cat out.txt)" = done ]; then
  echo 1 > /logs/verifier/reward.txt
else
  echo "as $(id -un) in $PWD" >&2
  echo 0 > /logs/verifier/reward.txt
fi
"""


async def _execute(task: Path, run_dir: Path):  # type: ignore[no-untyped-def]
    settings = RunConfig()
    return await run_episode(
        load_tasks(task)[0],
        EpisodeProtocol(OracleHarness()),
        provider_registry(DockerProvider()),
        run_dir=run_dir,
        collect_artifacts=True,
        provenance=ProvenanceInputs(
            source=TaskSource(kind="local", path=str(task)),
            agent=agent_provenance(OracleHarness(), "none"),
            gateway=gateway_provenance(settings),
            config_hash=settings.config_hash,
        ),
    )


def _harbor_task(root: Path, healthcheck: str) -> Path:
    task = write_task(
        root,
        config={
            "environment": {
                "workdir": WORK,
                "healthcheck": {"command": healthcheck, "interval_sec": 0, "retries": 2},
            },
            "verifier": {"user": "user"},
            "artifacts": [{"source": f"{WORK}/out.txt", "destination": "kept/out.txt"}],
        },
        dockerfile=DOCKERFILE,
        test=HARBOR_TEST,
        solve=f"#!/usr/bin/env bash\nset -eu\necho done > {WORK}/out.txt\n",
    )
    setup = task / "environment/setup/setup.sh"
    setup.parent.mkdir(parents=True)
    setup.write_text(f"#!/usr/bin/env bash\nset -eu\ntouch {WORK}/ready\n")
    return task


@pytest.mark.asyncio
async def test_a_harbor_task_runs_with_its_workdir_user_healthcheck_and_reward_txt(
    tmp_path: Path,
) -> None:
    task = _harbor_task(tmp_path / "harbor", healthcheck=f"test -f {WORK}/ready")
    result = await _execute(task, tmp_path / "runs")
    assert result.verdict.status is Status.COMPLETED, result.verdict.failure
    assert result.verdict.rewards == {"reward": 1.0}
    assert (result.run_dir / "artifacts/kept/out.txt").read_text() == "done\n"


#: A Task as Harbor writes it: no format and no name, an image of no exact version without the
#: account Orbit's own Tasks use, a working directory only root can write, and debian's command,
#: ``bash``, which exits at once without a terminal: Harbor replaces it, and so does Orbit.
HARBOR_DOCKERFILE = "FROM debian\nWORKDIR /app\n"
HARBOR_SOLVE = """#!/usr/bin/env bash
set -eu
id -u > /app/out.txt
sudo -n true && echo elevated >> /app/out.txt
"""
HARBOR_VERIFY = """#!/usr/bin/env bash
set -eu
if [ "$(cat /app/out.txt)" = "$(printf '0\\nelevated')" ]; then
  echo 1 > /logs/verifier/reward.txt
else
  echo 0 > /logs/verifier/reward.txt
fi
"""


def _buildx_reports_base_materials() -> bool:
    """Whether Buildx writes a build's provenance, and with it the base the build read, into
    its metadata file, as it does from 0.14."""
    fields = subprocess.run(
        ["docker", "buildx", "version"], capture_output=True, text=True, check=False
    ).stdout.split()
    version = re.match(r"v?(\d+)\.(\d+)", fields[1]) if len(fields) > 1 else None
    return version is not None and (int(version[1]), int(version[2])) >= (0, 14)


@pytest.mark.asyncio
async def test_a_harbor_task_runs_as_it_is_as_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A Task that names none is named by its repository; keep this one outside any, wherever
    # pytest puts its temporary directories.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    task = write_task(
        tmp_path / "hello-harbor",
        config={"schema_version": None, "task": None, "agent": {"user": None}},
        dockerfile=HARBOR_DOCKERFILE,
        test=HARBOR_VERIFY,
        solve=HARBOR_SOLVE,
    )
    result = await _execute(task, tmp_path / "runs")
    assert result.verdict.status is Status.COMPLETED, result.verdict.failure
    assert result.verdict.rewards == {"reward": 1.0}
    lock = result.lock
    assert lock is not None and lock.sandbox is not None
    assert (lock.task.name, lock.task.harbor) == ("local/hello-harbor", True)
    assert len(lock.task.warnings) == 3
    assert (lock.sandbox.user, lock.sandbox.sudo) == ("root", True)
    # The base the build got for its moving FROM, by digest, where Buildx reports it.
    if _buildx_reports_base_materials():
        assert any(
            item.startswith("pkg:docker/debian@latest") for item in lock.image.base_materials
        )


@pytest.mark.asyncio
async def test_a_service_that_never_becomes_healthy_is_the_task_s_error(tmp_path: Path) -> None:
    task = _harbor_task(tmp_path / "unhealthy", healthcheck=f"test -f {WORK}/never")
    result = await _execute(task, tmp_path / "runs")
    assert result.verdict.status is Status.TASK_ERROR
    assert result.verdict.failure is not None
    assert "healthcheck failed after 2 consecutive retries" in str(result.verdict.failure)


#: A service setup starts, whose state lives only while the Sandbox runs.
COLLECT_SETUP = """#!/usr/bin/env bash
set -eu
nohup sh -c 'echo $$ > /tmp/service.pid; exec sleep 600' >/dev/null 2>&1 &
"""
#: A verifier of its own Sandbox, which receives only what the collect hooks wrote.
COLLECT_TEST = f"""#!/usr/bin/env bash
set -eu
if [ "$(cat /tmp/collected.txt)" = "$(printf 'done\\nroot\\n{WORK}')" ] &&
   [ "$(cat /tmp/service.txt)" = "$(printf 'running\\nuser')" ]; then
  echo 1 > /logs/verifier/reward.txt
else
  cat /tmp/collected.txt /tmp/service.txt >&2 || true
  echo 0 > /logs/verifier/reward.txt
fi
"""


@pytest.mark.asyncio
async def test_collect_hooks_hand_runtime_state_to_a_separate_verifier(tmp_path: Path) -> None:
    """They run after the agent, where it starts, as the account each names, while setup's
    service still runs; one that fails is logged and the next one runs."""
    task = write_task(
        tmp_path / "collect",
        config={
            "environment": {"workdir": WORK},
            "verifier": {
                "environment_mode": "separate",
                "collect": [
                    {"command": "exit 7"},
                    {"command": "{ cat out.txt; id -un; pwd; } > /tmp/collected.txt"},
                    {
                        "command": 'test -d "/proc/$(cat /tmp/service.pid)" '
                        "&& { echo running; id -un; } > /tmp/service.txt",
                        "timeout_sec": 30,
                        "user": "user",
                    },
                ],
            },
            "artifacts": ["/tmp/collected.txt", "/tmp/service.txt"],
        },
        dockerfile=DOCKERFILE,
        test=COLLECT_TEST,
        solve="#!/usr/bin/env bash\nset -eu\necho done > out.txt\n",
    )
    setup = task / "environment/setup/setup.sh"
    setup.parent.mkdir(parents=True)
    setup.write_text(COLLECT_SETUP)
    result = await _execute(task, tmp_path / "runs")
    assert result.verdict.status is Status.COMPLETED, result.verdict.failure
    assert result.verdict.rewards == {"reward": 1.0}
    finished = [
        line
        for line in (result.run_dir / "trace.execution.jsonl").read_text().splitlines()
        if '"task-collect"' in line and '"command_finished"' in line
    ]
    assert [('"exit_code":7' in line) for line in finished] == [True, False, False]


APP = "/srv/app"
#: A converted Harbor image: its WORKDIR is where its agent works, and task.toml names none.
WORKDIR_DOCKERFILE = f"FROM {CONTAINER_BASE}\nRUN install -d -o user -g user {APP}\nWORKDIR {APP}\n"
#: Both scripts address the agent's work relatively and find their own files in their stage.
WORKDIR_SOLVE = """#!/usr/bin/env bash
set -eu
cp "$ORBIT_STAGE_DIR/answer.txt" out.txt
"""
WORKDIR_TEST = f"""#!/usr/bin/env bash
set -eu
if [ "$PWD" = {APP} ] && [ "$(cat out.txt)" = "$(cat "$ORBIT_STAGE_DIR/expected.txt")" ] &&
   [ "$ORBIT_STAGE_DIR" = /opt/orbit/tests ]; then
  echo 1 > /logs/verifier/reward.txt
else
  echo "in $PWD with $ORBIT_STAGE_DIR" >&2
  echo 0 > /logs/verifier/reward.txt
fi
"""


@pytest.mark.asyncio
async def test_the_oracle_and_tests_run_in_the_image_s_workdir(tmp_path: Path) -> None:
    """Without a directory in task.toml the agent starts in its image's WORKDIR, and the
    oracle, the verifier and relative artifacts with it."""
    task = write_task(
        tmp_path / "workdir",
        config={"artifacts": [{"source": "out.txt", "destination": "kept/out.txt"}]},
        dockerfile=WORKDIR_DOCKERFILE,
        test=WORKDIR_TEST,
        solve=WORKDIR_SOLVE,
    )
    (task / "solution/answer.txt").write_text("done\n")
    (task / "tests/expected.txt").write_text("done\n")
    result = await _execute(task, tmp_path / "runs")
    assert result.verdict.status is Status.COMPLETED, result.verdict.failure
    assert result.verdict.rewards == {"reward": 1.0}
    assert (result.run_dir / "artifacts/kept/out.txt").read_text() == "done\n"
