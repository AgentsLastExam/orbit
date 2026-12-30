"""Rootless Podman under Orbit's gVisor on this machine against the shared provider contract.

``ORBIT_TEST_PODMAN_STORE_DIR`` puts the store on the machine's own disk where Orbit's cache
is not, as on a cluster node whose home is a network filesystem.
"""

from __future__ import annotations

import pytest
from tests.support import CONTAINER_BASE, LIST_POLICIES, check_a_sealed_list, podman_provider

from orbit.core.sandbox import Identity, ImageRef, SandboxRequest
from orbit.core.taskspec import NetworkPolicy, Resources
from orbit.core.testkit import ProviderConformance
from orbit.run.framework import framework_identity
from orbit.run.providers import machine_arch, missing_features
from orbit.run.providers.docker import gvisor

pytestmark = [pytest.mark.conformance, pytest.mark.needs_podman]


class TestPodmanProvider(ProviderConformance):
    image = ImageRef(kind="container", reference=CONTAINER_BASE)
    gui_image = image
    framework = framework_identity(user="user", vm=False, arch=machine_arch())
    missing_features = staticmethod(missing_features)

    @pytest.fixture(autouse=True)
    def _provider(self) -> None:
        self.provider = podman_provider()

    async def request(self, **overrides: object) -> SandboxRequest:
        # The desktop, guestd and gVisor's kernel share what the Task asks for.
        overrides.setdefault("resources", Resources(cpus=2, memory_mb=2048))
        return await super().request(**overrides)

    @pytest.mark.asyncio
    async def test_a_restored_volume_uses_and_releases_the_roots_budget(self) -> None:
        """A live checkpoint fits once. Its sparse file stays sparse, the
        last hard link frees the payload and overwriting it costs one copy."""
        request = await self.request(
            resources=Resources(cpus=2, memory_mb=2048, storage_mb=256), volumes=("/srv",)
        )
        write = "head -c 185M /dev/urandom > /srv/weights"
        saved: list[str] = []
        try:
            async with await self.provider.create(request) as first:
                made = await first.exec(
                    [
                        "sh",
                        "-ec",
                        f"{write}; ln /srv/weights /srv/link; "
                        "dd if=/dev/urandom of=/sparse bs=4096 count=1 seek=131071; "
                        "sha256sum /srv/weights",
                    ],
                    timeout_sec=120,
                )
                assert made.ok, made.stderr
                saved.append((await first.snapshot(roles=("solver",), reason="first")).handle)
            async with await self.provider.create(
                request.model_copy(update={"snapshot": saved[0]})
            ) as second:
                full = await second.exec(
                    [
                        "sh",
                        "-ec",
                        'test "$(stat -c %s /sparse)" = 536870912; '
                        'test "$(stat -c %h /srv/link)" = 2; '
                        "rm /srv/weights; LC_ALL=C head -c 185M /dev/urandom > /extra",
                    ],
                    timeout_sec=120,
                )
                assert not full.ok and "No space left on device" in full.stderr, full
                # ptq receives freed blocks asynchronously.
                changed = await second.exec(
                    [
                        "sh",
                        "-ec",
                        "rm /extra /srv/link; "
                        "while [ $(df -B1M --output=avail / | tail -1) -lt 186 ]; "
                        "do sleep 1; done; "
                        f"{write}; sha256sum /srv/weights",
                    ],
                    timeout_sec=120,
                )
                assert changed.ok and made.stdout != changed.stdout, changed
                saved.append((await second.snapshot(roles=("solver",), reason="second")).handle)
            await self.provider.destroy_retained(saved.pop(0))
            async with await self.provider.create(
                request.model_copy(update={"snapshot": saved[0]})
            ) as third:
                restored = await third.exec(["sha256sum", "/srv/weights"])
                assert restored.ok and restored.stdout == changed.stdout, restored
        finally:
            for handle in saved:
                await self.provider.destroy_retained(handle)

    @pytest.mark.asyncio
    async def test_memory_pressure_is_confined_to_one_sandbox(self) -> None:
        small = await self.request(resources=Resources(cpus=1, memory_mb=1024))
        async with await self.provider.create(small) as first:
            assert first.allocation.memory_limited
            async with await self.provider.create(await self.request()) as second:
                for sandbox in (first, second):
                    visible = await sandbox.exec(["cat", "/proc/meminfo"])
                    total = int(visible.stdout.splitlines()[0].split()[1])
                    assert total == sandbox.request.resources.memory_mb * 1024
                # Bound the probe even on a regression that drops the kernel limit.
                pressure = await first.exec(
                    ["python3", "-c", "held = [bytearray(8 << 20) for _ in range(192)]"],
                    identity=Identity.AGENT,
                    timeout_sec=60,
                )
                assert not pressure.ok and not pressure.timed_out, pressure
                for sandbox, count in ((first, 1), (second, 0)):
                    events = await sandbox.exec(["cat", gvisor.OOM_KILLS])
                    assert f"oom_kill {count}" in events.stdout.splitlines(), events

    @pytest.mark.asyncio
    @pytest.mark.parametrize("policy", LIST_POLICIES)
    async def test_a_sealed_list_reaches_what_it_admits_through_the_relay(
        self, policy: NetworkPolicy
    ) -> None:
        await check_a_sealed_list(self.provider, self.request, policy)
