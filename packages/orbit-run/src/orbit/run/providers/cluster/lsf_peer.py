"""Run one worker in the delegated cgroup LSF gave its blaunch task on a peer host."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

from orbit.core.errors import ProviderStartError
from orbit.run.providers.cluster.delegated import (
    ENGINE_CGROUP,
    SANDBOXES_CGROUP,
    delegate,
    own_cgroup,
)
from orbit.run.providers.cluster.delegated_worker import local_node
from orbit.run.providers.cluster.job import read, without_credentials, write


def peer(directory: Path) -> int:
    """The one blaunch task on a secondary host. The site's cgroup for this task is
    discovered here, never inferred from the first execution host's path."""
    os.chdir(directory)
    settings = json.loads(read(Path("delegated.json")))
    node = local_node(settings["nodes"], socket.gethostname())
    if os.environ.get("LSB_JOBID") != settings["job"]:
        raise ProviderStartError(f"blaunch on {node} is outside LSF job {settings['job']}")
    if node == settings["nodes"][0]:
        raise ProviderStartError(f"blaunch for a peer landed on the first host {node}")
    heartbeat = directory / f"heartbeat-{node}"
    write(heartbeat, str(time.monotonic_ns()).encode())
    original = own_cgroup()
    parent = original.parent if original.name == ENGINE_CGROUP else original
    engine, sandboxes = parent / ENGINE_CGROUP, parent / SANDBOXES_CGROUP
    had_engine, had_sandboxes = engine.exists(), sandboxes.exists()
    controllers = parent / "cgroup.subtree_control"
    before = set(controllers.read_text().split())
    code = None
    cleanup_error = ""
    try:
        group = delegate(original, os.getpid())
        env = {**without_credentials(), "ORBIT_LSF_PEER_CGROUP": str(group)}
        with subprocess.Popen([sys.executable, "-I", "worker.py", "supervise"], env=env) as worker:
            while True:
                try:
                    code = worker.wait(timeout=5)
                    return code
                except subprocess.TimeoutExpired:
                    write(heartbeat, str(time.monotonic_ns()).encode())
    finally:
        # Reverse only our changes. An allocation in the same job can then launch a
        # fresh blaunch into the original leaf. Preserve the worker's failure if both fail.
        try:
            if not had_sandboxes and sandboxes.exists():
                sandboxes.rmdir()
            added = set(controllers.read_text().split()) - before
            if added:
                controllers.write_text(" ".join("-" + name for name in sorted(added)))
            if original == parent and own_cgroup() == engine:
                (parent / "cgroup.procs").write_text(str(os.getpid()))
            if not had_engine and engine.exists():
                engine.rmdir()
        except OSError as exc:
            cleanup_error = f"could not restore {parent}: {exc}"
            if code == 0:
                raise
            print(f"LSF peer {node}: {cleanup_error}", file=sys.stderr)
        finally:
            errors = [read(directory / f"cleanup-{node}"), cleanup_error]
            if code != 0:
                errors.append(f"worker status {code}")
            write(
                directory / f"closed-{node}", json.dumps("; ".join(filter(None, errors))).encode()
            )
            write(heartbeat, f"ended (worker status {code})".encode())


if __name__ == "__main__":
    sys.exit(peer(Path(sys.argv[1])))
