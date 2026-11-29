"""The machine GCE gives a Sandbox: its machine type, GPUs, boot disk type and network
interface, chosen from the Task's resources and operating system.

A Sandbox without GPUs gets an N2 custom machine of its CPUs and memory, each rounded up to
what N2 offers. One with GPUs gets a machine of the series that carries their model: T4s on
an N1 custom machine of its CPUs and memory, rounded up as N1 offers them, the others on the
smallest predefined machine of the series with exactly its GPU count and at least its CPUs
and memory. Either may give more than the Task declares. Only on-demand machines are chosen,
never Spot or Flex-start. A build VM that installs a GPU driver gets, of each model it may
be built on, the fewest GPUs GCE attaches (``build_machines``).

The rules are Google's (Compute Engine documentation: custom machine types, GPU machine
types, accelerator-optimized machines, the machine series comparison, Windows OS details),
with each predefined shape as ``gcloud compute machine-types list`` reports it.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterable
from dataclasses import dataclass

from orbit.core.capability import GpuModel, accepts_model
from orbit.core.errors import ProviderCapabilityError
from orbit.core.taskspec import OperatingSystem, Resources

__all__ = [
    "GPUS",
    "GceGpu",
    "GceMachine",
    "MachineSeries",
    "Shape",
    "build_machines",
    "machines_for",
    "offered_gpus",
]

#: GCE sizes custom machines' memory in steps of this many MB.
_MEMORY_STEP_MB = 256


@dataclass(frozen=True)
class MachineSeries:
    """A GCE machine series, and what an instance of it needs."""

    name: str
    boot_disk_type: str
    """The disk type its boot disk is created as: ``pd-balanced``, or ``hyperdisk-balanced``
    where the series takes no Persistent Disk."""
    requires_gvnic: bool
    """Whether its network interface must be gVNIC; the others take VirtIO-Net too."""
    runs_windows: bool
    """Whether Windows 10, the Windows Orbit's images run, runs on it."""


@dataclass(frozen=True)
class Shape:
    """A predefined machine type."""

    machine_type: str
    cpus: int
    memory_mb: int
    gpus: int


@dataclass(frozen=True)
class GceGpu:
    """A GPU model GCE attaches, on the one series Orbit asks for it on."""

    model: str
    """As ``nvidia-smi`` names it, which a Task's ``gpu_types`` accept."""
    memory_mb: int
    """Its device memory, ``nvidia-smi``'s ``memory.total``, in MiB."""
    accelerator: str
    """GCE's accelerator type."""
    workstation_accelerator: str | None
    """Its NVIDIA RTX Virtual Workstation (vWS) variant, which a Windows desktop needs: with
    the plain type Windows gets no display mode above 1366x768. None where GCE has none."""
    series: MachineSeries
    shapes: tuple[Shape, ...]
    """The series' on-demand predefined machine types; empty for a custom series."""

    @property
    def gpu_model(self) -> GpuModel:
        """The model as a capability profile lists it."""
        return GpuModel(name=self.model, memory_mb=self.memory_mb)

    @property
    def fewest(self) -> int:
        """The fewest of it GCE attaches to one on-demand machine: one, or eight for H100s."""
        return min((shape.gpus for shape in self.shapes), default=1)


@dataclass(frozen=True)
class GceMachine:
    """What to ask GCE for."""

    machine_type: str
    cpus: int
    memory_mb: int
    series: MachineSeries
    gpu: GceGpu | None
    gpus: int
    guest_accelerator: str | None
    """The accelerator type the instance names in ``guestAccelerators``, ``gpus`` of it; None
    where its machine type brings its GPUs as they are."""
    surplus: str | None
    """What it gives beyond the Task's CPUs and memory, which a predefined machine may and
    the allocation records; None when it gives exactly those."""


N2 = MachineSeries("N2", "pd-balanced", requires_gvnic=False, runs_windows=True)
N1 = MachineSeries("N1", "pd-balanced", requires_gvnic=False, runs_windows=True)
G2 = MachineSeries("G2", "pd-balanced", requires_gvnic=False, runs_windows=True)
G4 = MachineSeries("G4", "hyperdisk-balanced", requires_gvnic=True, runs_windows=False)
A2_STANDARD = MachineSeries("A2 Standard", "pd-balanced", requires_gvnic=False, runs_windows=True)
A2_ULTRA = MachineSeries("A2 Ultra", "pd-balanced", requires_gvnic=False, runs_windows=True)
A3_HIGH = MachineSeries("A3 High", "pd-balanced", requires_gvnic=True, runs_windows=False)


def _shapes(series: str, *shapes: tuple[str, int, int, int]) -> tuple[Shape, ...]:
    """``(suffix, cpus, memory in MB, GPUs)`` per machine type of ``series``, smallest first."""
    return tuple(Shape(f"{series}-{suffix}", *rest) for suffix, *rest in shapes)


#: Every model, cheapest first by an on-demand GPU's price with its smallest machine, which
#: is the order a Task that names no model is offered them in.
GPUS = (
    GceGpu("Tesla T4", 15360, "nvidia-tesla-t4", "nvidia-tesla-t4-vws", N1, ()),
    GceGpu(
        "NVIDIA L4",
        23034,
        "nvidia-l4",
        "nvidia-l4-vws",
        G2,
        _shapes(
            "g2-standard",
            ("4", 4, 16384, 1),
            ("8", 8, 32768, 1),
            ("12", 12, 49152, 1),
            ("16", 16, 65536, 1),
            ("24", 24, 98304, 2),
            ("32", 32, 131072, 1),
            ("48", 48, 196608, 4),
            ("96", 96, 393216, 8),
        ),
    ),
    GceGpu(
        "NVIDIA A100-SXM4-40GB",
        40960,
        "nvidia-tesla-a100",
        None,
        A2_STANDARD,
        _shapes(
            "a2",
            ("highgpu-1g", 12, 87040, 1),
            ("highgpu-2g", 24, 174080, 2),
            ("highgpu-4g", 48, 348160, 4),
            ("highgpu-8g", 96, 696320, 8),
            ("megagpu-16g", 96, 1392640, 16),
        ),
    ),
    GceGpu(
        "NVIDIA RTX PRO 6000 Blackwell Server Edition",
        97887,
        "nvidia-rtx-pro-6000",
        "nvidia-rtx-pro-6000-vws",
        G4,
        # g4-standard-6, -12 and -24 hold a fraction of one GPU, which a Task never asks for.
        _shapes(
            "g4-standard",
            ("48", 48, 184320, 1),
            ("96", 96, 368640, 2),
            ("192", 192, 737280, 4),
            ("384", 384, 1474560, 8),
        ),
    ),
    GceGpu(
        "NVIDIA A100-SXM4-80GB",
        81920,
        "nvidia-a100-80gb",
        None,
        A2_ULTRA,
        _shapes(
            "a2-ultragpu",
            ("1g", 12, 174080, 1),
            ("2g", 24, 348160, 2),
            ("4g", 48, 696320, 4),
            ("8g", 96, 1392640, 8),
        ),
    ),
    GceGpu(
        "NVIDIA H100 80GB HBM3",
        81559,
        "nvidia-h100-80gb",
        None,
        A3_HIGH,
        # a3-highgpu-1g, -2g and -4g are Spot or Flex-start only.
        _shapes("a3-highgpu", ("8g", 208, 1916928, 8)),
    ),
)

#: N2 custom machines: 2 to 32 vCPUs in steps of 2, 36 to 80 in steps of 4; 0.5 to 8 GB a
#: vCPU, and up to 864 GB in all as extended memory.
_N2_MAX_CPUS = 80
_N2_MEMORY_PER_CPU_MB = (512, 8192)
_N2_EXTENDED_MEMORY_MB = 884736
#: N1 custom machines: 1 vCPU or an even number up to 96; 0.9 GB a vCPU (1 GB with one or
#: two) to 6.5 GB, and more as extended memory, up to what its T4s allow.
_N1_MAX_MEMORY_PER_CPU_MB = 6656
#: What an N1 machine with this many T4s holds at most: vCPUs and memory in MB.
_T4_LIMITS = {1: (48, 319488), 2: (48, 319488), 4: (96, 638976)}


def offered_gpus(operating_system: OperatingSystem) -> tuple[GceGpu, ...]:
    """The models a Sandbox of ``operating_system`` may get, in ``GPUS``' order."""
    return tuple(gpu for gpu in GPUS if not _unoffered(gpu, operating_system))


def machines_for(resources: Resources, operating_system: OperatingSystem) -> tuple[GceMachine, ...]:
    """The machines that serve a Sandbox of ``resources`` and ``operating_system``, in order
    of preference: for GPUs, by the Task's ``gpu_types`` in their order, each accepting the
    models its words name, and without them in ``GPUS``' order. Raises
    :class:`ProviderCapabilityError` naming each rule that leaves none."""
    if operating_system is OperatingSystem.MACOS:
        raise ProviderCapabilityError("GCE runs no macOS")
    if not resources.gpus:
        custom, problem = _n2_custom(resources.cpus, resources.memory_mb)
        if custom is None:
            raise ProviderCapabilityError(f"GCE has no machine for {_asked(resources)}: {problem}")
        return (
            GceMachine(
                machine_type=custom.machine_type,
                cpus=custom.cpus,
                memory_mb=custom.memory_mb,
                series=N2,
                gpu=None,
                gpus=0,
                guest_accelerator=None,
                surplus=_surplus(custom.machine_type, custom.cpus, custom.memory_mb, resources),
            ),
        )
    machines: list[GceMachine] = []
    reasons: list[str] = []
    for gpu in _candidates(resources.gpu_types, reasons):
        problem = _unoffered(gpu, operating_system)
        if not problem and resources.gpu_memory_mb and gpu.memory_mb < resources.gpu_memory_mb:
            problem = f"has {gpu.memory_mb} MiB, not gpu_memory_mb {resources.gpu_memory_mb}"
        if not problem:
            machine, problem = _machine(gpu, resources, operating_system)
            if machine is not None:
                machines.append(machine)
                continue
        reasons.append(f"{gpu.model}: {problem}")
    if not machines:
        raise ProviderCapabilityError(
            f"GCE has no machine for {_asked(resources)}: {'; '.join(reasons)}"
        )
    return tuple(machines)


def build_machines(
    resources: Resources, operating_system: OperatingSystem
) -> tuple[GceMachine, ...]:
    """The machines a build VM of ``resources`` may get, in order of preference: without
    GPUs, those of :func:`machines_for`; with them, for each model ``resources`` accept, in
    their order, the machine with the fewest of it GCE attaches, whatever GPU count
    ``resources`` name: a driver is installed on one GPU of a model, so a model whose
    machines hold more than another's is still one to build on when that one's are taken."""
    if not resources.gpus:
        return machines_for(resources, operating_system)
    machines: list[GceMachine] = []
    for gpu in _candidates(resources.gpu_types, []):
        fewest = resources.model_copy(update={"gpus": gpu.fewest, "gpu_types": (gpu.model,)})
        with contextlib.suppress(ProviderCapabilityError):
            machines.extend(machines_for(fewest, operating_system))
    if not machines:
        raise ProviderCapabilityError(
            f"GCE has no machine to build on for {_asked(resources)} of "
            f"gpu_types {list(resources.gpu_types) or 'any'}"
        )
    return tuple(machines)


def _candidates(gpu_types: tuple[str, ...], reasons: list[str]) -> Iterable[GceGpu]:
    """The models ``gpu_types`` accept, by the Task's order of names; every model without
    any. A name that accepts none is a reason."""
    if not gpu_types:
        return GPUS
    chosen: dict[str, GceGpu] = {}
    for name in gpu_types:
        accepted = [gpu for gpu in GPUS if accepts_model((name,), gpu.model)]
        if not accepted:
            reasons.append(f"gpu_types {name!r} names no GPU GCE attaches")
        chosen.update((gpu.model, gpu) for gpu in accepted if gpu.model not in chosen)
    return chosen.values()


def _unoffered(gpu: GceGpu, operating_system: OperatingSystem) -> str | None:
    """Why ``gpu`` is never offered to ``operating_system``; None when it is."""
    if operating_system is not OperatingSystem.WINDOWS:
        return None
    if not gpu.series.runs_windows:
        return f"Windows 10 does not run on {gpu.series.name}, its series"
    if gpu.workstation_accelerator is None:
        return "GCE has no virtual workstation (vWS) of it, which a Windows desktop needs"
    return None


def _machine(
    gpu: GceGpu, resources: Resources, operating_system: OperatingSystem
) -> tuple[GceMachine | None, str]:
    """The machine of ``gpu``'s series that serves ``resources``, or why none does."""
    windows = operating_system is OperatingSystem.WINDOWS
    if not gpu.shapes:  # T4s, on N1 custom machines
        custom, problem = _n1_custom(resources.cpus, resources.memory_mb, resources.gpus)
        if custom is None:
            return None, problem
        return GceMachine(
            machine_type=custom.machine_type,
            cpus=custom.cpus,
            memory_mb=custom.memory_mb,
            series=gpu.series,
            gpu=gpu,
            gpus=resources.gpus,
            guest_accelerator=gpu.workstation_accelerator if windows else gpu.accelerator,
            surplus=_surplus(custom.machine_type, custom.cpus, custom.memory_mb, resources),
        ), ""
    counted = [shape for shape in gpu.shapes if shape.gpus == resources.gpus]
    if not counted:
        counts = ", ".join(str(count) for count in sorted({shape.gpus for shape in gpu.shapes}))
        return None, (
            f"{gpu.series.name} has no on-demand machine with {resources.gpus} of it "
            f"(only with {counts})"
        )
    fits = [
        shape
        for shape in counted
        if shape.cpus >= resources.cpus and shape.memory_mb >= resources.memory_mb
    ]
    if not fits:
        largest = max(counted, key=lambda shape: (shape.cpus, shape.memory_mb))
        return None, (
            f"{gpu.series.name}'s machines with {resources.gpus} of it hold at most "
            f"{largest.cpus} vCPUs and {largest.memory_mb} MB ({largest.machine_type})"
        )
    shape = min(fits, key=lambda shape: (shape.cpus, shape.memory_mb))
    return GceMachine(
        machine_type=shape.machine_type,
        cpus=shape.cpus,
        memory_mb=shape.memory_mb,
        series=gpu.series,
        gpu=gpu,
        gpus=shape.gpus,
        guest_accelerator=gpu.workstation_accelerator if windows else None,
        surplus=_surplus(shape.machine_type, shape.cpus, shape.memory_mb, resources),
    ), ""


def _surplus(machine_type: str, cpus: int, memory_mb: int, resources: Resources) -> str | None:
    """What ``machine_type`` gives beyond what ``resources`` ask, for the warning the
    Provider logs and the allocation it records; None when it gives exactly that."""
    beyond = [
        f"{have} {what} for {asked}"
        for have, asked, what in (
            (cpus, resources.cpus, "vCPUs"),
            (memory_mb, resources.memory_mb, "MB of memory"),
        )
        if have > asked
    ]
    return f"{machine_type} gives {' and '.join(beyond)}" if beyond else None


@dataclass(frozen=True)
class _Custom:
    """A custom machine type and what it gives."""

    machine_type: str
    cpus: int
    memory_mb: int


def _n2_custom(cpus: int, memory_mb: int) -> tuple[_Custom | None, str]:
    """The smallest N2 custom machine type with at least ``cpus`` and ``memory_mb``, or why
    there is none: vCPUs round up to the next count N2 offers, memory to the next 256 MB step
    and to the least it holds per vCPU."""
    counts = [*range(2, 33, 2), *range(36, _N2_MAX_CPUS + 1, 4)]
    given = next((count for count in counts if count >= cpus), None)
    if given is None:
        return None, f"an N2 custom machine has at most {_N2_MAX_CPUS} vCPUs, not {cpus}"
    least, most = (per_cpu * given for per_cpu in _N2_MEMORY_PER_CPU_MB)
    memory = max(_steps(memory_mb), least)
    if memory > _N2_EXTENDED_MEMORY_MB:
        return None, f"an N2 custom machine has at most {_N2_EXTENDED_MEMORY_MB} MB of memory"
    extended = "-ext" if memory > most else ""
    return _Custom(f"n2-custom-{given}-{memory}{extended}", given, memory), ""


def _n1_custom(cpus: int, memory_mb: int, gpus: int) -> tuple[_Custom | None, str]:
    """The smallest N1 custom machine type with ``gpus`` T4s and at least ``cpus`` and
    ``memory_mb``, or why there is none: one vCPU or an even count, memory in 256 MB steps
    and at least 0.9 GB a vCPU (1 GB with one or two)."""
    if gpus not in _T4_LIMITS:
        return None, f"N1 attaches 1, 2 or 4 of it, not {gpus}"
    max_cpus, max_memory_mb = _T4_LIMITS[gpus]
    given = cpus if cpus == 1 or cpus % 2 == 0 else cpus + 1
    if given > max_cpus:
        return None, f"N1 with {gpus} of it holds at most {max_cpus} vCPUs, not {cpus}"
    tenths = 10 if given <= 2 else 9
    least = _steps(-(-tenths * 1024 * given // 10))
    memory = max(_steps(memory_mb), least)
    if memory > max_memory_mb:
        return None, (
            f"an N1 custom machine with {gpus} of it has at most {max_memory_mb} MB of memory"
        )
    extended = "-ext" if memory > _N1_MAX_MEMORY_PER_CPU_MB * given else ""
    return _Custom(f"custom-{given}-{memory}{extended}", given, memory), ""


def _steps(memory_mb: int) -> int:
    """``memory_mb`` rounded up to the 256 MB steps custom machines are sized in."""
    return -(-memory_mb // _MEMORY_STEP_MB) * _MEMORY_STEP_MB


def _asked(resources: Resources) -> str:
    gpus = f", {resources.gpus} GPUs" if resources.gpus else ""
    return f"{resources.cpus} CPUs, {resources.memory_mb} MB{gpus}"
