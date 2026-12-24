"""GPU Sandboxes of the rootless Podman leaf on a machine with NVIDIA GPUs, a CDI spec naming
them and a driver Orbit's runsc supports.

``ORBIT_TEST_PODMAN_GPUS`` names the indices of the GPUs the leaf may lease, two at least
(``0,1`` by default); ``ORBIT_TEST_PODMAN_STORE_DIR`` puts its store on the machine's own disk.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from orbit.core.capability import GpuHold
from orbit.core.config import PodmanProviderConfig, RunConfig, SandboxRetentionConfig
from orbit.core.errors import ProviderCapacityError
from orbit.core.harness import EffectiveAgentResources
from orbit.core.lock import TaskSource
from orbit.core.sandbox import PreparedTaskImage, SandboxRequest
from orbit.core.taskspec import NetworkPolicy, Resources
from orbit.core.verdict import Status
from orbit.run.episode import run_episode
from orbit.run.harnesses.builtin import OracleHarness
from orbit.run.protocol.episode_protocol import EpisodeProtocol
from orbit.run.provenance import ProvenanceInputs, agent_provenance, gateway_provenance
from orbit.run.providers.docker import gpu_sharing
from orbit.run.providers.podman import PodmanProvider, PodmanSandbox
from orbit.run.scaffold import scaffold_task
from orbit.run.tasksets.manifest import load_tasks
from tests.support import (
    CONTAINER_BASE,
    edit_task_config,
    prepare_reference,
    provider_registry,
)

pytestmark = [
    pytest.mark.needs_podman,
    pytest.mark.needs_gpu,
    pytest.mark.skipif(
        os.environ.get("ORBIT_TEST_PODMAN_GPU") != "1",
        reason="set ORBIT_TEST_PODMAN_GPU=1 on a machine whose GPUs Podman can attach",
    ),
]


def _leaf(*, share: bool = False) -> PodmanProvider:
    indices = os.environ.get("ORBIT_TEST_PODMAN_GPUS", "0,1")
    return PodmanProvider(
        PodmanProviderConfig(
            share_gpus=share,
            store_dir=os.environ.get("ORBIT_TEST_PODMAN_STORE_DIR", ""),
            gpus=tuple(int(index) for index in indices.split(",")),
        )
    )


def _request(prepared: PreparedTaskImage, episode: str, memory_mb: int | None = None):  # type: ignore[no-untyped-def]
    return SandboxRequest(
        episode_id=episode,
        prepared_image=prepared,
        resources=Resources(cpus=2, memory_mb=2048, gpus=1, gpu_memory_mb=memory_mb),
        network=NetworkPolicy(),
    )


async def _shown(sandbox: PodmanSandbox) -> list[str]:
    result = await sandbox.exec(["nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader"])
    assert result.ok, result.stderr
    return result.stdout.split()


@pytest.mark.asyncio
async def test_sandboxes_started_at_once_each_take_a_gpu_whole_and_see_only_it() -> None:
    """Two at once take the two GPUs the leaf may lease; a third finds both held, and one
    started once a first is destroyed takes the GPU that first held."""
    leaf = _leaf()
    await leaf.preflight([])
    prepared = await prepare_reference(leaf, CONTAINER_BASE)
    sandboxes: list[PodmanSandbox] = []
    try:
        started = await asyncio.gather(
            *(leaf.create(_request(prepared, f"live-podman-gpu-{n}")) for n in "ab"),
            return_exceptions=True,
        )
        sandboxes += [each for each in started if isinstance(each, PodmanSandbox)]
        assert len(sandboxes) == 2, started
        leased = []
        for sandbox in sandboxes:
            gpu = sandbox.allocation.gpu
            assert gpu is not None and gpu.hold is GpuHold.WHOLE and gpu.memory_mb is None
            print(f"{sandbox.name}: {gpu.model_dump_json()}", flush=True)
            assert await _shown(sandbox) == list(gpu.provider_addresses)
            leased.extend(gpu.provider_addresses)
        assert len(set(leased)) == 2
        with pytest.raises(ProviderCapacityError, match="holds it whole") as refused:
            await leaf.create(_request(prepared, "live-podman-gpu-c"))
        print(f"third: {refused.value}", flush=True)
        first = sandboxes.pop(0)
        await first.destroy()
        sandboxes.append(await leaf.create(_request(prepared, "live-podman-gpu-d")))
        gpu = sandboxes[-1].allocation.gpu
        assert gpu is not None and gpu.provider_addresses == first.allocation.gpu.provider_addresses  # type: ignore[union-attr]
    finally:
        for sandbox in sandboxes:
            await sandbox.destroy()


#: Run in a GPU Sandbox: creates a CUDA context on its first GPU, allocates and sets each of
#: ``argv[2:]`` MiB in turn, printing how each went, and holds them ``argv[1]`` seconds.
_CUDA = r"""
import ctypes, sys, time
cu = ctypes.CDLL("libcuda.so.1")
def name(code):
    text = ctypes.c_char_p()
    cu.cuGetErrorName(code, ctypes.byref(text))
    return text.value.decode()
device, context = ctypes.c_int(), ctypes.c_void_p()
assert cu.cuInit(0) == 0 and cu.cuDeviceGet(ctypes.byref(device), 0) == 0
assert cu.cuCtxCreate_v2(ctypes.byref(context), 0, device) == 0
held = []
for mib in map(int, sys.argv[2:]):
    pointer = ctypes.c_uint64()
    code = cu.cuMemAlloc_v2(ctypes.byref(pointer), ctypes.c_size_t(mib << 20))
    if code == 0:
        assert cu.cuMemsetD8_v2(pointer, ctypes.c_ubyte(0x5A), ctypes.c_size_t(mib << 20)) == 0
        held.append(pointer)
    print(f"cuMemAlloc {mib} MiB: {name(code)}", flush=True)
time.sleep(float(sys.argv[1]))
"""


@pytest.mark.asyncio
async def test_a_shared_sandbox_is_held_to_its_share_and_its_use_counted_by_its_sentry() -> None:
    """Past its share an allocation fails as out of memory and the Sandbox goes on; while it
    holds memory, the machine's nvidia-smi shows it as its Sentry's, by the PID its record
    keeps, which admission subtracts from what it reserved."""
    leaf = _leaf(share=True)
    prepared = await prepare_reference(leaf, CONTAINER_BASE)
    sandbox = await leaf.create(_request(prepared, "live-podman-gpu-shared", memory_mb=2048))
    try:
        gpu = sandbox.allocation.gpu
        assert gpu is not None and (gpu.hold, gpu.memory_mb) == (GpuHold.LIMIT, 2048)
        print(f"{sandbox.name}: {gpu.model_dump_json()}", flush=True)
        holding = asyncio.ensure_future(
            sandbox.exec(["python3", "-c", _CUDA, "20", "1024", "1024", "256"], timeout_sec=300)
        )
        used = 0
        for _ in range(60):
            await asyncio.sleep(1)
            rows = await gpu_sharing.compute_apps()
            used = sum(mib for pid, mib, _ in rows if pid == sandbox.record["pid"])
            if used > 1024:
                break
        print(f"its Sentry, PID {sandbox.record['pid']}, uses {used} MiB", flush=True)
        assert 1024 < used <= 2048
        result = await holding
        print(result.stdout + result.stderr, flush=True)
        assert result.ok, result.stderr
        # Its context takes some of the 2048.
        assert result.stdout.splitlines() == [
            "cuMemAlloc 1024 MiB: CUDA_SUCCESS",
            "cuMemAlloc 1024 MiB: CUDA_ERROR_OUT_OF_MEMORY",
            "cuMemAlloc 256 MiB: CUDA_SUCCESS",
        ]
        assert (await sandbox.exec(["true"])).ok
    finally:
        await sandbox.destroy()


def _separate_gpu_task(root: Path) -> Path:
    task = scaffold_task(root)
    (task / "instruction.md").write_text("Record the assigned GPU.\n")
    edit_task_config(
        task,
        {
            "artifacts": ["/home/user/output/solver-gpu.txt"],
            "task": {"name": "agentslastexam/gpu-separate"},
            "environment": {"memory_mb": 1024, "gpus": 1},
            "verifier": {"environment": {"cpus": 1, "memory_mb": 1024, "gpus": 1}},
        },
    )
    (task / "solution/solve.sh").write_text(
        "#!/bin/sh\nset -eu\n"
        "nvidia-smi --query-gpu=uuid --format=csv,noheader > "
        "/home/user/output/solver-gpu.txt\n"
    )
    (task / "tests/verify.py").write_text(
        "import subprocess\n"
        "from orbit_verify import write\n"
        "solver = open('/home/user/output/solver-gpu.txt').read().strip()\n"
        "verifier = subprocess.check_output(['nvidia-smi', '--query-gpu=uu"
        "id', '--format=csv,noheader'], text=True).strip()\n"
        "v = {}\n"
        "v['solver_saw_one'] = float(solver.startswith('GPU-') and len(solver.split()) == 1)\n"
        "v['disjoint'] = float(solver != verifier)\n"
        "v['reward'] = sum(v.values()) / len(v.values())\n"
        "write(v)\n"
    )
    return task


@pytest.mark.asyncio
async def test_a_tasks_kept_solver_and_its_verifier_see_a_gpu_each(tmp_path: Path) -> None:
    """An episode of a Task that asks for one GPU: its solver, kept, still holds its GPU as
    its separate verifier starts, which takes the other."""
    leaf = _leaf()
    task = _separate_gpu_task(tmp_path / "gpu-separate")
    harness = OracleHarness()
    settings = RunConfig()
    result = await run_episode(
        load_tasks(task)[0],
        EpisodeProtocol(harness),
        provider_registry(leaf),
        run_dir=tmp_path / "runs",
        provenance=ProvenanceInputs(
            source=TaskSource(kind="local", path=str(task)),
            agent=agent_provenance(harness, "", settings, EffectiveAgentResources()),
            gateway=gateway_provenance(settings),
            config_hash=settings.config_hash,
        ),
        sandbox_retention=SandboxRetentionConfig(solver="keep", verifier="destroy"),
    )
    try:
        assert result.verdict.status is Status.COMPLETED, result.verdict.failure
        assert result.verdict.rewards["reward"] == 1.0, result.verdict.rewards
        assert result.lock is not None
        solver = result.lock.resources
        verifier = result.lock.verification.resources
        assert solver is not None and solver.effective.gpu is not None
        assert verifier is not None and verifier.effective.gpu is not None
        print(f"solver: {solver.effective.gpu.model_dump_json()}", flush=True)
        print(f"verifier: {verifier.effective.gpu.model_dump_json()}", flush=True)
        assert set(solver.effective.gpu.provider_addresses).isdisjoint(
            verifier.effective.gpu.provider_addresses
        )
    finally:
        for outcome in result.record.sandboxes:
            if outcome.handle:
                await leaf.destroy_retained(outcome.handle)
