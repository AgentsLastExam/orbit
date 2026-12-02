"""Kubernetes Jobs of one worker Pod: their manifest, their status and their end."""

import json
import os
import shlex

import pytest

from orbit.core.config import KubernetesProviderConfig, KubernetesQueue
from orbit.run import orbit_image
from orbit.run.providers.cluster import delegated
from orbit.run.providers.cluster.kubernetes import KubernetesJob, status

pytestmark = pytest.mark.unit


def kubernetes_job(tmp_path, **queue):
    pool = KubernetesQueue(
        name="gpu",
        max_cpus=16,
        max_memory_mb=65536,
        gpu_model={"name": "NVIDIA H100 80GB HBM3"},
        max_gpus=8,
        node_selector={"pool": "h100"},
        **queue,
    )
    config = KubernetesProviderConfig(
        namespace="research",
        shared_claim="orbit-shared",
        shared_fs_dir=str(tmp_path / "shared"),
        runtime_class="orbit-worker",
        context="lab",
        partitions=(pool,),
    )
    return KubernetesJob(config, pool)


async def test_a_job_asks_for_its_disk_and_runs_orbit_as_its_pods_one_process(
    tmp_path, monkeypatch
):
    """One Pod, whose disk is asked for and never limited, without the Host's credentials or
    the API's, with the claim at the cache's path and its store in an emptyDir."""
    job = kubernetes_job(tmp_path, min_gpus=1)
    job.stage({})
    monkeypatch.setenv("ORBIT_TEST_API_KEY", "secret-value")
    calls = []

    async def run(*args, stdin, timeout, env):
        calls.append((args, json.loads(stdin)))
        assert "ORBIT_TEST_API_KEY" not in env
        return 0, f"job.batch/{job.name}\n", ""

    monkeypatch.setattr(delegated, "run", run)
    argv = ["/engine/bin/python3", "-I", "-m", "orbit.run.cli", "episode-job", "."]
    await job.submit(cpus=4, memory_mb=8192, gpus=0, minutes=90, storage_mb=20480, argv=argv)
    ((args, manifest),) = calls
    assert args == (
        "kubectl", "--namespace", "research", "--context", "lab",
        "create", "--filename", "-", "--output", "name",
    )  # fmt: skip
    assert job.id == job.name and (job.directory / "job-id").read_text() == job.name
    assert manifest["metadata"]["name"] == job.name
    assert manifest["spec"]["backoffLimit"] == 0
    pod = manifest["spec"]["template"]["spec"]
    assert pod["runtimeClassName"] == "orbit-worker"
    # The Pod's deadline runs from before its image's pull: it keeps the drain beyond.
    assert pod["activeDeadlineSeconds"] == (90 + 10) * 60
    assert pod["automountServiceAccountToken"] is False
    assert pod["nodeSelector"] == {
        "kubernetes.io/os": "linux",
        "kubernetes.io/arch": "amd64",
        "pool": "h100",
    }
    assert pod["securityContext"]["runAsUser"] == os.getuid()
    (worker,) = pod["containers"]
    assert worker["image"] == orbit_image("orbit-kubernetes-worker")
    assert worker["args"] == [
        "sh",
        "-c",
        f"cd {shlex.quote(str(job.directory))} && test ! -s stop && "
        f"exec {shlex.join(argv)} >>job.log 2>&1",
    ]
    limits = {"cpu": "4", "memory": "8192Mi", "nvidia.com/gpu": "1"}
    assert worker["resources"] == {
        "requests": limits | {"ephemeral-storage": "20480Mi"},
        "limits": limits,
    }
    assert {"name": "HOME", "value": "/scratch"} in worker["env"]
    assert {"name": "ORBIT_KUBERNETES_JOB", "value": job.name} in worker["env"]
    assert {"name": "ORBIT_KUBERNETES_QUEUE", "value": "gpu"} in worker["env"]
    assert worker["volumeMounts"] == [
        {"name": "cache", "mountPath": str(tmp_path / "shared")},
        {"name": "store", "mountPath": "/scratch"},
    ]
    assert pod["volumes"] == [
        {"name": "cache", "persistentVolumeClaim": {"claimName": "orbit-shared"}},
        {"name": "store", "emptyDir": {}},
    ]
    held = json.loads((job.directory / "delegated.json").read_text())
    assert (held["cpus"], held["memory_mb"], held["gpus"]) == (4, 8192, 1)


def _pod(phase, **shown):
    return {"kind": "Pod", "status": {"phase": phase, **shown}}


@pytest.mark.parametrize(
    ("pods", "expected"),
    [
        ([], ("PENDING", "", "the Job has no Pod yet")),
        (
            [
                _pod(
                    "Pending",
                    conditions=[{"type": "PodScheduled", "message": "0/3 nodes: Insufficient cpu"}],
                )
            ],
            ("PENDING", "", "0/3 nodes: Insufficient cpu"),
        ),
        ([_pod("Running")], ("RUNNING", "", "")),
        ([_pod("Succeeded")], ("", "COMPLETED", "")),
        ([_pod("Failed", reason="DeadlineExceeded")], ("", "TIMEOUT", "")),
        (
            [
                _pod(
                    "Failed",
                    containerStatuses=[{"state": {"terminated": {"reason": "OOMKilled"}}}],
                )
            ],
            ("", "OUT_OF_MEMORY", ""),
        ),
        (
            [
                _pod(
                    "Failed",
                    reason="Evicted",
                    message="The node was low on resource: ephemeral-storage.",
                )
            ],
            ("", "EVICTED: The node was low on resource: ephemeral-storage.", ""),
        ),
        ([_pod("Failed")], ("", "FAILED", "")),
    ],
)
def test_a_jobs_status_is_its_pods(pods, expected):
    """An eviction says what the node ran short of, and is never a preemption."""
    shown = status({"kind": "Job", "metadata": {}}, pods)
    assert (shown.state, shown.ended, shown.reason) == expected


@pytest.mark.parametrize(
    ("condition", "expected"),
    [
        ({"type": "Complete"}, "COMPLETED"),
        (
            {"type": "FailureTarget", "reason": "PodFailurePolicy", "message": "node lost"},
            "FAILED: PodFailurePolicy: node lost",
        ),
        ({"type": "Failed"}, "FAILED"),
    ],
)
def test_a_job_its_controller_ended_has_ended_while_its_pod_shows_running(condition, expected):
    """A Pod on a lost node still shows itself running."""
    job = {
        "kind": "Job",
        "metadata": {},
        "status": {"conditions": [condition | {"status": "True"}]},
    }
    assert status(job, [_pod("Running")]).ended == expected


def test_a_job_being_deleted_is_completing():
    deleted = {"kind": "Job", "metadata": {"deletionTimestamp": "2026-12-01T00:00:00Z"}}
    assert status(deleted, [_pod("Running")]).state == "COMPLETING"


async def test_a_lost_reply_is_recovered_by_name_and_an_ended_job_is_deleted(tmp_path, monkeypatch):
    """A Job whose creation's reply was lost is found by its unique name, and once it ended
    by itself it is deleted with its Pod, and its directory removed."""
    job = kubernetes_job(tmp_path)
    job.stage({})
    calls = []

    async def run(*args, stdin=None, timeout, env):
        calls.append(args[5:])
        if "create" in args:
            return 1, "", "Unable to connect to the server: net/http: TLS handshake timeout"
        if args[5:7] == ("get", "job"):
            return 0, f"job.batch/{job.name}\n", ""
        if args[5:7] == ("get", "jobs,pods"):
            ended = {"kind": "Job", "metadata": {}}
            return 0, json.dumps({"items": [ended, _pod("Succeeded")]}), ""
        return 0, "", ""

    monkeypatch.setattr(delegated, "run", run)
    with pytest.raises(Exception, match="TLS handshake timeout"):
        await job.submit(cpus=1, memory_mb=512, gpus=0, minutes=10, argv=["true"])
    assert not job.id
    await job.stop()
    assert job.id == job.name
    assert calls[-1] == (
        "delete", "job", job.name, "--ignore-not-found", "--cascade=foreground", "--wait=false",
    )  # fmt: skip
    assert not job.directory.exists()
