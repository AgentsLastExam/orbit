"""The worker's helper where the workload manager delegates the job's cgroup rather than
starting steps, as PBS Pro, LSF and a Kubernetes Job's Pod do, staged beside it: one node,
whose Sandboxes it holds each to its share of the job in a cgroup of its own, or, where the
job's cgroup is not delegated (``sandbox_cgroups = "job"``), to CPUs of its own in the job's."""

from __future__ import annotations

import contextlib
import ctypes
import fcntl
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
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


class Allocation:
    """The worker's subtree of the job's delegated cgroup v2 hierarchy, which Orbit made for
    it beside its own process's (``delegated.py``), and the Sandboxes reserved in it."""

    def __init__(self, group: Path, gpu_ids: list[str]):
        self.group = group
        self.control = group / f"orbit-control-{os.getpid()}"
        self.enabled: set[str] = set()
        self.cpus = sorted(os.sched_getaffinity(0))
        #: Whether each Sandbox is pinned to its CPUs, which only a job that sees no more
        #: CPUs than it holds can do.
        self.pinned = True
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
        except (OSError, RuntimeError) as exc:
            self.close()
            raise RuntimeError(
                f"{self.group}: the job needs delegated cgroup v2 memory and CPU controllers "
                f"for each Sandbox: {exc}"
            ) from exc

    def close(self) -> None:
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
        cpus, gpus = self.free(request)
        limit = self.group / f"orbit-step-{os.getpid()}-{index}"
        limit.mkdir()
        try:
            cpu_list = ",".join(str(c) for c in cpus) if self.pinned else ""
            if cpu_list and (limit / "cpuset.cpus").is_file():
                (limit / "cpuset.cpus").write_text(cpu_list)
            (limit / "cpu.max").write_text(f"{len(cpus) * 100000} 100000")
            (limit / "memory.max").write_text(str(request["memory_mb"] << 20))
            (limit / "memory.swap.max").write_text("0")
            # The child joins the group before it starts Podman, including its gofer and Sentry.
            return self.step(index, script, log, limit, cpus, gpus)
        except BaseException:
            limit.rmdir()
            raise

    def free(self, request: dict) -> tuple[list[int], list[str]]:
        """The CPUs and GPUs no running Sandbox holds, as many as ``request`` asks for."""
        if len(request["nodes"]) != 1:
            raise RuntimeError("this batch allocation can start only a single-node Sandbox")
        taken_cpus = {cpu for _, cpus, _ in self.steps.values() for cpu in cpus}
        taken_gpus = {gpu for _, _, gpus in self.steps.values() for gpu in gpus}
        cpus = [c for c in self.cpus if c not in taken_cpus][: request["cpus"]]
        gpus = [g for g in self.gpus if g not in taken_gpus][: request["gpus"]]
        if len(cpus) != request["cpus"] or len(gpus) != request["gpus"]:
            raise RuntimeError("the allocation lacks free CPUs or GPUs for this Sandbox")
        return cpus, gpus

    def step(self, index: str, script: str, log, group: Path, cpus: list[int], gpus: list[str]):
        """Start the Sandbox ``index`` in ``group``, on ``cpus`` and ``gpus``."""
        env = {
            **os.environ,
            "ORBIT_BATCH_STEP_CGROUP": str(group),
            "ORBIT_BATCH_STEP_GPUS": ",".join(gpus),
            "ORBIT_BATCH_CPUS": ",".join(str(c) for c in cpus) if self.pinned else "",
        }
        proc = subprocess.Popen(
            [sys.executable, "-I", script, "start", index],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        self.steps[index] = (group, set(cpus), set(gpus))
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


class SharedAllocation(Allocation):
    """A job whose cgroup is not delegated (``sandbox_cgroups = "job"``): each Sandbox has
    CPUs and GPUs of its own but runs in the job's cgroup, ``group``, whose memory limit alone
    holds them all."""

    def open(self) -> None:
        if not self.pinned:
            raise RuntimeError(
                'sandbox_cgroups = "job" needs a job that sees only its own CPUs, to pin '
                "each Sandbox to its share of them"
            )

    def close(self) -> None:
        pass

    def launch(self, index: str, request: dict, script: str, log):
        cpus, gpus = self.free(request)
        return self.step(index, script, log, self.group, cpus, gpus)

    def end(self, index: str, counters: Path) -> None:
        """Job-wide OOM counters cannot identify which Sandbox lost a process."""
        self.steps.pop(index)


def process_cgroup(pid: int | str = "self") -> Path:
    for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
        if line.startswith("0::"):
            return Path("/sys/fs/cgroup") / line[3:].lstrip("/")
    raise RuntimeError(f"process {pid} is outside a cgroup v2 hierarchy")


def host_has_swap() -> bool:
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("SwapTotal:"):
            return int(line.split()[1]) > 0
    raise RuntimeError("/proc/meminfo does not report SwapTotal")


def names_job(name: str, manager: str, job: str) -> bool:
    """Recognize a scheduler job boundary above its individual task cgroups."""
    if name == job and not job.isdecimal():
        return True
    if manager == "pbs":
        # A PBS cgroup hook may put the systemd-escaped job ID in a slice name.
        name = re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: chr(int(m[1], 16)), name)
        return name == f"pbspro-{job}.slice"
    # LSF appends the PID and timestamp to the job ID on some sites.
    return re.fullmatch(rf"job\.{re.escape(job)}(?:\.[0-9]+\.[0-9]+)?", name) is not None


def job_memory_cgroup(own: Path, memory_mb: int, manager: str, job: str) -> Path:
    """Use the effective hard limit if it belongs to the job. A directly capped entry cgroup
    may have any name. For a cap above it, establish a job boundary before accepting it."""
    limits: dict[Path, int] = {}
    for each in (own, *own.parents):
        limit = each / "memory.max"
        if limit.is_file() and (value := limit.read_text().strip()) != "max":
            limits[each] = int(value)
    if not limits:
        raise RuntimeError(f'{own}: sandbox_cgroups = "job" needs a cgroup memory limit')
    group, cap = min(limits.items(), key=lambda item: item[1])
    if cap != memory_mb << 20:
        raise RuntimeError(
            f"{group}: effective memory.max is {cap} bytes for a job granted {memory_mb} MiB"
        )
    if group != own and not any(names_job(p.name, manager, job) for p in (group, *group.parents)):
        raise RuntimeError(
            f"{own}: cannot identify {group} as part of {manager} job {job}; "
            "set memory.max on the job's entry cgroup or a parent identifiable by its job ID"
        )
    # runsc reads this directory's swap setting when it opens its enclosing memory cgroup.
    swap = group / "memory.swap.max"
    if (not swap.is_file() or swap.read_text().strip() != "0") and host_has_swap():
        raise RuntimeError(f"{group}: a job on a node with swap needs memory.swap.max = 0")
    return group


#: The worker's stand-in for Podman, staged beside it for ``podman_stand_in``.
STAND_IN = "podman_stand_in.py"
#: What the stand-in runs on a node; a Sandbox's network needs pasta and ip too.
STAND_IN_TOOLS = ("newuidmap", "newgidmap", "nsenter", "mount", "crun", "tar")


class Delegated:
    def __init__(self, config: dict):
        self.workload_manager = config["workload_manager"]
        self.job = os.environ[config["job_variable"]]
        self.gpu_count = config["gpus"]
        self.cpu_count = config.get("cpus")
        self.memory_mb = config.get("memory_mb")
        self.podman = config.get("podman") or "podman"
        self.stand_in = config.get("podman_stand_in", False)
        self.sandbox_cgroups = config.get("sandbox_cgroups", "delegated")
        #: The subtree of the job's cgroup Orbit made for the worker, where it holds an
        #: allocation's Sandboxes; none for an image's preparation.
        self.cgroup = config.get("cgroup")
        self.node = socket.gethostname()
        self.allocation: Allocation | None = None
        self.store_owner = None

    native = staticmethod(native)

    def podman_argv(self, directory: str) -> list[str]:
        if self.stand_in:
            return [sys.executable, "-I", str(Path(__file__).with_name(STAND_IN))]
        # Keep site runtime/storage choices while replacing just its injected container
        # environment. Podman applies CONTAINERS_CONF_OVERRIDE after any CLI modules.
        original = os.environ.setdefault(
            "ORBIT_SITE_CONTAINERS_CONF", os.environ.get("CONTAINERS_CONF_OVERRIDE", "")
        )
        os.environ["CONTAINERS_CONF_OVERRIDE"] = str(Path(directory) / "environment.conf")
        return [self.podman, *(["--module", original] if original else [])]

    def open(self, visible: list[dict]) -> None:
        gpus = [gpu["id"] for gpu in allocated(visible, self.gpu_count)]
        if self.sandbox_cgroups == "job":
            job = self.job
            if self.workload_manager == "lsf" and job.isdecimal():
                index = os.environ.get("LSB_JOBINDEX", "0")
                if index != "0":
                    job = f"{job}[{index}]"
            group = job_memory_cgroup(process_cgroup(), self.memory_mb, self.workload_manager, job)
            allocation = SharedAllocation(group, gpus)
        elif self.cgroup:
            allocation = Allocation(Path(self.cgroup), gpus)
        else:
            raise RuntimeError("Orbit gave the worker no cgroup to hold Sandboxes in")
        if self.cpu_count is not None:
            if len(allocation.cpus) < self.cpu_count:
                raise RuntimeError(
                    f"job requested {self.cpu_count} CPUs, affinity permits {len(allocation.cpus)}"
                )
            # A job that sees more CPUs than it holds, as a Pod does without Kubernetes'
            # static CPU manager, pins none: other jobs share them, and its quota holds it.
            allocation.pinned = len(allocation.cpus) == self.cpu_count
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
        if self.stand_in:
            for tool in (*STAND_IN_TOOLS, *(("pasta", "ip") if sandbox else ())):
                if not shutil.which(tool):
                    raise RuntimeError(f"{tool} is missing on compute node {self.node}")
            subids(command)
            return
        if not shutil.which(self.podman):
            raise RuntimeError(
                f"rootless Podman executable {self.podman!r} is missing on {self.node}"
            )
        for helper in ("slirp4netns", "nsenter") if sandbox else ():
            if not shutil.which(helper):
                raise RuntimeError(f"{helper} is missing on compute node {self.node}")
        subids(command)

    def verify_process(self, pid: int, limit: Path) -> None:
        if not process_cgroup(pid).is_relative_to(limit):
            raise RuntimeError(f"Podman process {pid} left the Sandbox resource cgroup {limit}")

    def join(self) -> Path:
        limit = Path(os.environ["ORBIT_BATCH_STEP_CGROUP"])
        if self.sandbox_cgroups == "job":
            os.sched_setaffinity(0, {int(cpu) for cpu in os.environ["ORBIT_BATCH_CPUS"].split(",")})
            return limit
        (limit / "cgroup.procs").write_text(str(os.getpid()))
        if pinned := os.environ["ORBIT_BATCH_CPUS"]:
            cpus = {int(cpu) for cpu in pinned.split(",")}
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
