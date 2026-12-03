"""Rootless Podman under Orbit's gVisor on this machine against the shared provider contract.

``ORBIT_TEST_PODMAN_STORE_DIR`` puts the store on the machine's own disk where Orbit's cache
is not, as on a cluster node whose home is a network filesystem.
"""

from __future__ import annotations

import pytest
from tests.support import CONTAINER_BASE, LIST_POLICIES, check_a_sealed_list, podman_provider

from orbit.core.sandbox import ImageRef, SandboxRequest
from orbit.core.taskspec import NetworkPolicy, Resources
from orbit.core.testkit import ProviderConformance
from orbit.run.framework import framework_identity
from orbit.run.providers import machine_arch, missing_features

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
    @pytest.mark.parametrize("policy", LIST_POLICIES)
    async def test_a_sealed_list_reaches_what_it_admits_through_the_relay(
        self, policy: NetworkPolicy
    ) -> None:
        await check_a_sealed_list(self.provider, self.request, policy)
