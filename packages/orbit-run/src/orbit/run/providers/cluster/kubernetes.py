"""Kubernetes worker Pods, submitted in Jobs or directly through ``kubectl``.
The Pod runs the worker image with the shared claim at the cache's path and an
``emptyDir`` for its Podman store. Each workload has a unique name for recovery.
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence

from orbit.core.config import ClusterPartition, ClusterProviderConfig, KubernetesProviderConfig
from orbit.core.errors import ProviderStartError
from orbit.run import orbit_image
from orbit.run.providers.cluster.delegated import (
    DelegatedAllocation,
    DelegatedJob,
    Status,
    command,
)
from orbit.run.providers.cluster.job import cache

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
    if shown.get("phase") != "Failed":
        return ""
    reason, message = shown.get("reason", ""), shown.get("message", "")
    if reason == "DeadlineExceeded":
        return "TIMEOUT"
    worker = next(iter(shown.get("containerStatuses") or ()), {}).get("state", {})
    if worker.get("terminated", {}).get("reason") == "OOMKilled":
        return "OUT_OF_MEMORY"
    # An eviction, for the node's disk or memory, says why: never a preemption.
    return f"{reason.upper() or 'FAILED'}: {message}" if message else "FAILED"


def status(job: dict | None, pods: Sequence[dict]) -> Status:
    """A terminal Pod reports its own outcome. Where a Job owns it, the controller can
    also fail the Job while a Pod on a lost node still appears to be running."""
    if job is None and not pods:
        return Status()
    resource = job if job is not None else pods[0]
    if resource["metadata"].get("deletionTimestamp"):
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

    @classmethod
    async def preflight(
        cls, config: ClusterProviderConfig, partitions: Sequence[ClusterPartition]
    ) -> None:
        """Check that ``kubectl`` reaches the namespace and the claim every worker mounts."""
        assert isinstance(config, KubernetesProviderConfig)
        await command(*kubectl(config, "get", "persistentvolumeclaim", config.shared_claim))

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
        pod = {
            "restartPolicy": "Never",
            # The Pod's deadline runs from before its image is pulled, and Orbit's wall time
            # from its own start, so the Pod keeps the drain beyond it; a Job's deadline would
            # run from its submission, its wait in the queue included.
            "activeDeadlineSeconds": (minutes + self.config.drain_minutes) * 60,
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            # The pause container is the Pod's first process and reaps what Podman orphans.
            "shareProcessNamespace": True,
            "nodeSelector": self.config.node_labels | self.partition.node_selector,
            "securityContext": {
                "runAsUser": os.getuid(),
                "runAsGroup": os.getgid(),
                # Rootless Podman makes namespaces and mounts.
                "seccompProfile": {"type": "Unconfined"},
                "appArmorProfile": {"type": "Unconfined"},
            },
            "containers": [
                {
                    "name": "worker",
                    "image": self.config.worker_image or orbit_image("orbit-kubernetes-worker"),
                    # The image's entrypoint gives the account its entry and execs this, so
                    # Orbit is the container's one process, as the worker splits its cgroup.
                    "args": ["sh", "-c", line],
                    "env": [
                        {"name": "HOME", "value": self.config.node_local_dir},
                        {"name": self.JOB_VARIABLE, "value": self.name},
                        {"name": KubernetesAllocation.QUEUE_VARIABLE, "value": self.partition.name},
                    ],
                    "resources": {"requests": limits | disk, "limits": limits},
                    "volumeMounts": [
                        {"name": "cache", "mountPath": str(cache(self.config))},
                        {"name": "store", "mountPath": self.config.node_local_dir},
                    ],
                }
            ],
            "volumes": [
                {
                    "name": "cache",
                    "persistentVolumeClaim": {"claimName": self.config.shared_claim},
                },
                {"name": "store", "emptyDir": {}},
            ],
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

    async def _pod(self) -> dict | None:
        """Look up a bare Pod without list access. Only adopt a Pod carrying our label."""
        out = await command(
            *kubectl(self.config, "get", "pod", self.name, "--ignore-not-found", "-o", "json")
        )
        if not out:
            return None
        try:
            pod = json.loads(out)
            metadata = pod["metadata"]
            if (
                pod["kind"] == "Pod"
                and metadata["name"] == self.name
                and metadata["labels"][JOB_LABEL] == self.name
            ):
                return pod
        except (KeyError, TypeError, ValueError) as exc:
            raise ProviderStartError(f"kubectl returned no valid Orbit Pod {self.name}") from exc
        raise ProviderStartError(f"Pod {self.name} does not belong to this job")

    async def find(self) -> str:
        if self.config.kind == "Pod":
            return self.name if await self._pod() else ""
        out = await command(
            *kubectl(self.config, "get", "job", self.name, "--ignore-not-found", "-o", "name")
        )
        return self.name if out else ""

    async def status(self, *, history: bool) -> Status:
        if self.config.kind == "Pod":
            pod = await self._pod()
            return status(None, [pod] if pod else [])
        listing = await command(
            *kubectl(self.config, "get", "jobs,pods", "-l", f"{JOB_LABEL}={self.id}", "-o", "json")
        )
        try:
            items = json.loads(listing)["items"]
            jobs = [item for item in items if item["kind"] == "Job"]
            pods = [item for item in items if item["kind"] == "Pod"]
        except (KeyError, TypeError, ValueError) as exc:
            raise ProviderStartError(f"kubectl listed no valid Job {self.id}") from exc
        return status(jobs[0], pods) if jobs else Status()

    async def cancel(self) -> None:
        if self.config.kind == "Pod":
            pod = await self._pod()
            if pod and not pod["metadata"].get("deletionTimestamp"):
                await command(
                    *kubectl(
                        self.config, "delete", "pod", self.id, "--ignore-not-found", "--wait=false"
                    )
                )
            return
        await command(
            *kubectl(
                self.config, "delete", "job", self.id, "--ignore-not-found",
                "--cascade=foreground", "--wait=false",
            )
        )  # fmt: skip

    async def stop(self, *, cancel: bool = False) -> None:
        await super().stop(cancel=cancel)
        if self.id:
            # Finished Pods also keep their emptyDir until deletion.
            await self.cancel()


class KubernetesAllocation(DelegatedAllocation):
    JOB_VARIABLE = "ORBIT_KUBERNETES_JOB"
    QUEUE_VARIABLE = "ORBIT_KUBERNETES_QUEUE"
