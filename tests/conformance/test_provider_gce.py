"""The GCE backend against the shared Provider contract.

Creates real, billable VMs in the Google Cloud project ``$ORBIT_TEST_GCE_CONFIG`` names, a
Run TOML whose ``sandbox.gce`` settings name a project ``orbit gce setup`` has prepared, and
is selected with ``-m needs_gce``. The image is the current Linux VM base, made a GCE base
image as a Task's is: the Provider makes a disk an image only for a Task's operating system
and account, which a bare reference does not name. GCE gives custom machines of whole
vCPU pairs and 256 MB steps; the request hook rounds the suite's small default resources up
to that, and to the memory the base's desktop needs, which the Provider itself does not do
in what it records.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from tests.support import LIST_POLICIES, VM_BASE, WINDOWS_BASE, check_a_sealed_list, gce_config

from orbit.core.sandbox import (
    DesktopResolution,
    Identity,
    ImageRef,
    PreparedTaskImage,
    Sandbox,
    SandboxRequest,
)
from orbit.core.taskspec import ImageKind, NetworkPolicy, OperatingSystem, Resources
from orbit.core.testkit import ProviderConformance
from orbit.run.framework import framework_identity
from orbit.run.providers.gce import GceProvider

pytestmark = [pytest.mark.conformance, pytest.mark.needs_gce]


@pytest.fixture(scope="module")
def base_image() -> PreparedTaskImage:
    """The Linux VM base as a GCE base image, made once per engine and project."""
    provider = GceProvider(gce_config())

    async def prepare() -> PreparedTaskImage:
        image, _ = await provider.images.base_image(
            ImageRef(kind=ImageKind.VM, reference=VM_BASE),
            operating_system=OperatingSystem.LINUX,
            user="user",
        )
        return image

    return asyncio.run(prepare())


def _even(cpus: int) -> int:
    return max(2, cpus + cpus % 2)


def _steps(memory_mb: int) -> int:
    return -(-memory_mb // 256) * 256


METADATA = "169.254.169.254"
#: Whether a name resolves, through the guest's own resolver.
_RESOLVE = """
import socket, sys
try:
    socket.getaddrinfo(sys.argv[1], 443)
    print(sys.argv[1], "resolved")
except OSError:
    print(sys.argv[1], "unresolved")
"""
#: Asks the resolver at ``$1`` for ``$2``'s address over UDP; prints the answer's response
#: code and how many records it holds, or ``none`` when no answer comes.
_ASK = r"""
import random, socket, struct, sys
server, name = sys.argv[1:]
query = struct.pack(">HHHHHH", random.getrandbits(16), 0x0100, 1, 0, 0, 0)
query += b"".join(bytes([len(part)]) + part.encode() for part in name.split(".")) + b"\0"
query += struct.pack(">HH", 1, 1)
asker = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
asker.settimeout(5)
try:
    asker.sendto(query, (server, 53))
    answer = asker.recv(4096)
except OSError:
    print("none")
else:
    flags, _, records = struct.unpack(">HHH", answer[2:8])
    print(flags & 0xF, records)
"""
#: The metadata server's token endpoint, which answers 404 to an instance without a service
#: account.
_TOKEN = [
    "-s",
    "-o",
    "/dev/null",
    "-w",
    "%{http_code}",
    "--max-time",
    "10",
    "-H",
    "Metadata-Flavor: Google",
    f"http://{METADATA}/computeMetadata/v1/instance/service-accounts/default/token",
]
#: As the agent on Windows: whether each name of ``$names`` resolves through the guest's
#: resolver, what the metadata server and a public resolver answer to a query for
#: example.com, and what the metadata server's token endpoint answers.
_WINDOWS_PROBE = r"""
$found = [ordered]@{}
foreach ($name in $names) {
    try { [Net.Dns]::GetHostAddresses($name) | Out-Null; $found[$name] = 'resolved' }
    catch { $found[$name] = 'unresolved' }
}
foreach ($server in @('169.254.169.254', '8.8.8.8')) {
    $answer = Resolve-DnsName example.com -Type A -Server $server -DnsOnly -QuickTimeout `
        -ErrorAction SilentlyContinue -ErrorVariable failed
    $found[$server] = if ($answer) { 'answered' } elseif ($failed) { 'none' } else { 'empty' }
}
try {
    Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 -Headers @{'Metadata-Flavor' = 'Google'} `
        "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token" |
        Out-Null
    $found['token'] = 'given'
} catch { $found['token'] = [int]$_.Exception.Response.StatusCode }
$found | ConvertTo-Json -Compress
"""


async def _probe(sandbox: Sandbox, operating_system: OperatingSystem, *names: str) -> dict:
    """As the agent: whether each of ``names`` resolves through the guest's resolver
    (``resolved`` or ``unresolved``), what the metadata server and a public resolver answer
    a query for example.com (``answered``, ``empty`` or ``none``), and the status the
    metadata server's token endpoint answers (``token``)."""
    if operating_system is OperatingSystem.WINDOWS:
        listed = ", ".join(f"'{name}'" for name in names)
        script = f"$names = @({listed})\n{_WINDOWS_PROBE}"
        result = await sandbox.exec(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            identity=Identity.AGENT,
            timeout_sec=120,
        )
        return json.loads(result.stdout)
    found: dict[str, object] = {}
    for name in names:
        result = await sandbox.exec(["python3", "-c", _RESOLVE, name], identity=Identity.AGENT)
        found[name] = result.stdout.split()[-1]
    for server in (METADATA, "8.8.8.8"):
        result = await sandbox.exec(
            ["python3", "-c", _ASK, server, "example.com"], identity=Identity.AGENT
        )
        said = result.stdout.split()
        if said == ["none"]:
            found[server] = "none"
        else:
            code, records = said
            found[server] = "answered" if code == "0" and records != "0" else "empty"
    token = await sandbox.exec(["curl", *_TOKEN], identity=Identity.AGENT)
    found["token"] = int(token.stdout) if token.stdout.isdigit() else token.stdout + token.stderr
    return found


class TestGceProvider(ProviderConformance):
    """Every assertion in the shared suite, run against a GCE VM."""

    framework = framework_identity(user="user", vm=True)
    #: A guest's tasks are its kernel's.
    pids_limit = None
    #: GCE's display offers a Linux desktop no mode wider than 1360x768.
    resolution = DesktopResolution(width=1280, height=720)

    @pytest.fixture(autouse=True)
    def _provider(self, base_image: PreparedTaskImage) -> None:
        self.provider = GceProvider(gce_config())
        self.image = base_image
        # The base boots a GNOME desktop, so the GUI half of the suite runs against it.
        self.gui_image = base_image

    async def request(self, **overrides: object) -> SandboxRequest:
        resources = overrides.get("resources", Resources(cpus=2, memory_mb=4096))
        assert isinstance(resources, Resources)
        if resources.gpus == 0:
            cpus = _even(resources.cpus)
            overrides["resources"] = resources.model_copy(
                update={
                    "cpus": cpus,
                    "memory_mb": max(_steps(resources.memory_mb), 4096, 512 * cpus),
                }
            )
        return await super().request(**overrides)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("policy", LIST_POLICIES)
    async def test_a_sealed_list_reaches_what_it_admits_through_the_relay(
        self, policy: NetworkPolicy
    ) -> None:
        await check_a_sealed_list(self.provider, self.request, policy)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operating_system", [OperatingSystem.LINUX, OperatingSystem.WINDOWS])
    async def test_a_sealed_guest_resolves_no_name_and_holds_no_token(
        self, operating_system: OperatingSystem
    ) -> None:
        """The metadata server, which no firewall stops, answers a sealed guest no name, even
        one it resolved while open, and gives it no credential: the network's DNS policy
        forwards its queries nowhere, the guest asks public resolvers it reaches only while
        open, which the Provider sets for Windows at every start, sealing empties its cache
        of names, and the instance has no service account."""
        if operating_system is OperatingSystem.WINDOWS:
            image, _ = await self.provider.images.base_image(
                ImageRef(kind=ImageKind.VM, reference=WINDOWS_BASE),
                operating_system=OperatingSystem.WINDOWS,
                user="user",
            )
            request = await self.request(
                image=image,
                os=OperatingSystem.WINDOWS,
                resources=Resources(cpus=2, memory_mb=8192),
            )
        else:
            request = await self.request()
        async with await self.provider.create(request) as sandbox:
            await sandbox.open_egress()
            opened = await _probe(sandbox, operating_system, "example.com")
            assert opened["example.com"] == "resolved", opened
            await sandbox.close_egress()
            sealed = await _probe(sandbox, operating_system, "example.com", "github.com")
            assert sealed["example.com"] == sealed["github.com"] == "unresolved", sealed
            # No record from the metadata server, SERVFAIL as measured; nothing from a public
            # resolver.
            assert sealed[METADATA] != "answered" and sealed["8.8.8.8"] == "none", sealed
            assert sealed["token"] == 404, sealed
