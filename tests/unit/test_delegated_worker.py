"""The worker's PBS and LSF adapter: each Sandbox held to its share of the job."""

import os
import subprocess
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


@pytest.mark.parametrize(("seen", "pinned"), [(4, "0,1"), (64, "")])
def test_a_job_that_sees_more_cpus_than_it_holds_pins_none(tmp_path, monkeypatch, seen, pinned):
    """A Pod without Kubernetes' static CPU manager sees every CPU of its node: its
    Sandboxes are held by their CPU quota alone, never pinned to the node's first CPUs."""
    monkeypatch.setenv("ORBIT_KUBERNETES_JOB", "orbit-1")
    monkeypatch.setattr(worker.os, "sched_getaffinity", lambda pid: set(range(seen)))
    monkeypatch.setattr(worker.Allocation, "open", lambda self: None)
    started = []
    monkeypatch.setattr(worker.subprocess, "Popen", lambda argv, env, **kw: started.append(env))
    context = worker.Delegated(
        {
            "workload_manager": "kubernetes",
            "job_variable": "ORBIT_KUBERNETES_JOB",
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


def test_a_job_whose_cgroup_is_not_delegated_holds_sandboxes_in_its_own(tmp_path, monkeypatch):
    """``sandbox_cgroups = "job"``: no cgroup is made or joined; each Sandbox is pinned to CPUs
    and GPUs of its own. An OOM in their shared group belongs to neither Sandbox's record."""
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
         "sandbox_cgroups": "job", "memory_mb": 4096}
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


def test_a_job_whose_cgroup_is_not_delegated_must_pin_and_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("PBS_JOBID", "5.server")
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    monkeypatch.setattr(worker, "process_cgroup", lambda: tmp_path)
    (tmp_path / "memory.max").write_text(str(4096 << 20))
    (tmp_path / "memory.swap.max").write_text("0")
    monkeypatch.setattr(worker.os, "sched_getaffinity", lambda pid: set(range(8)))
    delegated = worker.Delegated(
        {"workload_manager": "pbs", "job_variable": "PBS_JOBID", "gpus": 0, "cpus": 4,
         "sandbox_cgroups": "job", "memory_mb": 4096}
    )  # fmt: skip
    with pytest.raises(RuntimeError, match="sees only its own CPUs"):
        delegated.open([])


@pytest.mark.parametrize(
    ("job_limit", "parent_limit", "error"),
    [
        ("max", "max", "needs a cgroup memory limit"),
        ("max", str(16384 << 20), "job granted 4096 MiB"),
        (str(4096 << 20), str(2048 << 20), "job granted 4096 MiB"),
    ],
)
def test_job_mode_checks_the_effective_memory_against_its_grant(
    tmp_path, job_limit, parent_limit, error
):
    job = tmp_path / "jobs" / "123"
    job.mkdir(parents=True)
    (job / "memory.max").write_text(job_limit)
    (job.parent / "memory.max").write_text(parent_limit)
    with pytest.raises(RuntimeError, match=error):
        worker.job_memory_cgroup(job, 4096, "lsf", "123")


@pytest.mark.parametrize("swap_max", ["max", "1048576", None])
def test_job_mode_accepts_no_swap_on_the_job_or_the_node(tmp_path, monkeypatch, swap_max):
    job = tmp_path / "5.server"
    task = job / "task"
    task.mkdir(parents=True)
    (task / "memory.max").write_text("max")
    (job / "memory.max").write_text(str(4096 << 20))
    if swap_max is not None:
        (job / "memory.swap.max").write_text(swap_max)
    monkeypatch.setattr(worker, "host_has_swap", lambda: False)
    assert worker.job_memory_cgroup(task, 4096, "pbs", "5.server") == job
    monkeypatch.setattr(worker, "host_has_swap", lambda: True)
    with pytest.raises(RuntimeError, match=r"memory\.swap\.max = 0"):
        worker.job_memory_cgroup(task, 4096, "pbs", "5.server")
    (job / "memory.swap.max").write_text("0")
    assert worker.job_memory_cgroup(task, 4096, "pbs", "5.server") == job


@pytest.mark.parametrize(
    ("manager", "job_id", "index", "group_name", "belongs"),
    [
        ("pbs", "5.server", "0", "account.slice", False),
        ("pbs", "5.server", "0", "15.server", False),
        ("pbs", "5[2].server", "0", r"pbspro-5\x5b2\x5d.server.slice", True),
        ("lsf", "5", "0", "job.5.831.17290", True),
        ("lsf", "5", "0", "5", False),
        ("lsf", "5", "2", "job.5.831.17290", False),
        ("lsf", "5", "2", "5[2]", True),
    ],
)
def test_a_shared_ancestor_with_the_same_cap_does_not_substitute_for_the_job(
    tmp_path, monkeypatch, manager, job_id, index, group_name, belongs
):
    group = tmp_path / group_name
    entry = group / "batch-task"
    entry.mkdir(parents=True)
    (entry / "memory.max").write_text("max")
    (group / "memory.max").write_text(str(4096 << 20))
    (group / "memory.swap.max").write_text("0")
    variable = "LSB_JOBID" if manager == "lsf" else "PBS_JOBID"
    monkeypatch.setenv(variable, job_id)
    monkeypatch.setenv("LSB_JOBINDEX", index)
    monkeypatch.setattr(worker, "process_cgroup", lambda: entry)
    delegated = worker.Delegated(
        dict(workload_manager=manager, job_variable=variable, gpus=0, memory_mb=4096,
             sandbox_cgroups="job")
    )  # fmt: skip
    if belongs:
        delegated.open([])
        assert delegated.allocation.group == group
    else:
        with pytest.raises(RuntimeError, match="cannot identify"):
            delegated.open([])


def test_the_stand_in_runs_in_place_of_podman(tmp_path, monkeypatch):
    monkeypatch.setenv("PBS_JOBID", "5.server")
    delegated = worker.Delegated(
        {"workload_manager": "pbs", "job_variable": "PBS_JOBID", "gpus": 0, "podman_stand_in": True}
    )
    argv = delegated.podman_argv(str(tmp_path))
    assert argv[:2] == [worker.sys.executable, "-I"]
    assert Path(argv[2]) == Path(worker.__file__).with_name("podman_stand_in.py")
    assert Path(argv[2]).is_file()
    monkeypatch.setattr(
        worker.shutil, "which", lambda tool: None if tool == "pasta" else "/bin/" + tool
    )
    with pytest.raises(RuntimeError, match="pasta is missing"):
        delegated.runtime_available(["podman"])
    checked = []
    monkeypatch.setattr(worker, "subids", lambda command: checked.append(command))
    delegated.runtime_available(["podman"], sandbox=False)
    assert checked == [["podman"]]
