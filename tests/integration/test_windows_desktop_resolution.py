"""One Windows disk starts its desktop at every resolution a Run asks for that its display
offers, and refuses one it does not, naming those it does."""

from __future__ import annotations

import os
import struct
import uuid
from pathlib import Path

import pytest

from orbit.core.errors import ProviderCapabilityError
from orbit.core.sandbox import DesktopResolution, SandboxRequest
from orbit.core.taskspec import NetworkPolicy, OperatingSystem, Resources
from tests.support import VM_PROVIDERS, vm_base_image, vm_provider

pytestmark = [pytest.mark.integration, pytest.mark.needs_docker]


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", VM_PROVIDERS)
async def test_one_windows_disk_serves_every_desktop_resolution(
    tmp_path: Path, backend: str
) -> None:
    provider, base = vm_provider(backend, tmp_path, windows=True)
    user = os.environ.get("ORBIT_TEST_WINDOWS_USER", "user")
    image = await vm_base_image(provider, base, windows=True, user=user)

    def request(resolution: DesktopResolution) -> SandboxRequest:
        return SandboxRequest(
            episode_id=f"resolution-{uuid.uuid4().hex[:8]}",
            os=OperatingSystem.WINDOWS,
            user=user,
            prepared_image=image,
            resources=Resources(cpus=2, memory_mb=8192),
            network=NetworkPolicy(mode="open"),
            desktop_resolution=resolution,
        )

    for resolution in (DesktopResolution(), DesktopResolution(width=1366, height=768)):
        async with await provider.create(request(resolution)) as sandbox:
            assert sandbox.allocation.desktop_resolution == resolution
            png = await sandbox.screenshot()
            assert struct.unpack(">II", png[16:24]) == (resolution.width, resolution.height)
    if backend == "gce":
        # GCE's display, with Google's driver, offers no mode larger than 1920x1440.
        with pytest.raises(ProviderCapabilityError, match=r"offers no 3200x1800 mode.*1920x1080"):
            await provider.create(request(DesktopResolution(width=3200, height=1800)))
