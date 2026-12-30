"""Kubernetes worker Pods submitted directly or through a Job."""

import json
import os
import shlex
import uuid

import pytest

from orbit.core.config import KubernetesProviderConfig, KubernetesQueue
from orbit.core.errors import ProviderStartError
from orbit.run import orbit_image
from orbit.run.providers.cluster import delegated, delegated_worker, worker
from orbit.run.providers.cluster.job import CurrentAllocation
from orbit.run.providers.cluster.kubernetes import KubernetesAllocation, KubernetesJob, status

pytestmark = pytest.mark.unit


def kubernetes_job(tmp_path, *, min_gpus=0, **settings):
    pool = KubernetesQueue(
        name="gpu",
        max_cpus=16,
        max_memory_mb=65536,
        gpu_model={"name": "NVIDIA H100 80GB HBM3"},
        max_gpus=8,
        node_selector={"pool": "h100"},
        min_gpus=min_gpus,
    )
    config = KubernetesProviderConfig(
        namespace="research",
        shared_claim="orbit-shared",
        shared_fs_dir=str(tmp_path / "shared"),
        runtime_class="orbit-worker",
        context="lab",
        partitions=(pool,),
        **settings,
    )
    return KubernetesJob(config, pool)


@pytest.mark.parametrize("kind", ["Job", "Pod"])
@pytest.mark.parametrize("deviceless", [False, True])
def test_the_worker_uses_only_the_requested_device_mode(tmp_path, kind, deviceless):
    job = kubernetes_job(tmp_path, kind=kind, deviceless=deviceless)
    current = CurrentAllocation(
        job_id=job.name,
        nodes=("node",),
        cpus=4,
        memory_mb=8192,
        gpus=1,
        deadline=None,
    )
    allocation = KubernetesAllocation(job.config, current)
    allocation.stage({"seeds": []})
    settings = json.loads((allocation.directory / "delegated.json").read_text())
    assert settings.get("deviceless", False) is deviceless


def test_reopening_the_same_pod_does_not_reuse_snapshot_names(tmp_path, monkeypatch):
    job = kubernetes_job(tmp_path)
    current = CurrentAllocation(
        job_id=job.name, nodes=("node",), cpus=2, memory_mb=2048, gpus=0, deadline=None
    )
    monkeypatch.setenv(KubernetesAllocation.JOB_VARIABLE, job.name)
    names = iter([uuid.UUID("1" * 32), uuid.UUID("2" * 32)])
    with monkeypatch.context() as patch:
        patch.setattr(uuid, "uuid4", lambda: next(names))
        first = KubernetesAllocation(job.config, current)
        second = KubernetesAllocation(job.config, current)
    assert first.directory == second.directory == job.directory.with_name(job.name + "w")
    assert first.name != second.name
    second.stage({"seeds": []})
    settings = json.loads((second.directory / "delegated.json").read_text())
    monkeypatch.setattr(worker, "delegated", delegated_worker.Delegated(settings))
    assert worker.layer_id("1.0", -1) == "222222.1.0.-1"


async def test_a_job_isolates_the_worker_from_orbit(tmp_path, monkeypatch):
    """One Pod, whose disk is asked for and never limited, without the Host's credentials or
    the API's, with the claim at the cache's path and its store in an emptyDir."""
    job = kubernetes_job(tmp_path, min_gpus=1)
    job.stage({}, name="episode.json")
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
    assert manifest["kind"] == "Job"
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
    worker, engine = pod["containers"]
    assert engine["name"] == "orbit"
    assert (
        engine["resources"]["limits"]
        == engine["resources"]["requests"]
        == {"cpu": "1", "memory": "2048Mi"}
    )
    assert engine["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
    assert worker["securityContext"]["seccompProfile"] == {"type": "Unconfined"}
    assert worker["args"][-1] == "serve"
    assert {v["name"] for v in engine["volumeMounts"]} == {"cache", "control", "engine"}
    assert not pod.get("shareProcessNamespace")
    assert worker["image"] == orbit_image("orbit-kubernetes-worker")
    assert engine["args"][-3:] == [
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
        {"name": "control", "mountPath": "/run/orbit"},
    ]
    assert pod["volumes"] == [
        {"name": "cache", "persistentVolumeClaim": {"claimName": "orbit-shared"}},
        {"name": "store", "emptyDir": {}},
        {"name": "control", "emptyDir": {}},
        {"name": "engine", "emptyDir": {}},
    ]
    held = json.loads((job.directory / "delegated.json").read_text())
    assert (held["cpus"], held["memory_mb"], held["gpus"]) == (4, 8192, 1)


def _pod(phase, **shown):
    return {"kind": "Pod", "metadata": {}, "status": {"phase": phase, **shown}}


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
        (
            [
                _pod(
                    "Failed",
                    conditions=[
                        {
                            "type": "DisruptionTarget",
                            "status": "True",
                            "reason": "PreemptionByScheduler",
                        }
                    ],
                )
            ],
            ("", "PREEMPTED", ""),
        ),
        ([_pod("Failed")], ("", "FAILED", "")),
    ],
)
def test_a_jobs_status_is_its_pods(pods, expected):
    """An eviction says what the node ran short of, and is never a preemption."""
    shown = status({"kind": "Job", "metadata": {}}, pods)
    assert (shown.state, shown.ended, shown.reason) == expected
    if pods:
        assert status(None, pods) == shown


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


@pytest.mark.parametrize("deleting", [False, True])
async def test_preemption_survives_disappearance_of_a_terminal_pod(tmp_path, monkeypatch, deleting):
    job = kubernetes_job(tmp_path)
    job.id = job.name
    terminal = _pod(
        "Failed",
        conditions=[dict(type="DisruptionTarget", status="True", reason="PreemptionByScheduler")],
    )
    if deleting:
        terminal["metadata"]["deletionTimestamp"] = "2026-12-01T00:00:00Z"
    pods = [terminal]

    async def observed(*, history):
        return status(None, pods)

    monkeypatch.setattr(job, "status", observed)
    assert not await job.state()
    pods.clear()
    assert await job.ended() == "PREEMPTED"


@pytest.mark.parametrize("kind", ["Job", "Pod"])
@pytest.mark.parametrize(
    "case",
    ["confirmed", "terminating", "oom", "missing", "other-uid", "other-scheduler", "denied", "off"],
)
async def test_only_the_missing_pods_scheduler_can_confirm_preemption_between_polls(
    tmp_path, monkeypatch, kind, case
):
    settings = {"recover_preemptions": False} if case == "off" else {}
    job = kubernetes_job(tmp_path, kind=kind, **settings)
    job.id = job.name
    pod = _pod("Running")
    pod["metadata"] = dict(name=job.name, uid="pod-uid", labels={"orbit.run/job": job.id})
    pod["spec"] = dict(schedulerName="test-scheduler")
    resource = {"kind": "Job", "metadata": {}}
    pods = [pod]
    queries = []

    async def run(*args, **kwargs):
        if "events" in args:
            queries.append(args)
            assert "involvedObject.uid=pod-uid,reason=Preempted" in args
            if case == "denied":
                return 1, "", "forbidden"
            event = {
                "involvedObject": {
                    "kind": "Pod",
                    "uid": "old" if case == "other-uid" else "pod-uid",
                },
                "reason": "Preempted",
                "reportingComponent": "other" if case == "other-scheduler" else "test-scheduler",
            }
            return 0, json.dumps({"items": [] if case == "missing" else [event]}), ""
        if kind == "Pod":
            return 0, json.dumps(pods[0]) if pods else "", ""
        return 0, json.dumps({"items": [resource, *pods]}), ""

    monkeypatch.setattr(delegated, "run", run)
    assert await job.state() == "RUNNING"
    if case in ("terminating", "oom"):
        pod["metadata"]["deletionTimestamp"] = "2026-12-01T00:00:00Z"
        exit = (
            {"exitCode": 143} if case == "terminating" else {"exitCode": 137, "reason": "OOMKilled"}
        )
        pod["status"].update(
            conditions=[
                dict(type="DisruptionTarget", status="True", reason="PreemptionByScheduler")
            ],
            containerStatuses=[
                dict(name="worker", state={"terminated": exit}),
                dict(name="orbit", state={"running": {}}),
            ],
        )
        await job.state()
    pods.clear()
    resource["status"] = {
        "conditions": [{"type": "Failed", "status": "True", "reason": "BackoffLimitExceeded"}]
    }
    assert not await job.state()
    assert not queries
    cause = await job.ended()
    assert len(queries) == int(case not in ("oom", "off"))
    original = "" if kind == "Pod" else "FAILED: BackoffLimitExceeded"
    assert cause == ("PREEMPTED" if case in ("confirmed", "terminating") else original)


@pytest.mark.parametrize("reason", ["Evicted", "DeadlineExceeded"])
def test_a_terminal_pod_reports_resource_loss_even_with_a_disruption_condition(reason):
    terminal = _pod(
        "Failed",
        reason=reason,
        message="resource limit",
        conditions=[dict(type="DisruptionTarget", status="True", reason="PreemptionByScheduler")],
    )
    assert status(None, [terminal]).ended != "PREEMPTED"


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
            return (
                0,
                json.dumps(
                    {
                        "kind": "Job",
                        "metadata": {"name": job.name, "labels": {"orbit.run/job": job.name}},
                    }
                ),
                "",
            )
        if args[5:7] == ("get", "jobs,pods"):
            ended = {"kind": "Job", "metadata": {}}
            return 0, json.dumps({"items": [ended, _pod("Succeeded")]}), ""
        return 0, "", ""

    monkeypatch.setattr(delegated, "run", run)
    await job.submit(cpus=1, memory_mb=512, gpus=0, minutes=10, argv=["true"])
    assert job.id == job.name
    await job.stop()
    assert job.id == job.name
    assert calls[-1] == (
        "delete", "job", job.name, "--ignore-not-found", "--cascade=foreground", "--wait=false",
    )  # fmt: skip
    assert not job.directory.exists()


def test_a_bare_pod_takes_the_jobs_worker_spec(tmp_path):
    job = kubernetes_job(tmp_path)
    kwargs = dict(cpus=4, memory_mb=8192, gpus=1, minutes=90, storage_mb=20480)
    manifest = json.loads(job.script("orbit", **kwargs))
    job.config.kind = "Pod"
    pod = json.loads(job.script("orbit", **kwargs))
    assert pod == {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": manifest["metadata"],
        "spec": manifest["spec"]["template"]["spec"],
    }
    assert job.submitted(f"job.batch/{job.name}") is None
    assert job.submitted("pod/other") is None


@pytest.mark.parametrize("lost_reply", [False, True])
async def test_a_bare_pod_needs_no_jobs_api(tmp_path, monkeypatch, lost_reply):
    """End a finished Pod after a lost reply or cancel a running one."""
    job = kubernetes_job(tmp_path, kind="Pod")
    job.stage({})
    pod = {}
    deletions = []

    async def run(*args, stdin=None, timeout, env):
        assert args[:5] == ("kubectl", "--namespace", "research", "--context", "lab")
        if args[5] == "create":
            pod.update(json.loads(stdin))
            assert pod["kind"] == "Pod"
            if lost_reply:
                return 1, "", "TLS handshake timeout"
            return 0, f"pod/{job.name}", ""
        assert args[6:8] == ("pod", job.name)
        assert "--ignore-not-found" in args
        if args[5] == "get":
            return 0, json.dumps(pod) if pod else "", ""
        assert args[5] == "delete"
        deletions.append(job.name)
        pod.clear()
        return 0, "", ""

    monkeypatch.setattr(delegated, "run", run)
    submit = job.submit(cpus=1, memory_mb=512, gpus=0, minutes=10, argv=["true"])
    if lost_reply:
        await submit
        assert job.id == job.name
        pod["status"] = {"phase": "Succeeded"}
    else:
        await submit
        assert job.id == job.name
        assert await job.state() == "PENDING"
        pod["status"] = {"phase": "Running"}
        assert await job.state() == "RUNNING"
        pod["metadata"]["deletionTimestamp"] = "2026-12-01T00:00:00Z"
        assert await job.state() == "COMPLETING"
        del pod["metadata"]["deletionTimestamp"]
    worker = job.directory.with_name(job.name + "w")
    worker.mkdir()
    (worker / "job.log").touch()
    await job.stop(cancel=not lost_reply)
    assert not worker.exists()
    assert job.id == job.name and not job.directory.exists()
    assert deletions == [job.name]
    assert not await job.state()


async def test_lost_submission_does_not_adopt_an_unrelated_pod(tmp_path, monkeypatch):
    job = kubernetes_job(tmp_path, kind="Pod")
    other = {"kind": "Pod", "metadata": {"name": job.name, "labels": {}}}

    async def run(*args, **kwargs):
        assert args[5:8] == ("get", "pod", job.name)
        return 0, json.dumps(other), ""

    monkeypatch.setattr(delegated, "run", run)
    with pytest.raises(ProviderStartError, match=job.name):
        await job.find()


@pytest.mark.parametrize("kind", ["Pod", "Job"])
async def test_preflight_only_checks_actions_the_submitter_uses(tmp_path, monkeypatch, kind):
    job = kubernetes_job(tmp_path, kind=kind)
    actions = []

    async def call(*args, **_kwargs):
        assert args[5:7] == ("auth", "can-i")
        actions.append(args[7:])
        return 0, "yes", ""

    monkeypatch.setattr(delegated, "run", call)
    await job.preflight(job.config, job.config.partitions)
    resource = "pods" if kind == "Pod" else "jobs.batch"
    assert actions == [(action, resource) for action in ("create", "get", "delete")] + (
        [("list", "jobs.batch"), ("list", "pods")] if kind == "Job" else []
    )


def test_a_worker_oom_ends_the_attempt_while_the_other_container_is_still_running():
    shown = _pod(
        "Running",
        containerStatuses=[
            {"name": "orbit", "state": {"running": {}}},
            {"name": "worker", "state": {"terminated": {"reason": "OOMKilled", "exitCode": 137}}},
        ],
    )
    assert status(None, [shown]).ended == "OUT_OF_MEMORY"
