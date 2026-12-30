"""Physical NVIDIA GPUs: what nvidia-smi reports, and exclusive leases."""

from __future__ import annotations

import asyncio
import csv
import fcntl
import hashlib
import io
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Literal

from orbit.core.episode import EpisodeContext
from orbit.core.errors import ProviderCapabilityError, ProviderCapacityError, ProviderStartError
from orbit.core.sandbox import GpuDevice, Sandbox

if TYPE_CHECKING:
    from orbit.run.transport import GuestClient

_UUID = re.compile(
    r"^GPU-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$",
    re.IGNORECASE,
)
_BDF = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]$", re.IGNORECASE)


def normalize_nvidia_uuid(value: str) -> str:
    match = _UUID.fullmatch(value.strip())
    if not match:
        raise ValueError(f"invalid NVIDIA GPU UUID: {value!r}")
    return f"GPU-{match.group(1).lower()}"


def normalize_pci_bdf(value: str) -> str:
    value = value.strip().lower()
    if not _BDF.fullmatch(value):
        raise ValueError(f"invalid PCI BDF: {value!r}")
    return value


def parse_nvidia_smi(output: str) -> tuple[GpuDevice, ...]:
    devices: list[GpuDevice] = []
    try:
        rows = csv.reader(io.StringIO(output), skipinitialspace=True)
        for row in rows:
            if not row:
                continue
            if len(row) != 4:
                raise ValueError(f"expected 4 columns, got {len(row)}")
            gpu_uuid, model, pci_address, driver_version = (item.strip() for item in row)
            devices.append(
                GpuDevice(
                    id=normalize_nvidia_uuid(gpu_uuid),
                    model=model,
                    pci_address=pci_address,
                    driver_version=driver_version,
                )
            )
    except (ValueError, TypeError) as exc:
        raise ProviderCapabilityError(f"could not parse nvidia-smi output: {exc}") from exc
    if not devices:
        raise ProviderCapabilityError("nvidia-smi reported no physical GPUs")
    return tuple(devices)


def cuda_probe(count: int) -> list[str]:
    """Execute and verify a kernel on each assigned GPU without image-specific packages."""
    from orbit.run import cudaprobe, guestd

    return [guestd.PYTHON["linux"], "-I", "-c", Path(cudaprobe.__file__).read_text(), str(count)]


async def check_cuda(client: GuestClient, devices: tuple[GpuDevice, ...], user: str) -> None:
    """Prove the Sandbox user can compute on the devices actually leased for this start."""
    code, _, err, timed_out = await client.exec(
        cuda_probe(len(devices)), run_as=user, timeout_sec=120
    )
    if code != 0 or timed_out:
        detail = "timed out" if timed_out else err.strip()[-2000:] or f"exit code {code}"
        ids = ", ".join(device.id for device in devices)
        raise ProviderStartError(f"CUDA probe failed on {ids}: {detail}")


class GpusBusy(ProviderCapacityError):
    """Local devices fit, but another process or Sandbox is using them."""

    def __init__(
        self, message: str, check: Callable[[], Awaitable[object]], candidates: tuple[str, ...]
    ) -> None:
        super().__init__(message)
        self.check = check
        self.candidates = frozenset(candidates)


async def when_idle(
    create: Callable[[], Awaitable[Sandbox]], ctx: EpisodeContext | None = None
) -> Sandbox:
    """Wait only on local whole GPU contention. Fleet Nodes report capacity directly."""
    waiting = False
    while True:
        started = time.monotonic()
        try:
            return await create()
        except GpusBusy as busy:
            check = busy.check
            if not waiting:
                logging.getLogger("orbit.execution").info("Waiting for idle GPUs: %s", busy)
                waiting = True
        # The failed attempt has released its lock and cleaned up. Charge a successful
        # boot to the phase as usual, but exclude the wait and unsuccessful attempts.
        timer = ctx.phase_timer if ctx is not None else None
        end = timer.when() if timer else None
        if timer is not None:
            timer.reschedule(None)
        try:
            # Poll only the admission records. A new disk, network and boot are
            # needed only once there is room. Admission rechecks under the lock.
            while True:
                await asyncio.sleep(5)
                try:
                    await check()
                except ProviderCapacityError:
                    continue
                break
        finally:
            if timer is not None and end is not None:
                elapsed = time.monotonic() - started
                timer.reschedule(end + elapsed)
                if ctx is not None and ctx.phase_deadline is not None:
                    ctx.phase_deadline += elapsed


class GpuLease:
    """Open file descriptors are the lease; process exit releases them."""

    def __init__(self, keys: tuple[str, ...], handles: tuple[BinaryIO, ...]) -> None:
        self.lease_id = uuid.uuid4().hex
        self.device_keys = keys
        self._handles = handles
        self.state: Literal["acquired", "attached", "released"] = "acquired"

    @classmethod
    def acquire(cls, candidates: tuple[str, ...], count: int, lock_dir: Path) -> GpuLease:
        if count < 1:
            raise ValueError("GPU lease count must be positive")
        keys = tuple(sorted(set(candidates)))
        if len(keys) < count:
            raise ProviderCapabilityError(
                f"task needs {count} GPUs but only {len(keys)} candidates are configured"
            )
        lock_dir.mkdir(parents=True, exist_ok=True)
        selected: list[str] = []
        handles: list[BinaryIO] = []
        for key in keys:
            path = lock_dir / f"{hashlib.sha256(key.encode()).hexdigest()}.lock"
            handle = path.open("a+b")
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                handle.close()
                continue
            selected.append(key)
            handles.append(handle)
            if len(selected) == count:
                return cls(tuple(selected), tuple(handles))
        for handle in handles:
            fcntl.flock(handle, fcntl.LOCK_UN)
            handle.close()
        raise ProviderCapabilityError(
            f"task needs {count} GPUs but only {len(selected)} are currently available"
        )

    def attach(self) -> None:
        if self.state == "acquired":
            self.state = "attached"

    def release(self) -> None:
        if self.state == "released":
            return
        for handle in self._handles:
            fcntl.flock(handle, fcntl.LOCK_UN)
            handle.close()
        self._handles = ()
        self.state = "released"
