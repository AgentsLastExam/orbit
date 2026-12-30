"""How a leaf on the Host, Docker's or rootless Podman's, leases the Host's GPUs to its
Sandboxes and shares them by device memory.

A Sandbox takes idle GPUs whole unless the operator enables sharing and the Task
names ``gpu_memory_mb``. Then it shares each GPU with
others that name it too: the Provider admits it where the memory free on the GPU, less what
Orbit's Sandboxes there reserved and do not use yet, leaves its need and a margin for other
tenants' growth, and watches what it uses while a Run holds it, since under runc nothing holds
a process to its share, and under gVisor a failure of nvproxy's accounting could let it pass.
Under Docker the running containers' labels are the record of what Orbit holds, and a
process's cgroup names the container that holds it; under Podman the records of its store
are, and each names its Sentry's PID. The Host's ``nvidia-smi`` lists every process that uses
a GPU by its Host PID. This module reads and decides; the Provider acts.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import logging
import os
import re
import shutil
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from orbit.core.capability import GpuModel, accepts_model
from orbit.core.errors import ProviderCapabilityError, ProviderCapacityError, ProviderStartError
from orbit.core.sandbox import GpuDevice
from orbit.core.taskspec import Resources
from orbit.run.gpu import GpusBusy, normalize_nvidia_uuid, parse_nvidia_smi
from orbit.run.process import run

__all__ = [
    "HOST_QUERY",
    "KILL",
    "WATCH_SEC",
    "GpuProcess",
    "Holder",
    "Overrun",
    "Watchdog",
    "Watched",
    "admit",
    "busy_gpus",
    "compute_apps",
    "eligible",
    "host_gpus",
    "host_process",
    "locked",
    "models",
    "most",
    "overruns",
    "parse_host_gpus",
    "read_processes",
    "reserve",
]

_log = logging.getLogger(__name__)

PROC = Path("/proc")
#: What the Host's ``nvidia-smi`` reports of each of its GPUs.
HOST_QUERY = "index,uuid,name,pci.bus_id,driver_version,memory.total,memory.reserved,memory.free"
#: How often the watchdog reads what each process uses of each GPU: NVML has no event for it.
WATCH_SEC = 5.0
#: Run by ``sh`` in a helper container that joins a runc Sandbox's PID namespace: kills the
#: process ``$1`` of that namespace, unless it started at another time than ``$2``
#: (``/proc/<pid>/stat`` field 22, in clock ticks since boot) and so is another process. Its
#: ``/proc`` is that namespace's; nothing in the Sandbox runs, so nothing there can stop it.
KILL = """
stat=$(cat "/proc/$1/stat") || exit 3
pid=$1 started=$2
set -- ${stat##*")"}
if [ "${20}" != "$started" ]; then
    echo "process $pid is no longer the one that used the GPU" >&2
    exit 4
fi
kill -KILL "$pid"
"""
#: A process's cgroup under Docker: ``docker-<id>.scope`` with the systemd cgroup driver,
#: rootful or rootless, and ``/docker/<id>`` with cgroupfs.
_CONTAINER = re.compile(r"/docker[-/]([0-9a-f]{64})(?:\.scope)?(?=/|$)", re.MULTILINE)


@dataclass(frozen=True)
class Holder:
    """A running Orbit Sandbox that holds GPUs, as its container's labels or its record say."""

    container: str
    """Its container's ID under Docker, its record's under Podman."""
    name: str
    gpus: tuple[str, ...]
    memory_mb: int | None
    """What it reserved on each GPU, which it shares; None when it holds them whole."""


@dataclass(frozen=True)
class GpuProcess:
    """A process that uses a GPU, as the Host's ``nvidia-smi`` and ``/proc`` show it: under
    runc an application's, under gVisor a whole sandbox's Sentry."""

    pid: int
    """Its PID on the Host."""
    gpu: str
    used_mb: int
    container: str
    """The ID of the container whose cgroup holds it."""
    started: str
    """When it started, in clock ticks since boot: a PID reused later names another."""
    inner_pid: int
    """Its PID in the container's PID namespace."""
    name: str


@dataclass(frozen=True)
class Overrun:
    """A Sandbox that uses more device memory on a GPU than it reserved."""

    gpu: str
    used_mb: int
    processes: tuple[GpuProcess, ...]
    """Its processes on that GPU."""


@dataclass(frozen=True)
class Watched:
    """A Sandbox the watchdog watches."""

    container: str
    """Its container's ID."""
    memory_mb: int
    """What it reserved on each GPU."""
    act: Callable[[Overrun], Awaitable[None]]
    """Acts on an overrun of it."""


def _mib(value: str) -> int | None:
    """A memory column of nvidia-smi's, which says ``[N/A]`` where it is not supported."""
    value = value.strip()
    return int(value) if value.isdigit() else None


def parse_host_gpus(output: str, *, recovery: bool = False) -> dict[int, GpuDevice]:
    """The Host's GPUs by index, from ``nvidia-smi`` reporting :data:`HOST_QUERY`."""
    devices: dict[int, GpuDevice] = {}
    unavailable: dict[int, str] = {}
    for line in output.splitlines():
        if not line.strip():
            continue
        try:
            raw_index, device_row = line.split(",", 1)
            index = int(raw_index.strip())
            if recovery:
                device_row, action = device_row.rsplit(",", 1)
                if action.strip() not in {"None", "[N/A]", "N/A"}:
                    unavailable[index] = action.strip()
            device_row, total, reserved, free = device_row.rsplit(",", 3)
        except ValueError as exc:
            raise ProviderCapabilityError(
                f"could not parse nvidia-smi's GPU row: {line!r}"
            ) from exc
        if index < 0 or index in devices:
            raise ProviderCapabilityError(f"invalid or duplicate nvidia-smi GPU index: {index}")
        devices[index] = parse_nvidia_smi(device_row)[0].model_copy(
            update={
                "memory_total_mb": _mib(total),
                "memory_reserved_mb": _mib(reserved),
                "memory_free_mb": _mib(free),
            }
        )
    if not devices:
        raise ProviderCapabilityError("nvidia-smi reported no physical GPUs")
    for index, action in unavailable.items():
        device = devices.pop(index)
        _log.warning("Skipping GPU %s (%s), recovery action: %s", index, device.id, action)
    if not devices:
        raise ProviderCapabilityError(f"all GPUs require recovery: {unavailable}")
    return devices


async def host_gpus(*, healthy_only: bool = False) -> dict[int, GpuDevice]:
    """The Host's GPUs by index, as its ``nvidia-smi`` reports them now."""
    if shutil.which("nvidia-smi") is None:
        raise ProviderCapabilityError("nvidia-smi is not installed on the Host")

    async def query(fields: str) -> tuple[int, str, str]:
        return await run(
            "nvidia-smi", f"--query-gpu={fields}", "--format=csv,noheader,nounits", timeout=30
        )

    fields = HOST_QUERY + ",gpu_recovery_action" if healthy_only else HOST_QUERY
    code, stdout, stderr = await query(fields)
    if (
        code
        and healthy_only
        and 'Field "gpu_recovery_action" is not a valid field' in stdout + stderr
    ):
        # Older drivers can still prove readiness by computing inside the Sandbox.
        healthy_only = False
        code, stdout, stderr = await query(HOST_QUERY)
    if code:
        raise ProviderCapabilityError(f"host nvidia-smi failed: {(stderr or stdout).strip()}")
    return parse_host_gpus(stdout, recovery=healthy_only)


def eligible(
    host: Mapping[int, GpuDevice],
    configured: Sequence[int],
    resources: Resources,
    *,
    leaf: str,
    margin_mb: int = 0,
) -> tuple[str, ...]:
    """The UUIDs of the ``host`` GPUs the Task accepts, among the ``configured`` indices the
    ``leaf`` may lease or, when none are configured, among all of them."""
    indices = tuple(configured) or tuple(sorted(host))
    unknown = sorted(set(indices) - set(host))
    if unknown:
        raise ProviderCapabilityError(
            f"configured {leaf} GPU indices were not discovered: "
            + ", ".join(str(index) for index in unknown)
        )
    found = tuple(
        host[index].id
        for index in indices
        if accepts_model(resources.gpu_types, host[index].model)
        and (
            resources.gpu_memory_mb is None
            or (capacity := most(host[index], margin_mb)) is None
            or capacity >= resources.gpu_memory_mb
        )
    )
    if len(found) < resources.gpus:
        usable = Counter(host[index].model for index in indices)
        kind = f" of gpu_types {list(resources.gpu_types)}" if resources.gpu_types else ""
        size = f" with {resources.gpu_memory_mb} MiB each" if resources.gpu_memory_mb else ""
        raise ProviderCapabilityError(
            f"the Task needs {resources.gpus} GPUs{kind}{size}; "
            f"{leaf} may use " + ", ".join(f"{count} {model}" for model, count in usable.items())
        )
    return found


def most(device: GpuDevice, margin_mb: int) -> int | None:
    """The most a Sandbox is admitted with on ``device`` when nothing else uses it: its
    total less any reported driver reserve and the sharing margin, if enabled.
    None where nvidia-smi does not report the total."""
    total, reserved = device.memory_total_mb, device.memory_reserved_mb
    if total is None:
        return None
    return max(total - (reserved or 0) - margin_mb, 1)


def models(
    host: Mapping[int, GpuDevice], configured: Sequence[int], margin_mb: int
) -> tuple[GpuModel, ...]:
    """The models of the ``host`` GPUs among the ``configured`` indices, all where none are,
    each with the most a shared Sandbox is admitted with on an empty GPU of it, so that
    selection accepts no need admission never could."""
    return tuple(
        dict.fromkeys(
            GpuModel(name=host[index].model, memory_mb=most(host[index], margin_mb))
            for index in (tuple(configured) or tuple(host))
            if index in host
        )
    )


def host_process(pid: int, gpu: str, used_mb: int, proc: Path = PROC) -> GpuProcess | None:
    """Process ``pid`` as ``/proc`` shows it now, when a Docker container holds it; None for a
    process outside every container, or one that has ended."""
    directory = proc / str(pid)
    try:
        cgroup = (directory / "cgroup").read_text()
        stat = (directory / "stat").read_text()
        status = (directory / "status").read_text()
        name = (directory / "comm").read_text().strip()
    except OSError:
        return None
    container = _CONTAINER.search(cgroup)
    namespaced = [line.split()[1:] for line in status.splitlines() if line.startswith("NSpid:")]
    if container is None or not namespaced or not namespaced[0]:
        return None
    return GpuProcess(
        pid=pid,
        gpu=gpu,
        used_mb=used_mb,
        container=container[1],
        started=stat[stat.rindex(")") + 2 :].split()[19],
        # A runc Sandbox cannot nest a PID namespace of its own, so the innermost is its own.
        inner_pid=int(namespaced[0][-1]),
        name=name,
    )


async def busy_gpus() -> frozenset[str]:
    """Include compute contexts with no reported memory or locally visible PID."""
    code, output, stderr = await run(
        "nvidia-smi", "--query-compute-apps=gpu_uuid", "--format=csv,noheader", timeout=30
    )
    if code:
        raise ProviderStartError(f"could not check for idle GPUs: {stderr.strip()}")
    try:
        return frozenset(normalize_nvidia_uuid(row) for row in output.splitlines() if row.strip())
    except ValueError as error:
        raise ProviderStartError(f"could not check for idle GPUs: {error}") from error


async def compute_apps() -> list[tuple[int, int, str]]:
    """Every process that uses a GPU, by the Host's ``nvidia-smi``, which lists every user's,
    one row per process and GPU: its Host PID, the MiB it uses and the GPU's UUID. A row whose
    memory it does not report is left out."""
    code, output, stderr = await run(
        "nvidia-smi",
        "--query-compute-apps=pid,used_memory,gpu_uuid",
        "--format=csv,noheader,nounits",
        timeout=30,
    )
    if code != 0:
        raise ProviderStartError(f"nvidia-smi could not list the GPUs' processes: {stderr}")
    found: list[tuple[int, int, str]] = []
    for line in output.splitlines():
        if not line.strip():
            continue
        pid, used, gpu = (field.strip() for field in line.split(","))
        if used.isdigit():
            found.append((int(pid), int(used), normalize_nvidia_uuid(gpu)))
    return found


async def read_processes(proc: Path = PROC) -> list[GpuProcess]:
    """Every process in a Docker container that uses a GPU (:func:`compute_apps`)."""
    return [
        process
        for pid, used, gpu in await compute_apps()
        if (process := host_process(pid, gpu, used, proc))
    ]


@contextlib.asynccontextmanager
async def locked(path: Path) -> AsyncIterator[None]:
    """Hold the lock file at ``path``, which every Orbit process of every user that admits
    Sandboxes through one Docker daemon takes, from reading what is free until Docker has
    started the Sandbox that takes it, so two Sandboxes never take the same memory."""
    descriptor = _open_lock(path)
    try:
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(0.1)
        yield
    finally:
        os.close(descriptor)  # which releases the lock


def _open_lock(path: Path) -> int:
    """The lock file at ``path``, read-only, which flock needs no more than.

    One that exists is opened without ``O_CREAT``: ``fs.protected_regular`` refuses that on
    another user's file in a sticky directory such as ``/tmp``. One that does not is created
    readable by every user, whatever the umask; when another process creates it first, it is
    opened as theirs.
    """
    while True:
        try:
            return os.open(path, os.O_RDONLY)
        except FileNotFoundError:
            pass
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            continue
        os.fchmod(descriptor, 0o644)
        return descriptor


async def reserve(
    check: Callable[[], Awaitable[tuple[GpuDevice, ...]]],
    *,
    whole: bool,
    candidates: tuple[str, ...],
) -> tuple[GpuDevice, ...]:
    """Called under the admission lock. Leave a read-only probe for the local queue."""
    try:
        return await check()
    except ProviderCapacityError as error:
        if not whole:
            raise
        raise GpusBusy(str(error), check, candidates) from error


def admit(
    devices: Sequence[tuple[int, GpuDevice]],
    holders: Sequence[Holder],
    in_use: Mapping[tuple[str, str], int],
    *,
    count: int,
    memory_mb: int | None,
    margin_mb: int,
    busy: frozenset[str] = frozenset(),
) -> tuple[GpuDevice, ...]:
    """The ``count`` GPUs of ``devices``, each given by index as ``nvidia-smi`` reports it
    now, that a Sandbox needing ``memory_mb`` on each takes, those with the most headroom
    first.

    A whole lease needs a GPU with no Orbit holder or compute process. A share takes a GPU
    no Orbit Sandbox holds whole, whose headroom leaves it ``memory_mb`` and ``margin_mb``: the
    memory free there less what each Orbit Sandbox sharing it reserved and does not use yet,
    ``in_use`` by its holder's container and the GPU, as what it uses is no longer free. Too
    few refuses the Sandbox, naming each GPU and why.
    """
    if len(devices) < count:
        raise ProviderCapabilityError(
            f"the Sandbox needs {count} GPUs but only {len(devices)} candidates are still visible"
        )
    admissible: list[tuple[int | None, int, GpuDevice]] = []
    considered: list[str] = []
    for index, device in devices:
        whole = [held.name for held in holders if device.id in held.gpus and not held.memory_mb]
        sharing = [held for held in holders if device.id in held.gpus and held.memory_mb]
        reserved = sum(
            max(0, (held.memory_mb or 0) - in_use.get((held.container, device.id), 0))
            for held in sharing
        )
        free = device.memory_free_mb
        headroom = None if free is None else free - reserved
        label = f"GPU {index} ({device.id})"
        if whole:
            considered.append(f"{label}: {', '.join(whole)} holds it whole")
        elif memory_mb is None and sharing:
            considered.append(f"{label}: {', '.join(held.name for held in sharing)} share it")
        elif device.id in busy:
            considered.append(f"{label}: active compute process")
        elif memory_mb is not None and headroom is None:
            considered.append(f"{label}: nvidia-smi reports no free memory")
        elif memory_mb is not None and headroom is not None and headroom < memory_mb + margin_mb:
            considered.append(
                f"{label}: {free} MiB free, {reserved} MiB of it reserved by Orbit Sandboxes "
                f"that do not use it yet, so {headroom} MiB of headroom"
            )
        else:
            admissible.append((headroom, index, device))
            considered.append(
                f"{label}: eligible"
                + (f" with {headroom} MiB of headroom" if headroom is not None else "")
            )
    admissible.sort(key=lambda item: (item[0] is None, -(item[0] or 0), item[1]))
    if len(admissible) < count:
        plural = "s" if count > 1 else ""
        wanted = (
            f"{count} GPU{plural} no Orbit Sandbox holds"
            if memory_mb is None
            else f"{memory_mb} MiB on each of {count} GPU{plural}, and a margin of {margin_mb} MiB"
        )
        raise ProviderCapacityError(
            f"the Sandbox needs {wanted}; of the GPUs it may take here: " + "; ".join(considered)
        )
    return tuple(device for _, _, device in admissible[:count])


def overruns(
    processes: Sequence[GpuProcess], reserved: dict[str, int]
) -> list[tuple[str, Overrun]]:
    """Each Sandbox, by the ID of its container, that uses more than it ``reserved`` on a GPU,
    with what it uses there. A share holds every CUDA context, and the driver's own memory
    for a context is in no process's row, so the rows' sum is compared with the share."""
    found: dict[tuple[str, str], list[GpuProcess]] = {}
    for process in processes:
        if process.container in reserved:
            found.setdefault((process.container, process.gpu), []).append(process)
    return [
        (container, Overrun(gpu, used, tuple(those)))
        for (container, gpu), those in found.items()
        if (used := sum(process.used_mb for process in those)) > reserved[container]
    ]


class Watchdog:
    """Every :data:`WATCH_SEC` while it watches any Sandbox, reads what each process uses of
    each GPU, and has each Sandbox that uses more than it reserved act, all at once.

    One task serves every Sandbox of the Provider that owns it, and ends when it watches none.
    A Sandbox stays watched until its Provider unwatches it.
    """

    def __init__(self) -> None:
        self._watched: dict[str, Watched] = {}
        self._task: asyncio.Task[None] | None = None

    def watch(self, watched: Watched) -> None:
        self._watched[watched.container] = watched
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._poll())

    def unwatch(self, container: str) -> None:
        self._watched.pop(container, None)

    async def check(self) -> None:
        """Look once, and have each Sandbox past what it reserved act, concurrently, so one
        slow action delays no other."""
        reserved = {container: watched.memory_mb for container, watched in self._watched.items()}
        if not reserved:
            return
        found = overruns(await read_processes(), reserved)
        acting = [watched.act(overrun) for container, overrun in found
                  if (watched := self._watched.get(container)) is not None]  # fmt: skip
        for outcome in await asyncio.gather(*acting, return_exceptions=True):
            if isinstance(outcome, Exception):
                raise outcome

    async def _poll(self) -> None:
        """Look until nothing is watched, warning once when looks start to fail and once
        when they work again."""
        failing = False
        while self._watched:
            await asyncio.sleep(WATCH_SEC)
            try:
                await self.check()
            except Exception:
                if not failing:
                    _log.warning(
                        "the GPU memory watchdog cannot look; it goes on trying", exc_info=True
                    )
                failing = True
                continue
            if failing:
                _log.warning("the GPU memory watchdog looks again")
            failing = False
