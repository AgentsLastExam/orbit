"""The worker's PBS and LSF adapter: each Sandbox held to its share of the job."""

import os
from pathlib import Path

import pytest

from orbit.run.providers.cluster import delegated_worker as worker

pytestmark = pytest.mark.unit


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


def test_image_architecture(monkeypatch):
    monkeypatch.setattr(worker.platform, "machine", lambda: "aarch64")
    assert worker.native("arm64") == "linux/arm64"
    with pytest.raises(RuntimeError, match="native linux/amd64"):
        worker.native("x86_64")


def test_job_without_delegation_does_not_start_steps(tmp_path):
    (tmp_path / "cgroup.subtree_control").touch()
    (tmp_path / "cgroup.controllers").write_text("cpu pids")
    with pytest.raises(RuntimeError, match="unavailable controllers: memory"):
        worker.Allocation(tmp_path, []).open()
    assert not list(tmp_path.glob("orbit-*"))


def test_the_worker_holds_sandboxes_in_the_subtree_orbit_gave_it(tmp_path, monkeypatch):
    """Not in the cgroup it finds itself in, which is Orbit's own."""
    monkeypatch.setenv("PBS_JOBID", "5.server")
    opened = []
    monkeypatch.setattr(worker.Allocation, "open", lambda self: opened.append(self.group))
    worker.Delegated(
        {"workload_manager": "pbs", "job_variable": "PBS_JOBID", "gpus": 0, "cgroup": str(tmp_path)}
    ).open([])
    assert opened == [tmp_path]


@pytest.mark.parametrize(("seen", "pinned"), [(4, "0,1"), (64, "")])
def test_a_job_that_sees_more_cpus_than_it_holds_pins_none(tmp_path, monkeypatch, seen, pinned):
    """A delegated batch job may have an exclusive CPU set or a quota alone."""
    monkeypatch.setenv("PBS_JOBID", "orbit-1")
    monkeypatch.setattr(worker.os, "sched_getaffinity", lambda pid: set(range(seen)))
    monkeypatch.setattr(worker.Allocation, "open", lambda self: None)
    started = []
    monkeypatch.setattr(worker.subprocess, "Popen", lambda argv, env, **kw: started.append(env))
    context = worker.Delegated(
        {
            "workload_manager": "pbs",
            "job_variable": "PBS_JOBID",
            "gpus": 0,
            "cpus": 4,
            "cgroup": str(tmp_path),
        }
    )
    context.open([])
    request = {"nodes": ["pod"], "cpus": 2, "gpus": 0, "memory_mb": 512}
    context.allocation.launch("1", request, "worker.py", None)
    (env,) = started
    assert env["ORBIT_BATCH_CPUS"] == pinned
    step = Path(env["ORBIT_BATCH_STEP_CGROUP"])
    assert (step / "cpu.max").read_text() == "200000 100000"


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


def test_a_job_whose_cgroup_is_not_delegated_holds_sandboxes_in_its_own(tmp_path, monkeypatch):
    """Where Orbit could not split the job's cgroup: no cgroup is made or joined; each Sandbox
    is pinned to CPUs and GPUs of its own. An OOM in the job's group belongs to no Sandbox's
    record."""
    monkeypatch.setenv("PBS_JOBID", "5.server")
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    (tmp_path / "memory.events").write_text("oom 1\noom_kill 1\n")
    (tmp_path / "memory.max").write_text(str(4096 << 20))
    (tmp_path / "memory.swap.max").write_text("0")
    monkeypatch.setattr(worker, "process_cgroup", lambda pid="self": tmp_path)
    monkeypatch.setattr(worker.os, "sched_getaffinity", lambda pid: {0, 1, 2, 3})
    started = []

    class Started:
        def __init__(self, argv, env, **kwargs):
            started.append(env)

    monkeypatch.setattr(worker.subprocess, "Popen", Started)
    delegated = worker.Delegated(
        {"workload_manager": "pbs", "job_variable": "PBS_JOBID", "gpus": 2, "cpus": 4,
         "cgroup": None, "memory_mb": 4096}
    )  # fmt: skip
    delegated.open([{"id": "GPU-a"}, {"id": "GPU-b"}])
    allocation = delegated.allocation
    assert isinstance(allocation, worker.SharedAllocation) and allocation.group == tmp_path
    assert not list(tmp_path.glob("orbit-*"))
    request = {"nodes": [{}], "cpus": 2, "gpus": 1, "memory_mb": 1024}
    allocation.launch("1", request, "worker.py", None)
    allocation.launch("2", request, "worker.py", None)
    assert [(e["ORBIT_BATCH_CPUS"], e["ORBIT_BATCH_STEP_GPUS"]) for e in started] == [
        ("0,1", "GPU-a"),
        ("2,3", "GPU-b"),
    ]
    with pytest.raises(RuntimeError, match="lacks free CPUs or GPUs"):
        allocation.launch("3", request, "worker.py", None)
    (tmp_path / "memory.events").write_text("oom 3\noom_kill 3\n")
    box = tmp_path / "box"
    box.mkdir()
    allocation.end("1", box / "memory")
    assert not (box / "memory").exists()
    pinned = []
    monkeypatch.setattr(worker.os, "sched_setaffinity", lambda pid, cpus: pinned.append(cpus))
    monkeypatch.setenv("ORBIT_BATCH_STEP_CGROUP", str(tmp_path))
    monkeypatch.setenv("ORBIT_BATCH_CPUS", "2,3")
    assert delegated.join() == tmp_path and pinned == [{2, 3}]
    delegated.verify_process(1, tmp_path)
    with pytest.raises(RuntimeError, match="left the Sandbox resource cgroup"):
        delegated.verify_process(1, tmp_path / "elsewhere")


@pytest.mark.parametrize("deviceless", [True, False])
def test_a_pod_uses_its_verified_quota_without_pinning(tmp_path, monkeypatch, deviceless):
    monkeypatch.setenv("JOB", "pod-123")
    monkeypatch.setattr(worker, "process_cgroup", lambda: tmp_path)
    (tmp_path / "memory.max").write_text(str(4096 << 20))
    (tmp_path / "memory.swap.max").write_text("0")
    allowed = {2, 4, 5, 8, 10, 11}
    monkeypatch.setattr(worker.os, "sched_getaffinity", lambda pid: allowed)
    settings = dict(
        workload_manager="kubernetes", job_variable="JOB", gpus=0, cpus=4, memory_mb=4096
    )
    pod = worker.Delegated(dict(settings, deviceless=deviceless))
    for limit in ("max 100000", "200000 100000", "500000 100000"):
        (tmp_path / "cpu.max").write_text(limit)
        with pytest.raises(RuntimeError, match=r"cpu\.max"):
            pod.open([])
    (tmp_path / "cpu.max").write_text("200000 50000")
    pod.open([])
    assert isinstance(pod.allocation, worker.ContainerAllocation)
    assert not pod.allocation.pinned
    request = dict(nodes=["pod"], cpus=4, gpus=0, memory_mb=4096)
    with pytest.raises(RuntimeError, match="matching"):
        pod.allocation.launch("1", dict(request, cpus=2), "worker.py", None)
    events = tmp_path / "memory.events"
    events.write_text("oom_kill 3")
    monkeypatch.setattr(worker.subprocess, "Popen", lambda argv, **kwargs: kwargs["env"])
    for index in ("1", "2"):
        env = pod.allocation.launch(index, request, "worker.py", None)
        assert env["ORBIT_BATCH_CPUS"] == ""
        with pytest.raises(RuntimeError, match="dedicated"):
            pod.allocation.launch("3", request, "worker.py", None)
        events.write_text("oom_kill 4")
        pod.allocation.end(index, tmp_path / index)
    assert (tmp_path / "1").read_text().strip() == "oom_kill 1"
    assert (tmp_path / "2").read_text().strip() == "oom_kill 0"


def test_a_job_whose_cgroup_is_not_delegated_must_pin_and_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("PBS_JOBID", "5.server")
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    monkeypatch.setattr(worker, "process_cgroup", lambda: tmp_path)
    (tmp_path / "memory.max").write_text(str(4096 << 20))
    (tmp_path / "memory.swap.max").write_text("0")
    monkeypatch.setattr(worker.os, "sched_getaffinity", lambda pid: set(range(8)))
    delegated = worker.Delegated(
        {"workload_manager": "pbs", "job_variable": "PBS_JOBID", "gpus": 0, "cpus": 4,
         "cgroup": None, "memory_mb": 4096}
    )  # fmt: skip
    with pytest.raises(RuntimeError, match="sees only its own CPUs"):
        delegated.open([])


@pytest.mark.parametrize(
    ("job_limit", "parent_limit", "error"),
    [
        ("max", "max", "needs a memory limit there"),
        ("max", str(16384 << 20), "job granted 4096 MiB"),
        (str(4096 << 20), str(2048 << 20), "job granted 4096 MiB"),
    ],
)
def test_the_job_cgroup_holds_sandboxes_only_with_the_memory_it_was_granted(
    tmp_path, job_limit, parent_limit, error
):
    job = tmp_path / "jobs" / "123"
    job.mkdir(parents=True)
    (job / "memory.max").write_text(job_limit)
    (job.parent / "memory.max").write_text(parent_limit)
    with pytest.raises(RuntimeError, match=error):
        worker.job_memory_cgroup(job, 4096)


@pytest.mark.parametrize("swap_max", ["max", "1048576", None])
def test_the_job_cgroup_holds_sandboxes_only_without_swap(tmp_path, monkeypatch, swap_max):
    job = tmp_path / "5.server"
    task = job / "task"
    task.mkdir(parents=True)
    (task / "memory.max").write_text("max")
    (job / "memory.max").write_text(str(4096 << 20))
    if swap_max is not None:
        (job / "memory.swap.max").write_text(swap_max)
    monkeypatch.setattr(worker, "host_has_swap", lambda: False)
    assert worker.job_memory_cgroup(task, 4096) == job
    monkeypatch.setattr(worker, "host_has_swap", lambda: True)
    with pytest.raises(RuntimeError, match=r"memory\.swap\.max = 0"):
        worker.job_memory_cgroup(task, 4096)
    (job / "memory.swap.max").write_text("0")
    assert worker.job_memory_cgroup(task, 4096) == job
