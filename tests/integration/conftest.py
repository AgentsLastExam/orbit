"""Shared self-contained Task fixture for Docker integration tests."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import textwrap
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from orbit.run.providers.docker import DockerProvider
from tests.support import CONTAINER_BASE, merged_config, write_task

IMAGE = CONTAINER_BASE

VERIFY_DEFAULT = textwrap.dedent("""
    #!/usr/bin/env bash
    set -euo pipefail
    exec python3 "$ORBIT_STAGE_DIR/verify.py"
""").strip()

VERIFY_CHECK = (
    "from orbit_verify import checks, write\n"
    "check = checks.text_equals('/home/user/output/result.txt', 'hello world')\n"
    "write({'reward': check['score'], 'content': check})\n"
)


HELLO_DOCKERFILE = (
    f"FROM {IMAGE}\n"
    "RUN mkdir -p /home/user/input /home/user/output \\\n"
    " && printf 'world' > /home/user/input/word.txt \\\n"
    " && chown -R user:user /home/user/input /home/user/output\n"
)

#: ``HELLO_DOCKERFILE`` for a Linux VM Task: its ``environment/build.sh`` on the VM base.
HELLO_BUILD = (
    "set -euo pipefail\n"
    'mkdir -p "$ORBIT_HOME/input" "$ORBIT_HOME/output"\n'
    "printf 'world' > \"$ORBIT_HOME/input/word.txt\"\n"
    'chown -R user:user "$ORBIT_HOME/input" "$ORBIT_HOME/output"\n'
)

HELLO_SOLVE = (
    "#!/usr/bin/env bash\nset -euo pipefail\n"
    "word=$(cat /home/user/input/word.txt)\n"
    "printf 'hello %s' \"$word\" > /home/user/output/result.txt\n"
)


def _write_repo(
    root: Path,
    *,
    with_solution: bool = True,
    test_body: str | None = None,
    config: Mapping[str, Any] | None = None,
    asset_roots: tuple[str, ...] = (),
    dockerfile: str | None = HELLO_DOCKERFILE,
    build_script: str | None = None,
) -> Path:
    """Create one complete Task, ``agentslastexam/hello``, below ``root/tasks/hello``.

    ``build_script`` is ``environment/build.sh``, which builds a Linux VM on
    ``[environment].image``.
    """
    task = write_task(
        root / "tasks" / "hello",
        name="agentslastexam/hello",
        config=merged_config({"artifacts": ["/home/user/output"]}, config),
        dockerfile=dockerfile,
        instruction=(
            "Write hello followed by the word in /home/user/input/word.txt "
            "into /home/user/output/result.txt\n"
        ),
        test=test_body or VERIFY_DEFAULT,
        solve=HELLO_SOLVE if with_solution else None,
    )
    (task / "tests" / "verify.py").write_text(VERIFY_CHECK + "\n")
    if build_script is not None:
        (task / "environment").mkdir(exist_ok=True)
        (task / "environment" / "build.sh").write_text(build_script)
    for relative in asset_roots:
        assets = task / relative
        assets.mkdir(parents=True, exist_ok=True)
        (assets / "fixture.txt").write_text(relative)
    return task


@pytest.fixture
def write_repo() -> Callable[..., Path]:
    return _write_repo


@pytest.fixture
def isolated_orbit_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cache = tmp_path / "orbit-cache"
    monkeypatch.setenv("ORBIT_CACHE_DIR", str(cache))
    return cache


@pytest.fixture
def docker_buildx() -> None:
    if shutil.which("docker") is None:
        pytest.skip("docker is unavailable")
    for command in (("docker", "info"), ("docker", "buildx", "version")):
        if subprocess.run(command, capture_output=True, check=False).returncode != 0:
            pytest.skip(f"{' '.join(command)} is unavailable")


@pytest.fixture
def kvm_host() -> None:
    if not Path("/dev/kvm").exists() or not os.access("/dev/kvm", os.R_OK | os.W_OK):
        pytest.skip("/dev/kvm is unavailable")
    if shutil.which("qemu-img") is None:
        pytest.skip("qemu-img is unavailable")


@pytest.fixture(autouse=True)
def destroy_kept_sandboxes(tmp_path: Path) -> Iterator[None]:
    """Destroy the Sandboxes and Docker snapshots a test's episodes kept and it left behind,
    containers and VMs alike. An episode keeps them unless its Run destroys them, and keeps
    one a verifier stage failed in whatever its retention, as many of these tests make one
    fail. A VM's snapshot lives below ``tmp_path`` and goes with it."""
    yield
    handles: set[str] = set()
    for path in tmp_path.rglob("result.json"):
        try:
            sandboxes = json.loads(path.read_text()).get("sandboxes") or ()
        except (OSError, ValueError, AttributeError):
            continue
        handles.update(
            str(item["handle"])
            for item in sandboxes
            if isinstance(item, dict) and item.get("handle")
        )
    if handles:
        asyncio.run(_destroy_kept(handles))


async def _destroy_kept(handles: set[str]) -> None:
    from orbit.run.providers.firecracker import FirecrackerProvider
    from orbit.run.providers.qemu import QemuProvider

    for name, make in (
        ("docker", DockerProvider),
        ("qemu", QemuProvider),
        ("firecracker", FirecrackerProvider),
    ):
        mine = {handle for handle in handles if handle.startswith(f"{name}:")}
        if not mine:
            continue
        provider = make()
        listed = {str(item["handle"]) for item in await provider.list_retained()}
        # A snapshot goes last: a Sandbox booted from it still uses its layers.
        for handle in sorted(mine & listed, key=lambda item: ":snapshot:" in item):
            await provider.destroy_retained(handle)
