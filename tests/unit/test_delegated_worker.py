"""The worker's PBS and LSF adapter: each Sandbox held to its share of the job."""

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from orbit.run.providers.cluster import delegated_worker as worker

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_rank_cause_explains_lost_guest_unless_the_kernel_recorded_an_oom(tmp_path):
    from orbit.core.errors import GuestUnreachableError, MemoryExhaustedError
    from orbit.run.providers.cluster.job import JobTransport

    async def settled(_seconds):
        pass

    async def state(_step):
        return ""

    job = SimpleNamespace(
        id="42",
        directory=tmp_path,
        workload_manager="LSF",
        job_label="LSF job 42",
        step_accounting_state=state,
    )
    watcher = SimpleNamespace(settled=settled, oom_killed=lambda: "")
    box = tmp_path / "sandboxes" / "2"
    for rank in range(2):
        own = box / "nodes" / str(rank)
        own.mkdir(parents=True)
        (own / "memory").write_text("oom_kill 0\n")
    (box / "error").write_text('"rank 1 on n1: allocation worker received SIGTERM"')
    (tmp_path / "error").write_text('"a worker ended"')
    transport = JobTransport(
        [], SimpleNamespace(job=job, index="2"), SimpleNamespace(step="2"), [watcher, watcher]
    )
    lost = GuestUnreachableError("container has already been removed")
    assert (
        str(await transport.explain(lost))
        == "LSF job 42: rank 1 on n1: allocation worker received SIGTERM"
    )
    (box / "nodes" / "1" / "memory").write_text("oom_kill 1\n")
    assert isinstance(await transport.explain(lost), MemoryExhaustedError)


@pytest.mark.parametrize("retry_fails", [True, False])
def test_lost_peer_releases_its_private_store_after_a_stale_exec_session(
    tmp_path, monkeypatch, retry_fails
):
    from orbit.run.providers.cluster import worker as runtime

    monkeypatch.chdir(tmp_path)
    cleanup = []
    allocation = SimpleNamespace(drain_clients=lambda: cleanup.append("drain"))
    monkeypatch.setattr(
        runtime, "delegated", SimpleNamespace(rank=1, nodes=["n0", "n1"], allocation=allocation)
    )
    monkeypatch.setattr(runtime, "this_node", lambda: "n1")
    private = str(tmp_path / "orbit-lsf-private")
    (Path(private) / "root").mkdir(parents=True)
    command = ["podman", "--root", str(Path(private) / "root")]
    attempts = []

    def remove(argv, check=False):
        assert cleanup == ["drain"]
        assert argv == [*command, "rm", "-a", "-f", "-v", "-t", "1"]
        attempts.append(check)
        if check and retry_fails:
            raise subprocess.CalledProcessError(125, argv)
        return SimpleNamespace(returncode=0 if check else 125)

    released = []
    monkeypatch.setattr(subprocess, "run", remove)
    monkeypatch.setattr(runtime, "release", lambda argv, path: released.append((argv, path)))
    if retry_fails:
        with pytest.raises(subprocess.CalledProcessError):
            runtime.clean(command, private)
        assert "125" in (tmp_path / "cleanup-n1").read_text()
    else:
        runtime.clean(command, private)
        assert not (tmp_path / "cleanup-n1").exists()
    assert attempts == [False, True]
    assert released == [(command, private)]


def test_store_command_cannot_reopen_a_released_rank_store(tmp_path, monkeypatch):
    from orbit.run.providers.cluster import worker as runtime

    closed_leaf = tmp_path / "closed"
    store = tmp_path / "private"
    monkeypatch.setattr(runtime, "delegated", SimpleNamespace(nodes=["n0", "n1"]))
    monkeypatch.setattr(
        runtime, "node_store", lambda: {"directory": str(store), "client_cgroup": str(closed_leaf)}
    )
    monkeypatch.setattr(sys, "argv", ["worker.py", "exec", "1", "true"])
    with pytest.raises(FileNotFoundError) as caught:
        runtime.main()
    assert Path(caught.value.filename) == closed_leaf / "cgroup.procs"
    assert not store.exists()


def test_job_device_visibility(monkeypatch):
    cards = [{"id": "GPU-one"}, {"id": "GPU-two"}]
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    with pytest.raises(RuntimeError, match="NVML lists 2"):
        worker.allocated(cards, 1)
    assert worker.allocated(cards, 2) == cards
    assert worker.allocated(cards, 0) == []
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "GPU-two")
    assert worker.allocated(cards, 1) == [cards[1]]
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "1")
    monkeypatch.setattr(worker, "cuda_uuids", lambda: ["GPU-two"])
    assert worker.allocated(cards, 1) == [cards[1]]
    for mask in ("", "-1", "MIG-partition", "GPU-missing"):
        monkeypatch.setenv("CUDA_VISIBLE_DEVICES", mask)
        with pytest.raises(RuntimeError, match="whole GPU UUIDs"):
            worker.allocated([cards[0]], 1)


def test_image_architecture_and_layer_ownership(monkeypatch):
    monkeypatch.setattr(worker.platform, "machine", lambda: "aarch64")
    assert worker.native("arm64") == "linux/arm64"
    with pytest.raises(RuntimeError, match="native linux/amd64"):
        worker.native("x86_64")
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: "0 1000 1\n")
    with pytest.raises(RuntimeError, match="subordinate UID"):
        worker.subids(["podman"])


def test_job_without_delegation_does_not_start_steps(tmp_path):
    (tmp_path / "cgroup.subtree_control").touch()
    (tmp_path / "cgroup.controllers").write_text("cpu pids")
    with pytest.raises(RuntimeError, match="unavailable controllers: memory"):
        worker.Allocation(tmp_path, []).open()
    assert not list(tmp_path.glob("orbit-*"))


def test_the_worker_holds_sandboxes_in_the_subtree_orbit_gave_it(tmp_path, monkeypatch):
    """Never in the cgroup it finds itself in, which is Orbit's own."""
    monkeypatch.setenv("PBS_JOBID", "5.server")
    opened = []
    monkeypatch.setattr(worker.Allocation, "open", lambda self: opened.append(self.group))
    with pytest.raises(RuntimeError, match="no cgroup"):
        worker.Delegated({"workload_manager": "pbs", "job_variable": "PBS_JOBID", "gpus": 0}).open(
            []
        )
    worker.Delegated(
        {"workload_manager": "pbs", "job_variable": "PBS_JOBID", "gpus": 0, "cgroup": str(tmp_path)}
    ).open([])
    assert opened == [tmp_path]


def test_worker_keeps_only_assigned_gpu_ids(monkeypatch):
    monkeypatch.setenv("LSB_JOBID", "100")
    monkeypatch.setenv("ORBIT_BATCH_STEP_GPUS", "GPU-b")
    context = worker.Delegated({"workload_manager": "lsf", "job_variable": "LSB_JOBID", "gpus": 2})
    assert context.devices([{"id": "GPU-a"}, {"id": "GPU-b"}]) == [{"id": "GPU-b"}]


def test_killed_jobs_store_is_reclaimed_after_its_lock_drops(tmp_path, monkeypatch):
    monkeypatch.setenv("PBS_JOBID", "43.flow")
    context = worker.Delegated({"workload_manager": "pbs", "job_variable": "PBS_JOBID", "gpus": 0})
    store = tmp_path / "orbit-pbs-random"
    store.mkdir()
    context.claim(store / "job")
    os.utime(store, (10, 10))
    assert context.abandoned(tmp_path) == []
    context.store_owner.close()
    assert context.abandoned(tmp_path) == [store]


def test_compute_node_defaults_cannot_inject_scheduler_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("PBS_JOBID", "4.pbs")
    monkeypatch.setenv("CONTAINERS_CONF_OVERRIDE", "/site/containers.conf")
    monkeypatch.delenv("ORBIT_BATCH_SITE_CONTAINERS_CONF", raising=False)
    context = worker.Delegated({"workload_manager": "pbs", "job_variable": "PBS_JOBID", "gpus": 0})
    context.claim(tmp_path / "job")
    try:
        assert context.podman_argv(str(tmp_path)) == ["podman", "--module", "/site/containers.conf"]
        path = Path(os.environ["CONTAINERS_CONF_OVERRIDE"])
        assert path.read_text().splitlines() == [
            "[containers]",
            "env=[{append=false}]",
            "env_host=false",
            "http_proxy=false",
        ]
    finally:
        context.store_owner.close()


def test_lsf_driver_override_requires_exact_upstream_abi_pair(monkeypatch):
    from orbit.run.providers.cluster import worker as runtime

    monkeypatch.setattr(runtime, "this_node", lambda: "worker-b")
    assert runtime.nvproxy_abi("570.211.01", ["570.195.03"], lsf=True) == "570.195.03"
    assert runtime.nvproxy_abi("570.211.01", ["570.211.01", "570.195.03"], lsf=True) is None
    for driver, supported, lsf in (
        ("570.211.01", ["570.195.03"], False),
        ("570.211.02", ["570.195.03"], True),
        ("570.211.01", ["570.195.04"], True),
    ):
        with pytest.raises(RuntimeError, match=f"{driver} of worker-b is unsupported"):
            runtime.nvproxy_abi(driver, supported, lsf=lsf)
