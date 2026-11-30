"""The worker's helper where the workload manager delegates the job's cgroup rather than
starting steps, as PBS Pro and LSF do, staged beside it: one node, whose Sandboxes it holds
each to its share of the job in a cgroup of its own."""

from __future__ import annotations

import contextlib
import ctypes
import errno
import fcntl
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path


def native(architecture: str) -> str:
    """The matching Linux OCI platform. Refuse emulation or a misrouted build job."""
    arch = {"aarch64": "arm64", "x86_64": "amd64"}.get(platform.machine())
    expected = {"arm64": "arm64", "x86_64": "amd64"}[architecture]
    if arch != expected or sys.platform != "linux":
        raise RuntimeError(
            f"job needs native linux/{expected}, node is {sys.platform}/{platform.machine()}"
        )
    return "linux/" + arch


def subids(command: list[str]) -> None:
    """The OCI layer's multi-user ownership must survive extraction and Podman builds."""
    for kind in ("uid", "gid"):
        data = subprocess.check_output(
            [*command, "unshare", "cat", f"/proc/self/{kind}_map"], text=True
        )
        if sum(int(row.split()[2]) for row in data.splitlines()) < 2:
            raise RuntimeError(
                f"rootless Podman needs a subordinate {kind.upper()} range on this compute node "
                "to preserve image ownership"
            )


def cuda_uuids() -> list[str]:
    """Resolve CUDA ordinals through the driver that interprets CUDA_VISIBLE_DEVICES."""
    driver = ctypes.CDLL("libcuda.so.1")

    def check(code: int) -> None:
        if code:
            raise RuntimeError(f"CUDA driver returned error {code} resolving allocated devices")

    check(driver.cuInit(0))
    count = ctypes.c_int()
    check(driver.cuDeviceGetCount(ctypes.byref(count)))
    ids = []
    for ordinal in range(count.value):
        device = ctypes.c_int()
        check(driver.cuDeviceGet(ctypes.byref(device), ordinal))
        value = (ctypes.c_ubyte * 16)()
        check(driver.cuDeviceGetUuid_v2(ctypes.byref(value), device))
        ids.append("GPU-" + str(uuid.UUID(bytes=bytes(value))))
    return ids


def allocated(devices: list[dict], count: int) -> list[dict]:
    """Only whole devices of this job, indexed by physical UUID for CDI."""
    if not count:
        return []
    mask = os.environ.get("CUDA_VISIBLE_DEVICES")
    by_id = {gpu["id"]: gpu for gpu in devices}
    if mask is None:
        if len(by_id) == count:
            return devices
    else:
        visible = [item.strip() for item in mask.split(",")]
        if len(visible) == count and len(set(visible)) == count:
            if all(item.isascii() and item.isdecimal() for item in visible):
                # NVML and CUDA can enumerate the same GPUs in different orders.
                visible = cuda_uuids()
            if (
                len(visible) == count
                and len(set(visible)) == count
                and all(dev.startswith("GPU-") and dev in by_id for dev in visible)
            ):
                return [by_id[dev] for dev in visible]
    raise RuntimeError(
        f"allocation requested {count} GPUs, NVML lists {len(devices)}, "
        f"CUDA_VISIBLE_DEVICES={mask!r}; the scheduler must grant that many whole GPU UUIDs"
    )


def local_node(nodes, hostname: str) -> str:
    """Match the kernel's hostname to exactly one allocated short or fully qualified name."""
    host = hostname.rstrip(".").lower()
    matches = []
    for node in nodes:
        name = node.rstrip(".").lower()
        if host == name or (
            ("." not in host or "." not in name) and host.split(".")[0] == name.split(".")[0]
        ):
            matches.append(node)
    if len(matches) != 1:
        raise ValueError(f"hostname {hostname!r} does not identify one allocated host in {nodes}")
    return matches[0]


class Allocation:
    """The worker's subtree of the job's delegated cgroup v2 hierarchy, which Orbit made for
    it beside its own process's (``delegated.py``), and the Sandboxes reserved in it."""

    def __init__(self, group: Path, gpu_ids: list[str], *, nodes: int = 1, rank: int = 0):
        self.nodes = nodes
        self.rank = rank
        self.group = group
        self.control = group / f"orbit-control-{os.getpid()}"
        self.clients: Path | None = None
        self.enabled: set[str] = set()
        self.cpus = sorted(os.sched_getaffinity(0))
        self.gpus = gpu_ids
        self.steps: dict[str, tuple[Path, set[int], set[str]]] = {}

    def open(self) -> None:
        try:
            if self.group == Path("/sys/fs/cgroup"):
                raise RuntimeError("worker is outside a dedicated job cgroup")
            existing = (self.group / "cgroup.subtree_control").read_text().split()
            available = set((self.group / "cgroup.controllers").read_text().split())
            needed = {"memory", "cpu"} | ({"cpuset"} & available)
            if absent := needed - available:
                raise RuntimeError("unavailable controllers: " + ", ".join(sorted(absent)))
            needed -= set(existing)
            self.control.mkdir()
            # Only move this worker: nothing else of the job is in its subtree. An
            # undelegated site must not silently apply the job's aggregate memory limit to
            # every Sandbox running beside it.
            (self.control / "cgroup.procs").write_text(str(os.getpid()))
            if needed:
                (self.group / "cgroup.subtree_control").write_text(
                    " ".join("+" + name for name in sorted(needed))
                )
                self.enabled = needed
            if self.nodes > 1:
                clients = self.group / f"orbit-clients-{os.getpid()}"
                clients.mkdir()
                self.clients = clients
        except (OSError, RuntimeError) as exc:
            self.close()
            raise RuntimeError(
                f"{self.group}: the job needs delegated cgroup v2 memory and CPU controllers "
                f"for each Sandbox: {exc}"
            ) from exc

    def drain_clients(self) -> None:
        """Remove the control clients' leaf before releasing their Podman store.
        Once rmdir succeeds, a late command cannot enter it or reopen that store."""
        group = self.clients
        if group is None:
            return
        deadline = time.monotonic() + 10
        while True:
            try:
                group.rmdir()
            except OSError as exc:
                if exc.errno != errno.EBUSY or time.monotonic() >= deadline + 5:
                    raise
                if time.monotonic() >= deadline:
                    (group / "cgroup.kill").write_text("1")
                time.sleep(0.05)
            else:
                self.clients = None
                return

    def close(self) -> None:
        self.drain_clients()
        if not self.control.exists():
            return
        # Orbit owns the parent. Restore only controllers enabled by this worker.
        if self.enabled:
            (self.group / "cgroup.subtree_control").write_text(
                " ".join("-" + name for name in sorted(self.enabled))
            )
        if str(os.getpid()) in (self.control / "cgroup.procs").read_text().split():
            # Its parent enables no controller now, so it may hold this process.
            (self.group / "cgroup.procs").write_text(str(os.getpid()))
        # Rootless Podman can leave its namespace keeper alive after store cleanup.
        # Everything still below this private cgroup belongs to this supervisor, never to
        # Orbit, whose process is in a cgroup of its own beside this subtree.
        if "populated 1" in (self.control / "cgroup.events").read_text().splitlines():
            (self.control / "cgroup.kill").write_text("1")
            for _ in range(100):
                if "populated 0" in (self.control / "cgroup.events").read_text().splitlines():
                    break
                time.sleep(0.05)
        self.control.rmdir()

    def launch(self, index: str, request: dict, script: str, log):
        if not self.rank < len(request["nodes"]) <= self.nodes:
            raise RuntimeError("this batch allocation cannot start the requested Sandbox nodes")
        taken_cpus = {cpu for _, cpus, _ in self.steps.values() for cpu in cpus}
        taken_gpus = {gpu for _, _, gpus in self.steps.values() for gpu in gpus}
        cpus = [c for c in self.cpus if c not in taken_cpus][: request["cpus"]]
        gpus = [g for g in self.gpus if g not in taken_gpus][: request["gpus"]]
        if len(cpus) != request["cpus"] or len(gpus) != request["gpus"]:
            raise RuntimeError("the allocation lacks free CPUs or GPUs for this Sandbox")
        limit = self.group / f"orbit-step-{os.getpid()}-{index}"
        limit.mkdir()
        try:
            cpu_list = ",".join(str(c) for c in cpus)
            if (limit / "cpuset.cpus").is_file():
                (limit / "cpuset.cpus").write_text(cpu_list)
            (limit / "cpu.max").write_text(f"{len(cpus) * 100000} 100000")
            (limit / "memory.max").write_text(str(request["memory_mb"] << 20))
            (limit / "memory.swap.max").write_text("0")
            # The child joins the group before it starts Podman, including its gofer and Sentry.
            env = {
                **os.environ,
                "ORBIT_BATCH_STEP_CGROUP": str(limit),
                "ORBIT_BATCH_STEP_GPUS": ",".join(gpus),
                "ORBIT_BATCH_CPUS": cpu_list,
            }
            proc = subprocess.Popen(
                [sys.executable, "-I", script, "start", index],
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        except BaseException:
            limit.rmdir()
            raise
        self.steps[index] = (limit, set(cpus), set(gpus))
        return proc

    def end(self, index: str, counters: Path) -> None:
        group, _, _ = self.steps.pop(index)
        if counters.parent.is_dir():
            counters.write_text((group / "memory.events").read_text())
        if "populated 1" in (group / "cgroup.events").read_text().splitlines():
            (group / "cgroup.kill").write_text("1")
        for _ in range(100):
            try:
                group.rmdir()
                return
            except OSError:
                time.sleep(0.05)
        group.rmdir()


class Delegated:
    def __init__(self, config: dict):
        self.workload_manager = config["workload_manager"]
        self.job = os.environ[config["job_variable"]]
        self.gpu_count = config["gpus"]
        self.cpu_count = config.get("cpus")
        self.podman = config.get("podman") or "podman"
        #: The subtree of the job's cgroup Orbit made for the worker, where it holds an
        #: allocation's Sandboxes; none for an image's preparation.
        self.cgroup = config.get("cgroup")
        self.node = socket.gethostname()
        self.cache = config.get("cache")
        self.nodes = config.get("nodes") or [self.node]
        if "job" in config:
            if config["job"] != self.job:
                raise RuntimeError(f"expected LSF job {config['job']}, got {self.job}")
            self.node = local_node(self.nodes, self.node)
        self.rank = self.nodes.index(self.node)
        if self.rank:
            self.cgroup = os.environ.get("ORBIT_LSF_PEER_CGROUP")
        self.allocation: Allocation | None = None
        self.store_owner = None

    def fail(self, path: Path, reason: str) -> None:
        # Concurrent failures must preserve the first published cause. Publish the full
        # diagnostic atomically before making it visible under the common failure name.
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as stream:
            json.dump(f"rank {self.rank} on {self.node}: {reason}", stream)
        try:
            with contextlib.suppress(FileExistsError):
                os.link(stream.name, path)
        finally:
            os.unlink(stream.name)

    def step_failure(self, box: Path, message: str) -> None:
        log = box / ("step.log" if self.rank == 0 else f"step-{self.rank}.log")
        detail = ""
        if log.is_file():
            with log.open("rb") as stream:
                stream.seek(0, os.SEEK_END)
                stream.seek(max(0, stream.tell() - 2000))
                detail = stream.read().decode(errors="replace").strip()
        self.fail(box / "error", f"{message}: {detail}" if detail else message)

    def done(self, box: Path, code: int) -> None:
        if code and not (box / "error").exists():
            self.step_failure(box, f"Sandbox step exited {code}")
        target = box / "nodes" / str(self.rank) / "done"
        temporary = target.with_suffix(".tmp")
        temporary.write_text(str(code))
        temporary.replace(target)

    def completion(self, box: Path, count: int) -> int | None:
        codes = []
        for rank in range(count):
            directory = box / "nodes" / str(rank)
            if "done" not in os.listdir(directory):
                return None
            codes.append(int((directory / "done").read_text()))
        return next((code for code in codes if code), 0)

    native = staticmethod(native)

    def podman_argv(self, directory: str) -> list[str]:
        # Keep site runtime/storage choices while replacing just its injected container
        # environment. Podman applies CONTAINERS_CONF_OVERRIDE after any CLI modules.
        original = os.environ.setdefault(
            "ORBIT_SITE_CONTAINERS_CONF", os.environ.get("CONTAINERS_CONF_OVERRIDE", "")
        )
        os.environ["CONTAINERS_CONF_OVERRIDE"] = str(Path(directory) / "environment.conf")
        return [self.podman, *(["--module", original] if original else [])]

    def open(self, visible: list[dict]) -> None:
        if not self.cgroup:
            raise RuntimeError("Orbit gave the worker no cgroup to hold Sandboxes in")
        gpus = allocated(visible, self.gpu_count)
        allocation = Allocation(
            Path(self.cgroup), [gpu["id"] for gpu in gpus], nodes=len(self.nodes), rank=self.rank
        )
        if self.cpu_count is not None:
            if len(allocation.cpus) < self.cpu_count:
                raise RuntimeError(
                    f"job requested {self.cpu_count} CPUs, affinity permits {len(allocation.cpus)}"
                )
            allocation.cpus = allocation.cpus[: self.cpu_count]
        allocation.open()
        self.allocation = allocation

    def claim(self, owner: Path) -> None:
        # The supervisor holds this lock until its store is cleaned or the job is killed.
        # Site containers.conf may set env_host=true or name scheduler secrets in env.
        # A Task keeps its image-defined environment, plus values passed by the engine.
        owner.with_name("environment.conf").write_text(
            "[containers]\nenv=[{append=false}]\nenv_host=false\nhttp_proxy=false\n"
        )
        self.store_owner = owner.open("x")
        fcntl.flock(self.store_owner, fcntl.LOCK_EX)
        self.store_owner.write(self.job)
        self.store_owner.flush()

    def abandoned(self, directory: Path) -> list[Path]:
        stale = []
        for store in directory.glob(f"orbit-{self.workload_manager}-*"):
            with contextlib.suppress(FileNotFoundError, BlockingIOError, PermissionError):
                if store.is_symlink() or store.stat().st_uid != os.getuid():
                    continue
                # Allow time for scheduler cleanup after a hard kill and for store setup.
                if time.time() - store.stat().st_mtime < 600:
                    continue
                with (store / "job").open() as owner:
                    fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if owner.read().strip():
                        stale.append(store)
        return stale

    def runtime_available(self, command: list[str], *, sandbox: bool = True) -> None:
        if not shutil.which(self.podman):
            raise RuntimeError(
                f"rootless Podman executable {self.podman!r} is missing on {self.node}"
            )
        for helper in ("slirp4netns", "nsenter") if sandbox else ():
            if not shutil.which(helper):
                raise RuntimeError(f"{helper} is missing on compute node {self.node}")
        subids(command)

    def verify_process(self, pid: int, limit: Path) -> None:
        path = next(
            (
                line[3:]
                for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines()
                if line.startswith("0::")
            ),
            "",
        )
        if not path or not (Path("/sys/fs/cgroup") / path.lstrip("/")).is_relative_to(limit):
            raise RuntimeError(f"Podman process {pid} left the Sandbox resource cgroup {limit}")

    def join(self) -> Path:
        limit = Path(os.environ["ORBIT_BATCH_STEP_CGROUP"])
        (limit / "cgroup.procs").write_text(str(os.getpid()))
        cpus = {int(cpu) for cpu in os.environ["ORBIT_BATCH_CPUS"].split(",")}
        os.sched_setaffinity(0, cpus)
        quota, period = map(int, (limit / "cpu.max").read_text().split())
        if quota != len(cpus) * period:
            raise RuntimeError(f"wrong CPU quota in {limit}")
        self.verify_process(os.getpid(), limit)
        return limit

    def devices(self, visible: list[dict]) -> list[dict]:
        ids = os.environ["ORBIT_BATCH_STEP_GPUS"].split(",")
        by_id = {gpu["id"]: gpu for gpu in visible}
        return [by_id[gpu] for gpu in ids if gpu]
