"""The machine GCE gives a Sandbox, by its resources and operating system.

The custom-machine cases were checked against ``gcloud compute machine-types describe``,
which accepts and refuses custom machine types by the same rules, and the predefined shapes
against ``gcloud compute machine-types list`` (us-central1, 2026-11-29).
"""

from __future__ import annotations

import itertools
from typing import Any

import pytest

from orbit.core.capability import GpuModel, accepts_model
from orbit.core.errors import ProviderCapabilityError
from orbit.core.taskspec import OperatingSystem, Resources
from orbit.run.providers.gce.machines import (
    GPUS,
    GceMachine,
    build_machines,
    machines_for,
    offered_gpus,
)

pytestmark = pytest.mark.unit

LINUX = OperatingSystem.LINUX
WINDOWS = OperatingSystem.WINDOWS

T4 = "Tesla T4"
L4 = "NVIDIA L4"
A100 = "NVIDIA A100-SXM4-40GB"
RTX = "NVIDIA RTX PRO 6000 Blackwell Server Edition"
A100_80 = "NVIDIA A100-SXM4-80GB"
H100 = "NVIDIA H100 80GB HBM3"


def _first(os: OperatingSystem = LINUX, **resources: Any) -> GceMachine:
    return machines_for(Resources(**resources), os)[0]


def _refused(os: OperatingSystem = LINUX, **resources: Any) -> str:
    with pytest.raises(ProviderCapabilityError) as refused:
        machines_for(Resources(**resources), os)
    return str(refused.value)


# --- without GPUs: N2 custom machines of exactly the Task's size ---


@pytest.mark.parametrize(
    ("cpus", "memory_mb", "machine_type"),
    [
        (2, 8192, "n2-custom-2-8192"),
        (2, 1024, "n2-custom-2-1024"),
        (2, 1280, "n2-custom-2-1280"),
        (2, 16384, "n2-custom-2-16384"),
        (2, 16640, "n2-custom-2-16640-ext"),
        (2, 884736, "n2-custom-2-884736-ext"),
        (32, 32768, "n2-custom-32-32768"),
        (36, 36864, "n2-custom-36-36864"),
        (80, 655360, "n2-custom-80-655360"),
        (80, 884736, "n2-custom-80-884736-ext"),
    ],
)
@pytest.mark.parametrize("os", [LINUX, WINDOWS])
def test_a_sandbox_without_gpus_gets_an_n2_machine_of_its_size(
    cpus: int, memory_mb: int, machine_type: str, os: OperatingSystem
) -> None:
    (machine,) = machines_for(Resources(cpus=cpus, memory_mb=memory_mb), os)
    assert machine.machine_type == machine_type
    assert (machine.cpus, machine.memory_mb, machine.gpus) == (cpus, memory_mb, 0)
    assert (machine.gpu, machine.guest_accelerator, machine.surplus) == (None, None, None)
    assert (machine.series.name, machine.series.boot_disk_type) == ("N2", "pd-balanced")
    assert not machine.series.requires_gvnic


@pytest.mark.parametrize(
    ("cpus", "memory_mb", "machine_type", "surplus"),
    [
        (1, 4096, "n2-custom-2-4096", "gives 2 vCPUs for 1"),
        (1, 1000, "n2-custom-2-1024", "gives 2 vCPUs for 1 and 1024 MB of memory for 1000"),
        (3, 6144, "n2-custom-4-6144", "gives 4 vCPUs for 3"),
        (34, 34816, "n2-custom-36-34816", "gives 36 vCPUs for 34"),
        (2, 4000, "n2-custom-2-4096", "gives 4096 MB of memory for 4000"),
        (2, 768, "n2-custom-2-1024", "gives 1024 MB of memory for 768"),
        (8, 3840, "n2-custom-8-4096", "gives 4096 MB of memory for 3840"),
    ],
)
def test_a_size_no_n2_machine_has_gets_the_next_larger_one_and_says_so(
    cpus: int, memory_mb: int, machine_type: str, surplus: str
) -> None:
    (machine,) = machines_for(Resources(cpus=cpus, memory_mb=memory_mb), LINUX)
    assert machine.machine_type == machine_type
    assert machine.surplus == f"{machine_type} {surplus}"


@pytest.mark.parametrize(
    ("cpus", "memory_mb", "reason"),
    [
        (84, 86016, "at most 80 vCPUs, not 84"),
        (96, 98304, "at most 80 vCPUs, not 96"),
        (80, 884992, "has at most 884736 MB of memory"),
    ],
)
def test_a_size_beyond_every_n2_machine_is_refused(cpus: int, memory_mb: int, reason: str) -> None:
    message = _refused(cpus=cpus, memory_mb=memory_mb)
    assert message.startswith(f"GCE has no machine for {cpus} CPUs, {memory_mb} MB: ")
    assert reason in message


def test_gce_runs_no_macos() -> None:
    assert _refused(OperatingSystem.MACOS) == "GCE runs no macOS"


# --- T4s: N1 custom machines of exactly the Task's size ---


@pytest.mark.parametrize(
    ("gpus", "cpus", "memory_mb", "machine_type"),
    [
        (1, 1, 1024, "custom-1-1024"),
        (1, 1, 6656, "custom-1-6656"),
        (1, 1, 6912, "custom-1-6912-ext"),
        (1, 4, 3840, "custom-4-3840"),
        (1, 6, 5632, "custom-6-5632"),
        (1, 4, 26624, "custom-4-26624"),
        (2, 2, 30720, "custom-2-30720-ext"),
        (2, 48, 319488, "custom-48-319488"),
        (4, 96, 638976, "custom-96-638976"),
        (4, 2, 638976, "custom-2-638976-ext"),
    ],
)
def test_t4s_go_on_an_n1_machine_of_the_tasks_size(
    gpus: int, cpus: int, memory_mb: int, machine_type: str
) -> None:
    resources = {"gpus": gpus, "cpus": cpus, "memory_mb": memory_mb, "gpu_types": ("T4",)}
    linux, windows = _first(**resources), _first(WINDOWS, **resources)
    for machine in (linux, windows):
        assert machine.machine_type == machine_type
        assert (machine.cpus, machine.memory_mb, machine.gpus) == (cpus, memory_mb, gpus)
        assert machine.gpu is not None and machine.gpu.model == T4
        assert (machine.series.name, machine.series.boot_disk_type) == ("N1", "pd-balanced")
        assert machine.surplus is None
    # N1 takes GPUs only as accelerators the instance names; Windows needs their vWS.
    assert linux.guest_accelerator == "nvidia-tesla-t4"
    assert windows.guest_accelerator == "nvidia-tesla-t4-vws"


@pytest.mark.parametrize(
    ("cpus", "memory_mb", "machine_type", "surplus"),
    [
        (3, 6144, "custom-4-6144", "gives 4 vCPUs for 3"),
        (4, 3584, "custom-4-3840", "gives 3840 MB of memory for 3584"),
        (2, 1792, "custom-2-2048", "gives 2048 MB of memory for 1792"),
        (4, 5000, "custom-4-5120", "gives 5120 MB of memory for 5000"),
    ],
)
def test_a_size_no_n1_machine_has_gets_the_next_larger_one_and_says_so(
    cpus: int, memory_mb: int, machine_type: str, surplus: str
) -> None:
    machine = _first(gpus=1, cpus=cpus, memory_mb=memory_mb, gpu_types=("T4",))
    assert machine.machine_type == machine_type
    assert machine.surplus == f"{machine_type} {surplus}"


@pytest.mark.parametrize(
    ("gpus", "cpus", "memory_mb", "reason"),
    [
        (3, 4, 16384, "N1 attaches 1, 2 or 4 of it, not 3"),
        (8, 4, 16384, "not 8"),
        (1, 50, 65536, "with 1 of it holds at most 48 vCPUs, not 50"),
        (2, 64, 65536, "with 2 of it holds at most 48 vCPUs"),
        (1, 48, 319744, "with 1 of it has at most 319488 MB of memory"),
        (4, 96, 655360, "with 4 of it has at most 638976 MB"),
    ],
)
def test_a_size_beyond_every_n1_machine_is_refused(
    gpus: int, cpus: int, memory_mb: int, reason: str
) -> None:
    message = _refused(gpus=gpus, cpus=cpus, memory_mb=memory_mb, gpu_types=("T4",))
    assert f"{T4}: " in message and reason in message


# --- predefined machines: the smallest with exactly the GPUs and at least the size ---


@pytest.mark.parametrize(
    ("gpu_type", "gpus", "cpus", "memory_mb", "machine_type", "surplus"),
    [
        ("L4", 1, 4, 16384, "g2-standard-4", None),
        ("L4", 1, 2, 8192, "g2-standard-4", "4 vCPUs for 2 and 16384 MB of memory for 8192"),
        ("L4", 1, 4, 16640, "g2-standard-8", "8 vCPUs for 4 and 32768 MB of memory for 16640"),
        ("L4", 1, 8, 40000, "g2-standard-12", "12 vCPUs for 8 and 49152 MB of memory for 40000"),
        ("L4", 1, 16, 65536, "g2-standard-16", None),
        ("L4", 1, 20, 65536, "g2-standard-32", "32 vCPUs for 20 and 131072 MB of memory"),
        ("L4", 1, 16, 70000, "g2-standard-32", "32 vCPUs for 16 and 131072 MB"),
        ("L4", 2, 2, 8192, "g2-standard-24", "24 vCPUs for 2"),
        ("L4", 4, 48, 196608, "g2-standard-48", None),
        ("L4", 8, 2, 8192, "g2-standard-96", "96 vCPUs for 2"),
        ("A100-40GB", 1, 12, 87040, "a2-highgpu-1g", None),
        ("A100-40GB", 2, 2, 8192, "a2-highgpu-2g", "24 vCPUs for 2"),
        ("A100-40GB", 4, 48, 348160, "a2-highgpu-4g", None),
        ("A100-40GB", 8, 2, 8192, "a2-highgpu-8g", "96 vCPUs"),
        ("A100-40GB", 16, 96, 1392640, "a2-megagpu-16g", None),
        ("RTX-PRO-6000", 1, 2, 8192, "g4-standard-48", "48 vCPUs for 2 and 184320 MB"),
        ("RTX-PRO-6000", 2, 96, 368640, "g4-standard-96", None),
        ("RTX-PRO-6000", 4, 2, 8192, "g4-standard-192", "192 vCPUs"),
        ("RTX-PRO-6000", 8, 384, 1474560, "g4-standard-384", None),
        ("A100-80GB", 1, 12, 174080, "a2-ultragpu-1g", None),
        ("A100-80GB", 2, 2, 8192, "a2-ultragpu-2g", "24 vCPUs"),
        ("A100-80GB", 4, 2, 8192, "a2-ultragpu-4g", "48 vCPUs"),
        ("A100-80GB", 8, 96, 1392640, "a2-ultragpu-8g", None),
        ("H100", 8, 2, 8192, "a3-highgpu-8g", "208 vCPUs for 2 and 1916928 MB of memory"),
        ("H100", 8, 208, 1916928, "a3-highgpu-8g", None),
    ],
)
def test_fixed_series_give_their_smallest_machine_that_holds_the_task(
    gpu_type: str, gpus: int, cpus: int, memory_mb: int, machine_type: str, surplus: str | None
) -> None:
    machine = _first(gpus=gpus, cpus=cpus, memory_mb=memory_mb, gpu_types=(gpu_type,))
    assert machine.machine_type == machine_type
    assert machine.gpus == gpus and machine.cpus >= cpus and machine.memory_mb >= memory_mb
    if surplus is None:
        assert machine.surplus is None
    else:
        assert machine.surplus is not None
        assert machine.surplus.startswith(f"{machine_type} gives ") and surplus in machine.surplus
    # On Linux the machine type brings its GPUs as they are.
    assert machine.guest_accelerator is None


@pytest.mark.parametrize(
    ("gpu_type", "gpus", "cpus", "memory_mb", "reason"),
    [
        ("L4", 3, 4, 16384, "G2 has no on-demand machine with 3 of it (only with 1, 2, 4, 8)"),
        ("L4", 1, 40, 16384, "hold at most 32 vCPUs and 131072 MB (g2-standard-32)"),
        ("L4", 2, 4, 120000, "hold at most 24 vCPUs and 98304 MB (g2-standard-24)"),
        ("A100-40GB", 1, 16, 8192, "hold at most 12 vCPUs and 87040 MB (a2-highgpu-1g)"),
        ("A100-40GB", 3, 2, 8192, "(only with 1, 2, 4, 8, 16)"),
        ("RTX-PRO-6000", 1, 64, 8192, "hold at most 48 vCPUs and 184320 MB (g4-standard-48)"),
        ("A100-80GB", 16, 2, 8192, "A2 Ultra has no on-demand machine with 16 of it"),
        ("H100", 1, 2, 8192, "A3 High has no on-demand machine with 1 of it (only with 8)"),
        ("H100", 4, 2, 8192, "(only with 8)"),
        ("H100", 8, 210, 8192, "hold at most 208 vCPUs and 1916928 MB (a3-highgpu-8g)"),
    ],
)
def test_a_size_no_predefined_machine_holds_is_refused(
    gpu_type: str, gpus: int, cpus: int, memory_mb: int, reason: str
) -> None:
    message = _refused(gpus=gpus, cpus=cpus, memory_mb=memory_mb, gpu_types=(gpu_type,))
    assert reason in message


def test_series_say_what_their_instances_need() -> None:
    needs = {
        gpu.model: (gpu.series.name, gpu.series.boot_disk_type, gpu.series.requires_gvnic)
        for gpu in GPUS
    }
    assert needs == {
        T4: ("N1", "pd-balanced", False),
        L4: ("G2", "pd-balanced", False),
        A100: ("A2 Standard", "pd-balanced", False),
        RTX: ("G4", "hyperdisk-balanced", True),
        A100_80: ("A2 Ultra", "pd-balanced", False),
        H100: ("A3 High", "pd-balanced", True),
    }
    accelerators = {gpu.model: (gpu.accelerator, gpu.workstation_accelerator) for gpu in GPUS}
    assert accelerators == {
        T4: ("nvidia-tesla-t4", "nvidia-tesla-t4-vws"),
        L4: ("nvidia-l4", "nvidia-l4-vws"),
        A100: ("nvidia-tesla-a100", None),
        RTX: ("nvidia-rtx-pro-6000", "nvidia-rtx-pro-6000-vws"),
        A100_80: ("nvidia-a100-80gb", None),
        H100: ("nvidia-h100-80gb", None),
    }
    for gpu in GPUS:
        assert list(gpu.shapes) == sorted(gpu.shapes, key=lambda shape: shape.cpus)


# --- Windows ---


def test_windows_gets_the_virtual_workstation_of_a_series_windows_10_runs_on() -> None:
    assert [gpu.model for gpu in offered_gpus(WINDOWS)] == [T4, L4]
    assert [gpu.model for gpu in offered_gpus(LINUX)] == [T4, L4, A100, RTX, A100_80, H100]
    machine = _first(WINDOWS, gpus=1, cpus=4, memory_mb=16384, gpu_types=("L4",))
    assert (machine.machine_type, machine.guest_accelerator) == ("g2-standard-4", "nvidia-l4-vws")
    refused = {
        "RTX-PRO-6000": "Windows 10 does not run on G4, its series",
        "H100": "Windows 10 does not run on A3 High, its series",
        "A100-40GB": "GCE has no virtual workstation (vWS) of it",
        "A100-80GB": "GCE has no virtual workstation (vWS) of it",
    }
    for gpu_type, reason in refused.items():
        assert reason in _refused(WINDOWS, gpus=8, gpu_types=(gpu_type,))


# --- which models a Task's names choose, and in what order ---


@pytest.mark.parametrize(
    ("gpu_types", "models"),
    [
        ((), [T4, L4, A100, RTX, A100_80]),
        (("t4",), [T4]),
        (("T4",), [T4]),
        (("Tesla-T4",), [T4]),
        (("nvidia-tesla-t4",), [T4]),
        (("l4",), [L4]),
        (("nvidia-l4",), [L4]),
        (("rtx-pro-6000",), [RTX]),
        (("RTX-PRO-6000",), [RTX]),
        (("nvidia-rtx-pro-6000",), [RTX]),
        (("a100",), [A100, A100_80]),
        (("A100-40GB",), [A100]),
        (("nvidia-tesla-a100",), [A100]),
        (("a100-80gb",), [A100_80]),
        (("nvidia-a100-80gb",), [A100_80]),
        (("h100",), []),
        (("L4", "T4"), [L4, T4]),
        (("a100-80gb", "a100", "L40S"), [A100_80, A100]),
        (("T4", "t4", "nvidia-tesla-t4"), [T4]),
    ],
)
def test_a_tasks_names_choose_models_in_its_order(
    gpu_types: tuple[str, ...], models: list[str]
) -> None:
    """One GPU of 4 CPUs and 16 GB: an H100 comes 8 at a time, so no name gets one here."""
    resources = Resources(gpus=1, cpus=4, memory_mb=16384, gpu_types=gpu_types)
    if not models:
        with pytest.raises(ProviderCapabilityError):
            machines_for(resources, LINUX)
        return
    chosen = [machine.gpu.model for machine in machines_for(resources, LINUX) if machine.gpu]
    assert chosen == models
    assert all(accepts_model(gpu_types, model) for model in chosen)


@pytest.mark.parametrize(
    ("name", "model"),
    [("h100", H100), ("H100-80GB", H100), ("nvidia-h100-80gb", H100), ("h100-mega", H100)],
)
def test_h100_names_choose_the_a3_high_machine(name: str, model: str) -> None:
    machine = _first(gpus=8, gpu_types=(name,))
    assert machine.gpu is not None and machine.gpu.model == model


def test_names_no_gce_gpu_answers_to_are_reasons() -> None:
    message = _refused(gpus=1, gpu_types=("A10", "H200", "L40S"))
    for name in ("A10", "H200", "L40S"):
        assert f"gpu_types {name!r} names no GPU GCE attaches" in message


def test_gpu_memory_skips_models_with_less() -> None:
    chosen = machines_for(Resources(gpus=1, gpu_memory_mb=20000), LINUX)
    assert [machine.gpu.model for machine in chosen if machine.gpu] == [L4, A100, RTX, A100_80]
    message = _refused(WINDOWS, gpus=1, gpu_memory_mb=30000)
    assert "Tesla T4: has 15360 MiB, not gpu_memory_mb 30000" in message
    assert "NVIDIA L4: has 23034 MiB" in message


def test_models_are_listed_as_profiles_name_them() -> None:
    assert [gpu.gpu_model for gpu in offered_gpus(WINDOWS)] == [
        GpuModel(name=T4, memory_mb=15360),
        GpuModel(name=L4, memory_mb=23034),
    ]
    for gpu in GPUS:
        assert accepts_model((gpu.gpu_model.name,), gpu.model)


# --- every machine chosen serves what was asked ---


def test_every_machine_chosen_holds_the_task_and_nothing_else_is_chosen() -> None:
    """Over a grid of sizes, GPU counts and both systems, each machine has exactly the GPUs,
    at least the CPUs and memory, says so whenever it gives more, and on Windows a vWS on a
    series Windows 10 runs on; and a size is refused only with a reason per model."""
    served = refused = 0
    for cpus, memory_mb, gpus, os in itertools.product(
        (1, 2, 3, 4, 8, 12, 16, 24, 32, 48, 64, 96, 128, 208, 256),
        (1024, 4096, 8192, 16384, 65536, 262144, 1048576, 2097152),
        (0, 1, 2, 3, 4, 8, 16),
        (LINUX, WINDOWS),
    ):
        resources = Resources(cpus=cpus, memory_mb=memory_mb, gpus=gpus)
        try:
            machines = machines_for(resources, os)
        except ProviderCapabilityError as error:
            refused += 1
            reasons = str(error).split(": ", 1)[1].split("; ")
            assert len(reasons) == (len(GPUS) if gpus else 1)
            continue
        served += 1
        for machine in machines:
            assert machine.gpus == gpus
            assert machine.cpus >= cpus and machine.memory_mb >= memory_mb
            custom = "custom" in machine.machine_type
            assert custom == (machine.gpu is None or machine.gpu.model == T4)
            exact = (machine.cpus, machine.memory_mb) == (cpus, memory_mb)
            assert (machine.surplus is None) == exact
            if machine.gpu is None:
                continue
            if os is WINDOWS:
                assert machine.series.runs_windows
                assert machine.guest_accelerator == machine.gpu.workstation_accelerator
                assert machine.guest_accelerator is not None
            else:
                assert machine.guest_accelerator in (None, machine.gpu.accelerator)
    assert served and refused


# --- build VMs -------------------------------------------------------------------------


def test_a_build_vm_gets_the_fewest_gpus_of_each_model_it_may_be_built_on() -> None:
    """A driver is installed on one GPU of a model, so a model whose machines hold eight is
    still one to build on, after the models its Task prefers."""
    resources = Resources(cpus=2, memory_mb=4096, gpus=1, gpu_types=(T4, H100))
    built_on = build_machines(resources, LINUX)
    assert [(machine.machine_type, machine.gpus) for machine in built_on] == [
        ("custom-2-4096", 1),
        ("a3-highgpu-8g", 8),
    ]
    # A Sandbox of those resources gets the count it names, which no H100 machine holds.
    assert [machine.machine_type for machine in machines_for(resources, LINUX)] == ["custom-2-4096"]
    without = Resources(cpus=2, memory_mb=4096)
    assert build_machines(without, LINUX) == machines_for(without, LINUX)
    with pytest.raises(ProviderCapabilityError, match="no machine to build on"):
        build_machines(Resources(cpus=2, memory_mb=4096, gpus=1, gpu_types=(H100,)), WINDOWS)
