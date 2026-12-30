"""Kubernetes worker Pods, submitted in Jobs or directly through ``kubectl``.
The Pod runs the worker image with the shared claim at the cache's path and an
``emptyDir`` for its Podman store. Each workload has a unique name for recovery.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping, Sequence

from orbit.core.config import (
    ClusterPartition,
    ClusterProviderConfig,
    KubernetesProviderConfig,
    KubernetesQueue,
)
from orbit.core.errors import ProviderStartError
from orbit.run import orbit_image
from orbit.run.providers.cluster.delegated import (
    DelegatedAllocation,
    DelegatedJob,
    Status,
    command,
)
from orbit.run.providers.cluster.job import (
    ENGINE_CPUS,
    ENGINE_OVERHEAD_MB,
    Allocation,
    CurrentAllocation,
    JobReady,
    cache,
    remove_job_directory,
    write,
)

#: The label that identifies a job's worker Pod with or without a Job controller.
JOB_LABEL = "orbit.run/job"


def kubectl(config: KubernetesProviderConfig, *args: str) -> list[str]:
    """``kubectl`` with ``args`` in the configured namespace and context."""
    context = ["--context", config.context] if config.context else []
    return ["kubectl", "--namespace", config.namespace, *context, *args]


def _ended(pod: dict) -> str:
    """How a Pod ended, or nothing while it has not."""
    shown = pod.get("status", {})
    if shown.get("phase") == "Succeeded":
        return "COMPLETED"
    containers = shown.get("containerStatuses") or ()
    exits = [c.get("state", {}).get("terminated", {}) for c in containers]
    if any(exit.get("reason") == "OOMKilled" for exit in exits):
        return "OUT_OF_MEMORY"
    if (
        shown.get("phase") == "Failed"
        and shown.get("reason") not in ("Evicted", "DeadlineExceeded")
        and any(
            condition.get("type") == "DisruptionTarget"
            and condition.get("status") == "True"
            and condition.get("reason") == "PreemptionByScheduler"
            for condition in shown.get("conditions") or ()
        )
    ):
        return "PREEMPTED"
    # On deletion one container can exit before its sibling. Keep the Pod UID
    # for event lookup until the kubelet supplies a terminal cause.
    if (
        pod["metadata"].get("deletionTimestamp")
        and shown.get("phase") != "Failed"
        and shown.get("reason") not in ("Evicted", "DeadlineExceeded")
    ):
        return ""
    for container, ended in zip(containers, exits, strict=True):
        if ended.get("exitCode"):
            return f"FAILED: {container.get('name')} exited {ended['exitCode']}"
    if shown.get("phase") != "Failed":
        return ""
    reason, message = shown.get("reason", ""), shown.get("message", "")
    if reason == "DeadlineExceeded":
        return "TIMEOUT"
    # An eviction, for the node's disk or memory, says why: never a preemption.
    return f"{reason.upper() or 'FAILED'}: {message}" if message else "FAILED"


def status(job: dict | None, pods: Sequence[dict]) -> Status:
    """A terminal Pod reports its own outcome. Where a Job owns it, the controller can
    also fail the Job while a Pod on a lost node still appears to be running."""
    if job is None and not pods:
        return Status()
    resource = job if job is not None else pods[0]
    if resource["metadata"].get("deletionTimestamp"):
        # A directly submitted Pod can already be terminal when deletion is first
        # observed. Its next status may be empty. Never infer loss from deletion alone.
        if job is None and _ended(resource) == "PREEMPTED":
            return Status(ended="PREEMPTED")
        return Status("COMPLETING", reason=f"the {resource['kind']} is being deleted")
    for pod in pods:
        if ended := _ended(pod):
            return Status(ended=ended)
    for condition in (job or {}).get("status", {}).get("conditions", ()):
        if condition.get("status") != "True":
            continue
        if condition["type"] == "Complete":
            return Status(ended="COMPLETED")
        if condition["type"] in {"Failed", "FailureTarget"}:
            why = ": ".join(filter(None, (condition.get("reason"), condition.get("message"))))
            return Status(ended=f"FAILED: {why}" if why else "FAILED")
    for pod in pods:
        shown = pod.get("status", {})
        if shown.get("phase") == "Running":
            return Status("RUNNING")
        worker = next(iter(shown.get("containerStatuses") or ()), {}).get("state", {})
        waiting = worker.get("waiting", {})
        unscheduled = next(
            (c for c in shown.get("conditions", ()) if c.get("type") == "PodScheduled"), {}
        )
        why = waiting.get("message") or waiting.get("reason") or unscheduled.get("message")
        return Status("PENDING", reason=why or "the Pod is starting")
    return Status("PENDING", reason="the Job has no Pod yet")


class KubernetesJob(DelegatedJob):
    config: KubernetesProviderConfig
    COMMANDS = ("kubectl",)
    JOB_VARIABLE = "ORBIT_KUBERNETES_JOB"
    schedules_disk = True
    helpers = (*DelegatedJob.helpers, "kube_worker.py")

    @classmethod
    async def preflight(
        cls, config: ClusterProviderConfig, partitions: Sequence[ClusterPartition]
    ) -> None:
        """The submitter needs workload access, not permission to inspect claims."""
        assert isinstance(config, KubernetesProviderConfig)
        resource = "pods" if config.kind == "Pod" else "jobs.batch"
        for verb in ("create", "get", "delete"):
            await command(*kubectl(config, "auth", "can-i", verb, resource))
        if config.kind == "Job":
            for kind in ("jobs.batch", "pods"):
                await command(*kubectl(config, "auth", "can-i", "list", kind))

    def submission(
        self, *, cpus: int, memory_mb: int, gpus: int, minutes: int, log: str
    ) -> list[str]:
        return kubectl(self.config, "create", "--filename", "-", "--output", "name")

    def script(
        self, line: str, *, cpus: int, memory_mb: int, gpus: int, minutes: int, storage_mb: int
    ) -> bytes:
        """The manifest for one worker Pod running ``line``."""
        limits = {"cpu": str(cpus), "memory": f"{memory_mb}Mi"}
        if gpus:
            limits["nvidia.com/gpu"] = str(gpus)
        # The disk is asked for, never limited: a Pod past a limit is evicted, while a
        # Sandbox past its storage_mb gets ENOSPC from its own disk.
        disk = {"ephemeral-storage": f"{storage_mb}Mi"} if storage_mb else {}
        labels = {JOB_LABEL: self.name}
        image = self.config.worker_image or orbit_image("orbit-kubernetes-worker")
        claim = {"name": "cache", "mountPath": str(cache(self.config))}
        env = [
            {"name": self.JOB_VARIABLE, "value": self.name},
            {"name": KubernetesAllocation.QUEUE_VARIABLE, "value": self.partition.name},
        ]
        volumes = [
            {"name": "cache", "persistentVolumeClaim": {"claimName": self.config.shared_claim}},
            {"name": "store", "emptyDir": {}},
        ]
        security = {"seccompProfile": {"type": "Unconfined"}}
        if not self.config.deviceless:
            security["appArmorProfile"] = {"type": "Unconfined"}
        mounts = [claim, {"name": "store", "mountPath": self.config.node_local_dir}]
        worker = {
            "name": "worker",
            "image": image,
            "args": ["sh", "-c", line],
            "securityContext": security,
            "env": [*env, {"name": "HOME", "value": self.config.node_local_dir}],
            "resources": {"requests": limits | disk, "limits": limits},
            "volumeMounts": mounts,
        }
        containers = [worker]
        if (self.directory / "episode.json").is_file():
            control = {"name": "control", "mountPath": "/run/orbit"}
            mounts.append(control)
            volumes.append({"name": "control", "emptyDir": {}})
            volumes.append({"name": "engine", "emptyDir": {}})
            helper = str(self.directory / "kube_worker.py")
            worker["args"] = ["catatonit", "--", "python3", "-I", helper, "serve"]
            engine = {"cpu": str(ENGINE_CPUS), "memory": f"{ENGINE_OVERHEAD_MB}Mi"}
            containers.append(
                {
                    "name": "orbit",
                    "image": image,
                    "args": ["python3", "-I", helper, "run", "sh", "-c", line],
                    "env": [
                        *env,
                        {"name": "HOME", "value": "/tmp"},
                        {"name": "NVIDIA_VISIBLE_DEVICES", "value": "void"},
                    ],
                    "securityContext": {
                        "seccompProfile": {"type": "RuntimeDefault"},
                        "allowPrivilegeEscalation": False,
                        "capabilities": {"drop": ["ALL"]},
                    },
                    "resources": {"requests": engine, "limits": engine},
                    "volumeMounts": [
                        claim,
                        control,
                        {"name": "engine", "mountPath": self.config.node_local_dir},
                    ],
                }
            )
        pod = {
            "restartPolicy": "Never",
            "activeDeadlineSeconds": (minutes + self.config.drain_minutes) * 60,
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            "nodeSelector": self.config.node_labels,
            "securityContext": {"runAsUser": os.getuid(), "runAsGroup": os.getgid()},
            "containers": containers,
            "volumes": volumes,
        }
        selectors = [p.node_selector for p in self.partitions if isinstance(p, KubernetesQueue)]
        if len(selectors) == 1:
            pod["nodeSelector"] = selectors[0] | self.config.node_labels
        elif all(selectors):
            # Each term is a complete pool. An empty selector already accepts every
            # platform-matching node, whereas an empty Kubernetes term matches none.
            terms = [
                {
                    "matchExpressions": [
                        {"key": key, "operator": "In", "values": [value]}
                        for key, value in selector.items()
                    ]
                }
                for selector in selectors
            ]
            pod["affinity"] = {
                "nodeAffinity": {
                    "requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": terms}
                }
            }
        if self.config.runtime_class:
            pod["runtimeClassName"] = self.config.runtime_class
        metadata = {"name": self.name, "labels": labels}
        if self.config.kind == "Pod":
            return json.dumps(
                {"apiVersion": "v1", "kind": "Pod", "metadata": metadata, "spec": pod}
            ).encode()
        manifest = {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": metadata,
            "spec": {
                "backoffLimit": 0,
                "ttlSecondsAfterFinished": 86400,
                "template": {"metadata": {"labels": labels}, "spec": pod},
            },
        }
        return json.dumps(manifest).encode()

    def submitted(self, out: str) -> str | None:
        resource = "pod" if self.config.kind == "Pod" else "job.batch"
        return self.name if out == f"{resource}/{self.name}" else None

    async def _submit(self, argv: list[str], script: bytes) -> None:
        try:
            await super()._submit(argv, script)
        except ProviderStartError:
            if not await self.find():
                raise
            self.id = self.name
            write(self.directory / "job-id", self.id.encode())

    async def _owned(self) -> dict | None:
        """Adopt and delete only the object carrying our label, for both kinds."""
        kind = self.config.kind
        out = await command(
            *kubectl(
                self.config, "get", kind.lower(), self.name, "--ignore-not-found", "-o", "json"
            )
        )
        if not out:
            return None
        try:
            obj = json.loads(out)
            meta = obj["metadata"]
            if (
                obj["kind"] == kind
                and meta["name"] == self.name
                and meta["labels"].get(JOB_LABEL) == self.name
            ):
                return obj
        except (KeyError, TypeError, ValueError) as exc:
            raise ProviderStartError(f"kubectl returned no valid Orbit {kind} {self.name}") from exc
        raise ProviderStartError(f"{kind} {self.name} does not belong to this job")

    async def find(self) -> str:
        return self.name if await self._owned() else ""

    _preempted: bool = False
    _last_pod: tuple[str, str] | None = None

    async def state(self) -> str:
        # A preempted Pod can disappear before the filesystem settling delay ends.
        observed = await self._status()
        self._preempted = observed.ended == "PREEMPTED"
        return observed.state

    async def ended(self) -> str:
        return "PREEMPTED" if self._preempted else await super().ended()

    async def status(self, *, history: bool) -> Status:
        if self.config.kind == "Pod":
            pod = await self._owned()
            job, pods = None, [pod] if pod else []
        else:
            listing = await command(
                *kubectl(
                    self.config, "get", "jobs,pods", "-l", f"{JOB_LABEL}={self.id}", "-o", "json"
                )
            )
            try:
                items = json.loads(listing)["items"]
                job = next((item for item in items if item["kind"] == "Job"), None)
                pods = [item for item in items if item["kind"] == "Pod"]
            except (KeyError, TypeError, ValueError) as exc:
                raise ProviderStartError(f"kubectl listed no valid Job {self.id}") from exc
            if not job:
                return Status()
        observed = status(job, pods)
        if self.config.recover_preemptions:
            if pods:
                # Keep the UID of a live Pod only. A terminal cause takes precedence.
                self._last_pod = None
                if len(pods) == 1 and not _ended(pods[0]):
                    uid = pods[0]["metadata"].get("uid")
                    scheduler = pods[0].get("spec", {}).get("schedulerName")
                    if uid and scheduler:
                        self._last_pod = uid, scheduler
            elif (
                history
                and self._last_pod
                and (not job or observed.ended.startswith("FAILED: BackoffLimitExceeded"))
            ):
                if await self._scheduler_preempted(*self._last_pod):
                    return Status(ended="PREEMPTED")
        return observed

    async def _scheduler_preempted(self, uid: str, scheduler: str) -> bool:
        """A Pod may disappear between polls. Only its scheduler's event confirms why."""
        try:
            events = await command(
                *kubectl(
                    self.config,
                    "get",
                    "events",
                    "--field-selector",
                    f"involvedObject.uid={uid},reason=Preempted",
                    "-o",
                    "json",
                )
            )
            return any(
                event["reason"] == "Preempted"
                and event["involvedObject"]["kind"] == "Pod"
                and event["involvedObject"]["uid"] == uid
                and event.get("reportingComponent") == scheduler
                for event in json.loads(events)["items"]
            )
        except (ProviderStartError, ValueError, KeyError, TypeError):
            # Event retention and permission to list events vary by site.
            return False

    async def cancel(self) -> None:
        obj = await self._owned()
        if obj and not obj["metadata"].get("deletionTimestamp"):
            cascade = ["--cascade=foreground"] if self.config.kind == "Job" else []
            await command(
                *kubectl(
                    self.config,
                    "delete",
                    self.config.kind.lower(),
                    self.id,
                    "--ignore-not-found",
                    *cascade,
                    "--wait=false",
                )
            )

    async def stop(self, *, cancel: bool = False) -> None:
        await super().stop(cancel=cancel)
        if self.id:
            # Finished Pods also keep their emptyDir until deletion.
            await self.cancel()
            # A killed Orbit container cannot close the worker's own directory.
            worker = self.directory.with_name(self.name + "w")
            if worker.exists():
                await remove_job_directory(worker)


class KubernetesAllocation(DelegatedAllocation):
    JOB_VARIABLE = "ORBIT_KUBERNETES_JOB"
    QUEUE_VARIABLE = "ORBIT_KUBERNETES_QUEUE"

    def __init__(self, config: ClusterProviderConfig, current: CurrentAllocation) -> None:
        super().__init__(config, current)
        # The sidecar always serves this Pod's directory. Keep the unique allocation
        # name for snapshots, even if the Pod reopens its store and starts at index 1.
        self.directory = cache(config) / (self.id + "w")

    @property
    def sandbox_memory_limited(self) -> bool:
        return True

    async def open(self, spec: Mapping[str, object]) -> JobReady:
        return await Allocation.open(self, spec)

    def step(self, *args: str, node: str) -> list[str]:
        if node != self.nodes[0]:
            return self.remote_step(*args, node=node)
        helper = cache(self.config) / self.id / "kube_worker.py"
        return [sys.executable, "-I", str(helper), "step", *args]
