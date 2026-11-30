"""The CPUs a Docker Sandbox's programs count.

runc holds a Sandbox to its Task's ``cpus`` by a CFS quota, which limits CPU time but leaves
every count of CPUs a program reads at the Host's, so a program that starts a thread or
process per CPU starts one per Host CPU and is throttled to the quota; a Kata VM counts a
vCPU more. The Provider makes programs count the Sandbox's CPUs without narrowing where its
threads run, since pinning them slows a Sandbox on a busy shared Host (the Providers README,
"Docker CPU count"): every Sandbox gets variables that name the count to the runtimes that
read one before the affinity mask, and a runc Sandbox a file that lists its CPUs over the
kernel's list of online CPUs, which glibc counts by.
"""

from __future__ import annotations

from pathlib import Path

from orbit.run.sources import cache_root, cached

__all__ = ["ONLINE", "VARIABLES", "online", "variables"]

#: The kernel's list of online CPUs, which glibc's ``sysconf(_SC_NPROCESSORS_ONLN)`` and
#: ``get_nprocs()`` read: Python's ``os.cpu_count()`` before 3.13, ``multiprocessing`` and
#: ``std::thread::hardware_concurrency()`` take their count from it.
ONLINE = "/sys/devices/system/cpu/online"

#: What OpenMP, and through it OpenBLAS, MKL and PyTorch, and coreutils' ``nproc`` take
#: before the affinity mask; what Python from 3.13 returns from ``os.cpu_count()`` and
#: ``os.process_cpu_count()``, which its process pools default to; and how many threads run
#: Go code at once, which Go before 1.25 takes from the affinity mask.
VARIABLES = ("OMP_NUM_THREADS", "PYTHON_CPU_COUNT", "GOMAXPROCS")


def variables(cpus: int) -> list[str]:
    """``docker run`` arguments that give a Sandbox of ``cpus`` the variables."""
    return [argument for name in VARIABLES for argument in ("-e", f"{name}={cpus}")]


def online(cpus: int) -> Path:
    """The Host's file that lists ``cpus`` online CPUs as the kernel does, made once. The
    Docker daemon reads it to mount it, so it and its directories are readable by anyone,
    as a root daemon on a root-squashed share needs."""

    def fill(directory: Path) -> None:
        listed = directory / "online"
        listed.write_text("0\n" if cpus == 1 else f"0-{cpus - 1}\n")
        listed.chmod(0o644)
        directory.chmod(0o755)

    entries = cache_root() / "docker-cpu-online"
    entries.mkdir(parents=True, exist_ok=True)
    entries.chmod(0o755)
    return cached(entries / str(cpus), fill) / "online"
