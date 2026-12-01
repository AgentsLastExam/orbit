"""Windows and Linux VMs on Google Compute Engine.

A GCE Sandbox is a VM as QEMU's is, booted from a disk that carries the framework, and
reached as a Daytona sandbox is, only by connections the Host opens:

* **Image.** A GCE image this Provider prepared (``images.py``): a whole disk, framed for
  GCE, which the Sandbox's boot disk is made from. A snapshot is the stopped boot disk
  itself, which every Sandbox booted from it gets a clone of.
* **Channel.** guestd listens on its port, which the VPC's firewall opens to IAP's range
  alone. The Host reaches it through an IAP tunnel (``iap.py``) and authenticates with a
  fresh token, which the first connection claims. One more guestd connection carries the
  Gateway, and under ``allowlist`` or ``blocklist`` the egress proxy, onto the guest's
  loopback (``tunnel.py``).
* **Network.** The VPC that ``orbit gce setup`` makes denies every Sandbox all egress and
  lets out only an instance with the tag ``orbit-egress-open``, which also needs an
  external address to leave by. Opening gives it both; sealing takes both away and waits
  until a connection opened while it was open has died, since a firewall change stops new
  connections only. The metadata server's DNS resolves nothing in that VPC; the guest asks
  public resolvers, over its own egress.
* **Identity.** No service account, so the metadata server gives no token to anything in
  the guest, and the metadata holds nothing secret: whether the agent may elevate
  (``orbit-sudo``) and the volumes to mount (``orbit-volumes``).
* **Lifetime.** Every instance is deleted by GCE itself once its lifetime has passed, so a
  Host that dies leaks nothing for long.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import shutil
import uuid
from collections.abc import Awaitable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from orbit.core.capability import Arch, CapabilityProfile, SandboxNeeds, accepts_model
from orbit.core.config import GceProviderConfig
from orbit.core.errors import (
    ConfigError,
    GuestUnreachableError,
    ProviderCapabilityError,
    ProviderCapacityError,
    ProviderStartError,
)
from orbit.core.ids import content_hash
from orbit.core.sandbox import (
    DesktopResolution,
    GpuAllocation,
    GpuDevice,
    Identity,
    ImageKind,
    ImageRef,
    PreparedTaskImage,
    Provider,
    ResolvedImage,
    ResourceAllocation,
    RetainedSandbox,
    SandboxRequest,
    SandboxRole,
    SandboxState,
)
from orbit.core.taskspec import NetworkMode, OperatingSystem
from orbit.run import guestd
from orbit.run.gpu import parse_nvidia_smi
from orbit.run.providers import relay, vm_guest
from orbit.run.providers.desktop import require_resolution
from orbit.run.providers.gce.api import (
    EPISODE_LABEL,
    GCLOUD,
    MANAGED_LABEL,
    RETENTION_LABEL,
    ROLE_LABEL,
    GceApi,
    GceError,
    label_value,
    last_segment,
    resource_name,
)
from orbit.run.providers.gce.iap import IapTunnel
from orbit.run.providers.gce.machines import (
    GceMachine,
    build_machines,
    machines_for,
    offered_gpus,
)
from orbit.run.providers.gce.setup import (
    OPEN_TAG,
    SANDBOX_TAG,
    missing_setup,
    subnet_name,
    zone_region,
)
from orbit.run.providers.privileges import set_and_prove_elevation
from orbit.run.providers.runner import Console, connect_guest, issue_guest_token, read_guest_token
from orbit.run.providers.storage import disk_mb
from orbit.run.providers.tunnel import (
    EGRESS_PROBE,
    PROXY_PORT,
    GatewayTunnel,
    GuestdEndpoint,
    TunneledSandbox,
    handshakes,
    tunnel_plan,
)
from orbit.run.sources import cache_root
from orbit.run.transport import GuestClient

if TYPE_CHECKING:
    from orbit.run.providers.gce.images import GceImages

__all__ = [
    "HANDLE_PREFIX",
    "SNAPSHOT_PREFIX",
    "GceProvider",
    "GceSandbox",
]

HANDLE_PREFIX = "gce:"
SNAPSHOT_PREFIX = f"{HANDLE_PREFIX}snapshot:"
#: The external address an open Sandbox's interface has, by which its traffic leaves.
ACCESS_CONFIG = "orbit-egress"
#: The boot disk's device name in its instance.
BOOT_DEVICE = "orbit-boot"
#: The smallest boot disk GCE makes of each type, in GiB.
_SMALLEST_DISK_GB = {"pd-balanced": 10, "hyperdisk-balanced": 4}
#: The label of an image a VM saved: what its root held then, in MiB, by which a disk made
#: from the image is sized.
USED_LABEL = "orbit-run-used-mb"
#: Instance metadata the guest reads as it boots: whether the agent may elevate, which the
#: Windows boot service reads (``1`` grants), and the volumes to mount, which a Linux
#: guest's volume unit reads (``guest_volumes.py``).
SUDO_METADATA = "orbit-sudo"
VOLUMES_METADATA = "orbit-volumes"
#: How long a VM may take from the create call until guestd answers: several times what one
#: took (the README's costs), as a GPU machine or a cold zone takes longer.
BOOT_TIMEOUT_SEC = 900
#: How long guestd may take to answer once its port does.
_CONNECT_TIMEOUT_SEC = 120
#: A create GCE has not finished in this long has failed; a large disk takes a few minutes.
_INSERT_TIMEOUT_SEC = 900
#: How long a cancelled create waits for GCE's answer to it before looking the instance up.
_CREATE_REPLY_SEC = 30
#: From a guest's shutdown until GCE shows the instance stopped, which takes Windows minutes
#: (AGENTS.md, "A snapshot is the stopped disk").
_POWER_OFF_TIMEOUT_SEC = 600
#: How long an instance GCE failed to create may take to be gone.
_GONE_TIMEOUT_SEC = 300
#: GCE makes one clone of a disk, or of any clone of it, at a time and refuses another for a
#: while with this code (AGENTS.md): Sandboxes booted at once from one snapshot take turns.
_CLONE_RATE_CODE = "RESOURCE_OPERATION_RATE_EXCEEDED"
_CLONE_RETRY_SEC = 10
_CLONE_WAIT_SEC = 900
#: How long opening, until steady, and sealing may take: several times what they took (the
#: README's costs).
_OPEN_TIMEOUT_SEC = 180
_SEAL_TIMEOUT_SEC = 90
#: How long the canary may live: its connection, the seal, and the wait for both to show.
_CANARY_LIFETIME_SEC = 180
#: How long a canary may take to hold its connection, and how many are started, one after
#: another, before a seal fails for want of one: GCE refuses some new connections even
#: while the network is open (AGENTS.md, "A firewall change leaves connections open").
_CANARY_START_SEC = 60
_CANARY_STARTS = 3
#: How many handshakes at once, each a connection of its own, a round of probing makes. The
#: network is open once every one of every round has gone through for ``_STEADY_SEC``, and
#: closed once none of a round has, twice in a row: for seconds after an opening first let
#: a connection through, GCE dropped some new ones (AGENTS.md). A round that fails takes its
#: 3 s timeout.
_PARALLEL_HANDSHAKES = 8
_STEADY_SEC = 10.0
_HANDSHAKES_IN_A_ROW = 2
_PROBE_INTERVAL_SEC = 1.5
_NVIDIA_QUERY = "uuid,name,pci.bus_id,driver_version"
_NVIDIA_SMI = {
    OperatingSystem.LINUX: "/usr/bin/nvidia-smi",
    OperatingSystem.WINDOWS: r"C:\Windows\System32\nvidia-smi.exe",
}

#: The guest's resolvers. GCE's own, the metadata server, resolves nothing in Orbit's VPC
#: (its DNS policy forwards every query to an address that answers none), and no firewall
#: stops a query to it; public resolvers are reached, as anything else, only while the
#: Sandbox's egress is open. A Linux image sets them as GCE adapts it (``images.py``).
_WINDOWS_DNS = r"""
$ErrorActionPreference = 'Stop'
$adapters = @(Get-NetAdapter | Where-Object { $_.Status -eq 'Up' })
if (-not $adapters) { throw 'no network adapter is up' }
foreach ($adapter in $adapters) {
    Set-DnsClientServerAddress -InterfaceIndex $adapter.ifIndex `
        -ServerAddresses @('8.8.8.8', '1.1.1.1')
}
Clear-DnsClientCache
"""

#: Run as root in a Linux guest: the hostname, and its first label, at 127.0.1.1 in
#: /etc/hosts, in place of any name there before.
_LOCAL_NAME = r"""
set -eu
name=$(cat /proc/sys/kernel/hostname)
sed -i '/^127\.0\.1\.1[[:space:]]/d' /etc/hosts
printf '127.0.1.1\t%s %s\n' "$name" "${name%%.*}" >> /etc/hosts
"""

#: Run as the agent on the framework's Python, with a width and a height. Finds the agent's
#: X session from its own processes, as guestd does, and sets its first connected output to
#: that mode. Prints the output, the modes it offers, and how ``xrandr`` ended.
_LINUX_RESOLUTION = r"""
import json, os, subprocess, sys
wanted = f"{sys.argv[1]}x{sys.argv[2]}"
session = {"DISPLAY": ":0"}
for name in os.listdir("/proc"):
    if not name.isdigit():
        continue
    try:
        if os.stat("/proc/" + name).st_uid != os.getuid():
            continue
        with open("/proc/" + name + "/environ", "rb") as handle:
            raw = handle.read()
    except OSError:
        continue
    found = dict(i.split("=", 1) for i in raw.decode("utf-8", "replace").split("\0") if "=" in i)
    if found.get("DISPLAY") and found.get("XAUTHORITY"):
        session = {"DISPLAY": found["DISPLAY"], "XAUTHORITY": found["XAUTHORITY"]}
        break
environment = {**os.environ, **session}
query = subprocess.run(["xrandr", "--query"], env=environment, capture_output=True, text=True)
if query.returncode:
    print(json.dumps({"error": query.stderr.strip() or "xrandr --query failed"}))
    raise SystemExit
output, modes = None, []
for line in query.stdout.splitlines():
    if not line.startswith((" ", "\t")):
        if output is not None:
            break
        fields = line.split()
        if len(fields) > 1 and fields[1] == "connected":
            output = fields[0]
    elif output is not None and line.split():
        modes.append(line.split()[0])
if output is None:
    print(json.dumps({"error": "xrandr shows no connected output"}))
    raise SystemExit
result = {"output": output, "modes": modes, "code": None, "stderr": ""}
if wanted in modes:
    done = subprocess.run(
        ["xrandr", "--output", output, "--mode", wanted],
        env=environment, capture_output=True, text=True,
    )
    result.update(code=done.returncode, stderr=done.stderr.strip())
print(json.dumps(result))
"""

#: Run on the framework's Python in the guest with a width and a height: the sizes the
#: primary display offers, and what ``ChangeDisplaySettingsExW`` returned for the one asked
#: for, or null when it is not among them. The size is kept in the registry too, so the
#: desktop keeps it when its session starts again.
_WINDOWS_RESOLUTION = r"""
import ctypes, json, sys
from ctypes import wintypes as w

class DisplayDevice(ctypes.Structure):
    _fields_ = [("cb", w.DWORD), ("name", w.WCHAR * 32), ("string", w.WCHAR * 128),
                ("flags", w.DWORD), ("id", w.WCHAR * 128), ("key", w.WCHAR * 128)]

class DevMode(ctypes.Structure):
    _fields_ = [
        ("device", w.WCHAR * 32), ("spec_version", w.WORD), ("driver_version", w.WORD),
        ("size", w.WORD), ("driver_extra", w.WORD), ("fields", w.DWORD),
        ("position_x", w.LONG), ("position_y", w.LONG), ("orientation", w.DWORD),
        ("fixed_output", w.DWORD), ("color", w.SHORT), ("duplex", w.SHORT),
        ("y_resolution", w.SHORT), ("tt_option", w.SHORT), ("collate", w.SHORT),
        ("form_name", w.WCHAR * 32), ("log_pixels", w.WORD), ("bits_per_pel", w.DWORD),
        ("width", w.DWORD), ("height", w.DWORD), ("display_flags", w.DWORD),
        ("frequency", w.DWORD), ("icm_method", w.DWORD), ("icm_intent", w.DWORD),
        ("media_type", w.DWORD), ("dither_type", w.DWORD), ("reserved_1", w.DWORD),
        ("reserved_2", w.DWORD), ("panning_width", w.DWORD), ("panning_height", w.DWORD),
    ]

ATTACHED_TO_DESKTOP, PRIMARY_DEVICE = 0x1, 0x4
PELS_WIDTH, PELS_HEIGHT = 0x80000, 0x100000
UPDATE_REGISTRY = 0x1
user32 = ctypes.WinDLL("user32")
wanted = (int(sys.argv[1]), int(sys.argv[2]))
index, primary = 0, None
while True:
    device = DisplayDevice(cb=ctypes.sizeof(DisplayDevice))
    if not user32.EnumDisplayDevicesW(None, index, ctypes.byref(device), 0):
        break
    if device.flags & ATTACHED_TO_DESKTOP and device.flags & PRIMARY_DEVICE:
        primary = device.name
        break
    index += 1
if primary is None:
    print(json.dumps({"error": "no display is attached to the desktop as its primary one"}))
    raise SystemExit
modes, index = set(), 0
mode = DevMode(size=ctypes.sizeof(DevMode))
while user32.EnumDisplaySettingsW(primary, index, ctypes.byref(mode)):
    modes.add((mode.width, mode.height))
    index += 1
result = None
if wanted in modes:
    change = DevMode(size=ctypes.sizeof(DevMode), fields=PELS_WIDTH | PELS_HEIGHT,
                     width=wanted[0], height=wanted[1])
    result = user32.ChangeDisplaySettingsExW(
        primary, ctypes.byref(change), None, UPDATE_REGISTRY, None)
print(json.dumps({"display": primary, "modes": sorted(modes), "result": result}))
"""


#: How long ago the guest booted, in seconds.
_UPTIME = """
import ctypes, sys
if sys.platform == "win32":
    kernel = ctypes.windll.kernel32
    kernel.GetTickCount64.restype = ctypes.c_uint64
    print(kernel.GetTickCount64() / 1000)
else:
    print(open("/proc/uptime").read().split()[0])
"""

#: Run on the framework's Python with ``host:port``, a name it serves, and a lifetime: opens
#: one TLS connection to it and keeps using it, a request a second, printing ``connected``
#: once it works and ``broken`` once it does not. A connection the host closes cleanly is
#: opened again, which works while new connections are let out.
_CANARY = r"""
import socket, ssl, sys, time
host, _, port = sys.argv[1].rpartition(":")
name, limit = sys.argv[2], time.monotonic() + float(sys.argv[3])
context = ssl.create_default_context()
context.check_hostname = False
context.verify_mode = ssl.CERT_NONE
request = f"HEAD / HTTP/1.1\r\nHost: {name}\r\nConnection: keep-alive\r\n\r\n".encode()


class Closed(Exception):
    pass


def connect():
    raw = socket.create_connection((host, int(port)), timeout=5)
    return context.wrap_socket(raw, server_hostname=name)


def use(connection):
    connection.settimeout(5)
    connection.sendall(request)
    answer = b""
    while b"\r\n\r\n" not in answer:
        try:
            chunk = connection.recv(65536)
        except ssl.SSLZeroReturnError:
            chunk = b""
        if not chunk:
            raise Closed
        answer += chunk


try:
    connection = connect()
    use(connection)
except (OSError, Closed) as error:
    print("unconnected", error, flush=True)
    raise SystemExit
print("connected", flush=True)
while time.monotonic() < limit:
    try:
        use(connection)
    except Closed:
        try:
            connection = connect()
            continue
        except OSError as error:
            print("broken", error, flush=True)
            raise SystemExit
    except OSError as error:
        print("broken", error, flush=True)
        raise SystemExit
    time.sleep(1)
print("alive", flush=True)
"""


@dataclass(frozen=True)
class _Placed:
    """Where an instance was created, and on what."""

    zone: str
    machine: GceMachine
    disk_gb: int
    """Its boot disk's size, as it was made."""


@dataclass(frozen=True)
class _Boot:
    """What a Sandbox boots from: one of this Provider's images, or a snapshot's disk."""

    resolved: ResolvedImage
    image: str | None
    """The GCE image's resource path."""
    image_gb: int
    """The image's or the snapshot disk's size."""
    snapshot: dict[str, Any] | None
    """The snapshot's record."""
    used_mb: int | None = None
    """What the root of the image or the snapshot held as it was saved, in MiB; none for an
    image Orbit imported, which counts its whole size."""


class _Canary:
    """A connection the guest keeps open while its Sandbox is sealed, which tells when
    connections opened before the seal have died."""

    def __init__(self) -> None:
        self.connected = asyncio.Event()
        self.broken = asyncio.Event()
        self.said = ""
        self._buffer = b""

    async def sink(self, stream: Literal["stdout", "stderr"], data: bytes) -> None:
        if stream != "stdout":
            return
        self._buffer += data
        *lines, self._buffer = self._buffer.split(b"\n")
        for line in lines:
            text = line.decode("utf-8", "replace").strip()
            self.said = text or self.said
            if text == "connected":
                self.connected.set()
            elif text.startswith("broken"):
                self.broken.set()


class GceSandbox(TunneledSandbox):
    """One GCE instance, driven through guestd over an IAP tunnel."""

    fetches_files = True

    def __init__(
        self,
        *,
        sandbox_id: str,
        request: SandboxRequest,
        provider: GceProvider,
        zone: str,
        name: str,
        token: str,
        storage: Path,
        iap: IapTunnel,
        client: GuestClient,
        file_client: GuestClient,
        tunnel: GatewayTunnel | None,
        local_gateway: str | None,
        listeners: list[tuple[int, int]],
        targets: list[tuple[str, int]],
        console: Console | None,
        resolved_image: ResolvedImage,
        allocation: ResourceAllocation,
        agent_user: str,
        agent_home: str,
        sealed: bool = False,
    ) -> None:
        super().__init__(
            sandbox_id=sandbox_id,
            request=request,
            resolved_image=resolved_image,
            allocation=allocation,
            agent_user=agent_user,
            agent_home=agent_home,
        )
        self._provider = provider
        self._api = provider.api
        self.zone = zone
        self.name = name
        self._token = token
        self._storage = storage
        self._iap = iap
        self._client = client
        self._file_client = file_client
        self._tunnel = tunnel
        self._local_gateway = local_gateway
        self._listeners = listeners
        self._targets = targets
        self._console = console
        self._sealed = sealed
        #: Whether a seal took the tag or the address away and has not yet seen the
        #: connections opened while open die, as one cut short has not.
        self._unproven_seal = False
        #: The loopback address guestd relays the agent to the egress proxy from, while sealed.
        self._relay: str | None = None
        self.state = SandboxState.READY

    @property
    def _python(self) -> str:
        return guestd.PYTHON[self.request.os.value]

    async def upload_dir(
        self, source: str, target: str, *, identity: Identity = Identity.FRAMEWORK
    ) -> None:
        await super().upload_dir(source, target, identity=identity)
        if self.request.os is OperatingSystem.WINDOWS:
            await vm_guest.reset_windows_acl(self._client, str(target), agent=self._as(identity))

    # --- egress ----------------------------------------------------------------

    async def open_egress(self) -> None:
        """Give the instance an external address and the open tag, then wait until every
        one of several TLS handshakes with a public host, made at once from inside, has
        completed, round after round, for ``_STEADY_SEC``."""
        if self.request.network.mode is NetworkMode.OPEN:
            return
        # Open, the account's programs go straight out again.
        await relay.stop(self._client, self.request)
        self._relay = None
        instance = await self._instance()
        if not _access_configs(instance):
            await self._api.add_access_config(self.zone, self.name, access_config=ACCESS_CONFIG)
        if OPEN_TAG not in _tags(instance):
            await self._set_tags(add=OPEN_TAG)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _OPEN_TIMEOUT_SEC
        steady: float | None = None
        # For seconds after it first lets a connection through, GCE drops some new ones.
        while True:
            made = await handshakes(self._client, self.request.os, attempts=_PARALLEL_HANDSHAKES)
            now = loop.time()
            if made < _PARALLEL_HANDSHAKES:
                steady = None
            elif steady is None:
                steady = now
            elif now - steady >= _STEADY_SEC:
                break
            if now >= deadline:
                raise ProviderStartError(
                    f"{self.name} did not reach a public host steadily within "
                    f"{_OPEN_TIMEOUT_SEC}s of getting its external address"
                )
            await asyncio.sleep(_PROBE_INTERVAL_SEC)
        # Open again, the next seal's canary watches whatever an earlier one left.
        self._unproven_seal = False
        self._sealed = False

    async def close_egress(self) -> None:
        """Take the open tag and the external address away, and wait until a connection
        the guest opened while open, the canary, has died and new ones fail: GCE's firewall
        stops new connections only, and those already open die once the address is gone.
        Then forget the names resolved while open, and relay the agent to the egress proxy,
        for a proxied policy."""
        if self.request.network.mode is NetworkMode.OPEN:
            return
        instance = await self._instance()
        if self._unproven_seal or (_access_configs(instance) and OPEN_TAG not in _tags(instance)):
            # A seal cut short may have taken the tag, which a canary needs to connect, and
            # left connections it did not see die: open again, so that this one can.
            await self.open_egress()
            instance = await self._instance()
        has_address = bool(_access_configs(instance))
        canary_client: GuestClient | None = None
        canary: tuple[_Canary, asyncio.Future[Any]] | None = None
        try:
            if has_address:
                canary_client = await connect_guest(
                    self._iap.local_port, self._token, timeout_sec=_CONNECT_TIMEOUT_SEC
                )
                canary = await self._start_canary(canary_client)
                self._unproven_seal = True
            if OPEN_TAG in _tags(instance):
                await self._set_tags(remove=OPEN_TAG)
            for config in _access_configs(instance):
                await self._api.delete_access_config(
                    self.zone, self.name, access_config=str(config.get("name") or ACCESS_CONFIG)
                )
            if canary is not None:
                await self._sealed_off(*canary)
                await _forget_names(self._client, self.request.os)
        finally:
            if canary is not None:
                await _ended(canary[1])
            if canary_client is not None:
                with contextlib.suppress(Exception):
                    await canary_client.close()
        self._unproven_seal = False
        self._relay = await relay.start(
            self._client,
            self.request,
            self.allocation,
            proxy=f"http://127.0.0.1:{PROXY_PORT}",
            host="127.0.0.1",
        )
        self._sealed = True

    async def _start_canary(self, client: GuestClient) -> tuple[_Canary, asyncio.Future[Any]]:
        """Start the canary on ``client`` and wait until it holds its connection. One that
        could open none is started again, ``_CANARY_STARTS`` times in all, as GCE refuses
        some new connections even while open; then the seal fails, as without a connection
        to watch its wait would prove nothing."""
        said = ""
        for _ in range(_CANARY_STARTS):
            canary = _Canary()
            watching = asyncio.ensure_future(
                client.exec(
                    [
                        self._python,
                        "-I",
                        "-c",
                        _CANARY,
                        *EGRESS_PROBE,
                        str(_CANARY_LIFETIME_SEC),
                    ],
                    timeout_sec=_CANARY_LIFETIME_SEC,
                    output_sink=canary.sink,
                )
            )
            waiting = asyncio.ensure_future(canary.connected.wait())
            try:
                await asyncio.wait(
                    {waiting, watching},
                    timeout=_CANARY_START_SEC,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if canary.connected.is_set():
                    return canary, watching
                if not canary.said.startswith("unconnected"):
                    if watching.done():
                        _, stdout, stderr, _ = watching.result()
                        raise ProviderStartError(
                            f"the canary of {self.name} did not start: "
                            f"{(stderr or stdout).strip()[-500:]}"
                        )
                    raise ProviderStartError(
                        f"the canary of {self.name} opened no connection within "
                        f"{_CANARY_START_SEC}s"
                    )
                said = canary.said
            except BaseException:
                await _ended(watching)
                raise
            finally:
                waiting.cancel()
            await _ended(watching)
        raise ProviderStartError(
            f"the canary of {self.name} opened no connection in {_CANARY_STARTS} starts "
            f"({said}), so the seal could not tell when connections opened while open die"
        )

    async def _sealed_off(self, canary: _Canary, watching: asyncio.Future[Any]) -> None:
        """Wait until the canary's connection has died and a new connection fails. A canary
        that ends without seeing its connection break, its guestd connection lost among
        others, fails the seal: it proved nothing."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _SEAL_TIMEOUT_SEC
        refused = 0
        while True:
            alive = not canary.broken.is_set()
            if alive and watching.done():
                failure = watching.exception() if not watching.cancelled() else None
                raise ProviderStartError(
                    f"the canary of {self.name} ended before its connection broke "
                    f"({failure or canary.said}), so the seal could not tell when "
                    "connections opened while open die"
                )
            if alive or await handshakes(
                self._client, self.request.os, attempts=_PARALLEL_HANDSHAKES
            ):
                refused = 0
            else:
                refused += 1
                if refused >= _HANDSHAKES_IN_A_ROW:
                    return
                continue
            if loop.time() >= deadline:
                why = (
                    f"a connection it opened while open still works ({canary.said})"
                    if alive
                    else "it still reaches a public host"
                )
                raise ProviderStartError(
                    f"{self.name} was not sealed {_SEAL_TIMEOUT_SEC}s after its external "
                    f"address was taken away: {why}"
                )
            await asyncio.sleep(_PROBE_INTERVAL_SEC)

    async def _instance(self) -> dict[str, Any]:
        instance = await self._api.get_instance(self.zone, self.name)
        if instance is None:
            raise ProviderStartError(f"the instance {self.name} in {self.zone} is gone")
        return instance

    async def _set_tags(self, *, add: str | None = None, remove: str | None = None) -> None:
        """Change one tag, against the fingerprint the tags have now; once again if another
        change came between."""
        for attempt in range(2):
            instance = await self._instance()
            tags = [tag for tag in _tags(instance) if tag != remove]
            if add is not None and add not in tags:
                tags.append(add)
            fingerprint = str((instance.get("tags") or {}).get("fingerprint") or "")
            try:
                await self._api.set_tags(self.zone, self.name, tags, fingerprint=fingerprint)
                return
            except GceError as error:
                if error.status != 412 or attempt:
                    raise

    # --- images ----------------------------------------------------------------

    async def save_image(
        self, image_name: str, *, labels: Mapping[str, str], description: str
    ) -> dict[str, Any]:
        """Power the guest off from inside, make the GCE image ``image_name`` of its boot
        disk, labelled with what its root holds, and delete the instance; the image as GCE
        describes it, whose ``id`` is its identity there."""
        _, used_mb = await vm_guest.root_held(
            self._client, self.request.os, self._storage, name=self.name
        )
        await self._power_off()
        await self._api.insert_image(
            image_name,
            labels={**labels, USED_LABEL: str(used_mb)},
            zone=self.zone,
            disk=self.name,
            description=description,
        )
        await self._api.delete_instance(self.zone, self.name)
        image = await self._api.get_image(image_name)
        if image is None:
            raise ProviderStartError(f"GCE made the image {image_name} and then lost it")
        return image

    async def reboot(self) -> None:
        """Restart the guest from inside and connect to guestd again once it has booted
        anew, as its uptime shows; the same token is claimed again."""
        await self._disconnect(iap=False)
        client = await connect_guest(
            self._iap.local_port, self._token, timeout_sec=_CONNECT_TIMEOUT_SEC
        )
        loop = asyncio.get_running_loop()
        try:
            if self.request.os is OperatingSystem.WINDOWS:
                command = ["shutdown.exe", "/r", "/t", "1"]
            else:
                code, _, stderr, timed_out = await client.exec(["sync"], timeout_sec=300)
                if code != 0 or timed_out:
                    raise ProviderStartError(f"could not flush {self.name}: {stderr}")
                command = ["systemctl", "reboot", "--no-block"]
            asked = loop.time()
            code, _, stderr, timed_out = await client.exec(command, timeout_sec=30)
            if code != 0 or timed_out:
                raise ProviderStartError(f"could not restart {self.name}: {stderr}")
        finally:
            await client.close()
        deadline = asked + BOOT_TIMEOUT_SEC
        while True:
            client = None
            try:
                client = await connect_guest(
                    self._iap.local_port, self._token, timeout_sec=10, console=self._console
                )
                if await _uptime(client, self.request.os) < loop.time() - asked:
                    break
            except (ProviderStartError, GuestUnreachableError):
                pass  # the new guest not up yet, or the one asked going down as it answers
            if client is not None:
                await client.close()  # the guest that was asked, still going down
            if loop.time() >= deadline:
                raise ProviderStartError(
                    f"{self.name} did not come back within {BOOT_TIMEOUT_SEC}s of its restart"
                )
            await asyncio.sleep(3)
        self._client = client
        self._file_client = await connect_guest(
            self._iap.local_port, self._token, timeout_sec=_CONNECT_TIMEOUT_SEC
        )
        if self._listeners:
            self._tunnel = GatewayTunnel(
                GuestdEndpoint("127.0.0.1", self._iap.local_port, self._token),
                listeners=self._listeners,
                targets=self._targets,
            )
            await self._tunnel.start()

    # --- snapshots -------------------------------------------------------------

    async def snapshot(
        self, *, roles: tuple[Literal["solver", "verifier"], ...], reason: str
    ) -> RetainedSandbox:
        """Power the guest off and keep its boot disk, labelled, as the snapshot; the
        instance is deleted. Its record on the Host says what boots from it, and what its
        root holds over the Task's image and in all (``vm_guest.root_held``). A save that
        fails keeps nothing."""
        written_mb, used_mb = await vm_guest.root_held(
            self._client, self.request.os, self._storage, name=self.name
        )
        await self._power_off()
        handle = f"{SNAPSHOT_PREFIX}{self.zone}/{self.name}"
        try:
            disk = await self._api.get_disk(self.zone, self.name)
            if disk is None:
                raise ProviderStartError(f"the boot disk of {self.name} is gone")
            await self._api.set_disk_labels(
                self.zone,
                self.name,
                {
                    **(disk.get("labels") or {}),
                    MANAGED_LABEL: "true",
                    EPISODE_LABEL: label_value(self.request.episode_id),
                    ROLE_LABEL: self.request.role.value,
                    RETENTION_LABEL: "snapshot",
                },
                fingerprint=str(disk.get("labelFingerprint") or ""),
            )
            self._provider.record_snapshot(
                handle,
                {
                    "managed": True,
                    "project": self._api.project,
                    "zone": self.zone,
                    "disk": self.name,
                    "disk_id": str(disk.get("id") or ""),
                    "size_gb": int(disk.get("sizeGb") or 0),
                    "episode": self.request.episode_id,
                    "role": self.request.role.value,
                    "os": self.request.os.value,
                    "prepared_identity": self.request.prepared_image.prepared_identity,
                    "image": self.request.prepared_image.runtime_ref,
                    "written_mb": written_mb,
                    "used_mb": used_mb,
                    # Its volumes, each a layer on the disk named by its path.
                    "volumes": list(self.volumes),
                },
            )
            await self._api.set_disk_auto_delete(
                self.zone, self.name, device_name=BOOT_DEVICE, auto_delete=False
            )
            await self._api.delete_instance(self.zone, self.name)
        except BaseException:
            await asyncio.shield(self._unsave(handle))
            raise
        return RetainedSandbox(
            provider="gce",
            handle=handle,
            episode_id=self.request.episode_id,
            roles=roles,
            reason=reason,
            cleanup_command=f"orbit sandbox destroy {handle}",
        )

    async def _unsave(self, handle: str) -> None:
        """Delete what a failed save kept: the instance, its disk and, once the disk is gone,
        the record, which until then lists the disk for ``orbit sandbox destroy``. Never
        raises."""
        with contextlib.suppress(Exception):
            await self._api.delete_instance(self.zone, self.name)
        try:
            await self._api.delete_disk(self.zone, self.name)
        except Exception as error:
            logging.getLogger("orbit.execution").warning(
                "%s: the disk of a failed snapshot was not deleted (%s); `orbit sandbox "
                "destroy %s` deletes it",
                self.name,
                error,
                handle,
            )
            return
        with contextlib.suppress(Exception):
            self._provider.snapshot_path(handle).unlink(missing_ok=True)

    async def _power_off(self) -> None:
        """Shut the guest down from inside and wait until GCE shows the instance stopped."""
        # The relay ends with this boot; the disk keeps the account's own settings.
        await relay.stop(self._client, self.request)
        self._relay = None
        await vm_guest.power_off(self._client, self.request.os, name=self.name)
        await self._disconnect()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _POWER_OFF_TIMEOUT_SEC
        while True:
            instance = await self._instance()
            if instance.get("status") == "TERMINATED":
                return
            if loop.time() >= deadline:
                raise ProviderStartError(
                    f"{self.name} was still {instance.get('status')} "
                    f"{_POWER_OFF_TIMEOUT_SEC}s after its guest was shut down"
                )
            await asyncio.sleep(3)

    # --- lifecycle -------------------------------------------------------------

    async def destroy(self) -> None:
        """Idempotent: teardown also runs on failure paths, sometimes twice, and a teardown
        that was cut short is done again. A snapshot's disk outlives it; the instance and the
        disk of a view, which goes with it, do not. It returns once GCE has begun the
        deletion, which takes about a minute as the guest shuts down (AGENTS.md) and which a
        verifier's time would otherwise pay for."""
        if self.state is SandboxState.DESTROYED:
            return
        try:
            await self._disconnect()
            await self._api.delete_instance(self.zone, self.name, wait=False)
            self.state = SandboxState.DESTROYED
        finally:
            # Its token, whatever ended the teardown: a verifier's limit may cancel it.
            shutil.rmtree(self._storage, ignore_errors=True)
            self.release_resources()

    async def retain(
        self, *, roles: tuple[Literal["solver", "verifier"], ...], reason: str
    ) -> RetainedSandbox:
        # Kept whatever it was created for, as one a verifier stage failed in is: listed by
        # its label from now on. It still lives the run duration it was created with.
        instance = await self._api.get_instance(self.zone, self.name)
        if instance is None:
            raise ProviderStartError(f"instance {self.name} is gone")
        labels = dict(instance.get("labels") or {})
        if labels.get(RETENTION_LABEL) != "keep":
            await self._api.set_instance_labels(
                self.zone,
                self.name,
                {**labels, RETENTION_LABEL: "keep"},
                fingerprint=str(instance.get("labelFingerprint") or ""),
            )
        await self._disconnect()
        handle = f"{HANDLE_PREFIX}{self.zone}/{self.name}"
        return RetainedSandbox(
            provider="gce",
            handle=handle,
            episode_id=self.request.episode_id,
            roles=roles,
            reason=reason,
            cleanup_command=f"orbit sandbox destroy {handle}",
            gpu_devices=(
                self.allocation.gpu.provider_addresses if self.allocation.gpu is not None else ()
            ),
        )

    async def _disconnect(self, *, iap: bool = True) -> None:
        """Close the Gateway's tunnel and guestd's connections, and the IAP tunnel unless
        ``iap`` is false; never raises."""
        if self._tunnel is not None:
            with contextlib.suppress(Exception):
                await self._tunnel.close()
            self._tunnel = None
        for client in (self._client, self._file_client):
            with contextlib.suppress(Exception):
                await client.close()
        if iap:
            with contextlib.suppress(Exception):
                await self._iap.close()


class GceProvider(Provider):
    """Supplies Windows and Linux VM Sandboxes on Google Compute Engine."""

    name = "gce"

    def __init__(
        self,
        config: GceProviderConfig,
        *,
        api: GceApi | None = None,
        cache_dir: Path | None = None,
    ) -> None:
        self.config = config
        self._api = api
        #: Where the Host keeps each Sandbox's guestd token and each snapshot's record.
        self.cache_dir = cache_dir or cache_root() / "gce"
        self._images: GceImages | None = None
        self._accelerators: dict[str, frozenset[str]] = {}

    @property
    def api(self) -> GceApi:
        """The REST client of the configured project."""
        if self._api is None:
            if self.config.project is None:
                raise ConfigError("the gce Provider needs sandbox.gce.project")
            self._api = GceApi(self.config.project)
        return self._api

    @property
    def images(self) -> GceImages:
        """The images this Provider prepares."""
        if self._images is None:
            from orbit.run.providers.gce.images import GceImages

            self._images = GceImages(self)
        return self._images

    async def profiles(self) -> tuple[CapabilityProfile, ...]:
        return tuple(
            CapabilityProfile(
                provider=self.id,
                kind=ImageKind.VM,
                os=system,
                arch=Arch.X86_64,
                # Whether there is a screen is the disk's; a guest without one says so.
                gui=True,
                network_modes=frozenset(NetworkMode),
                snapshot=True,
                gpus=True,
                gpu_models=tuple(gpu.gpu_model for gpu in offered_gpus(system)),
                # A Linux guest mounts them as overlays (guest_volumes.py); a Windows one
                # keeps them on its disk, and a verifier views them through junctions.
                volumes=True,
            )
            for system in (OperatingSystem.LINUX, OperatingSystem.WINDOWS)
        )

    def refusals(self, needs: SandboxNeeds, *, user: str, role: SandboxRole) -> tuple[str, ...]:
        if needs.os is OperatingSystem.MACOS:
            return ()  # no profile serves it, which says so
        try:
            machines_for(needs.resources, needs.os)
        except ProviderCapabilityError as error:
            return (str(error),)
        return ()

    async def preflight(self, needs: Sequence[SandboxNeeds] = ()) -> None:
        """gcloud and its account, the project, what ``orbit gce setup`` makes, and, for
        GPU Sandboxes, a configured zone that offers a model each accepts."""
        if shutil.which(GCLOUD) is None:
            raise ProviderStartError(
                "gcloud is not installed; the gce Provider signs in and reaches its "
                "sandboxes through the Google Cloud CLI"
            )
        try:
            await self.api.get_project()
        except GceError as error:
            raise ProviderStartError(
                f"GCE refused project {self.config.project} to gcloud's account: {error.reason}"
            ) from error
        if problems := await missing_setup(self.api, self.config):
            raise ProviderCapabilityError(
                f"the GCE project {self.config.project} lacks what `orbit gce setup` makes: "
                + "; ".join(problems)
            )
        problems = []
        for need in _with_verifiers(needs):
            if not need.resources.gpus:
                continue
            try:
                machines = machines_for(need.resources, need.os)
            except ProviderCapabilityError as error:
                problems.append(str(error))
                continue
            wanted = {_accelerator(machine) for machine in machines}
            offered = [zone for zone in self.config.zones if wanted & await self._offered(zone)]
            if not offered:
                problems.append(
                    f"no zone of sandbox.gce.zones ({', '.join(self.config.zones)}) offers "
                    f"{' or '.join(sorted(wanted))}, which {need.resources.gpus} GPUs of "
                    f"gpu_types {list(need.resources.gpu_types) or 'any'} need"
                )
        if problems:
            raise ProviderCapabilityError("; ".join(dict.fromkeys(problems)))
        return None

    async def _offered(self, zone: str) -> frozenset[str]:
        """The accelerator types ``zone`` offers, read once."""
        if zone not in self._accelerators:
            self._accelerators[zone] = frozenset(await self.api.accelerator_types(zone))
        return self._accelerators[zone]

    async def prepare_image(self, image: ImageRef | PreparedTaskImage) -> PreparedTaskImage:
        if image.kind is not ImageKind.VM:
            raise ProviderCapabilityError("the gce Provider runs VM images")
        return await self.images.prepared(image)

    # --- create ----------------------------------------------------------------

    async def create(self, request: SandboxRequest) -> GceSandbox:
        return await self._create(request, builder=False)

    async def create_builder(self, request: SandboxRequest) -> GceSandbox:
        """A VM to build an image in, booted from ``request.prepared_image``, one of this
        Provider's images, with the network open and the agent elevated, as the request
        asks. With GPUs it gets the first of the models the request accepts that a zone has
        room for, as few of it as GCE attaches (``build_machines``): a driver is installed on
        one GPU of a model, not on the Sandbox's count. Its GPUs, which a driver is still to
        be installed for, and its desktop are not checked."""
        return await self._create(request, builder=True)

    async def _create(self, request: SandboxRequest, *, builder: bool) -> GceSandbox:
        await self.accepts(request)
        machines = (build_machines if builder else machines_for)(request.resources, request.os)
        boot = await self._boot_source(request)
        volumes: dict[str, Any] = {"volumes": list(request.volumes)}
        viewed: dict[str, Any] | None = None
        if boot.snapshot is not None:
            # Those its snapshot keeps, which every VM booted from it mounts again.
            volumes["volumes"] = list(boot.snapshot.get("volumes") or [])
        elif request.volumes_from is not None:
            viewed = self.snapshot_record(request.volumes_from)
            volumes["volumes"] = []
        sandbox_id = f"{request.episode_id}-{uuid.uuid4().hex[:6]}"
        name = resource_name(sandbox_id)
        local_gateway, listeners, targets = tunnel_plan(request)
        placed = await self._place(request, machines, boot, name, volumes, viewed)
        storage = self._storage(placed.zone, name)
        iap: IapTunnel | None = None
        clients: list[GuestClient] = []
        tunnel: GatewayTunnel | None = None
        try:
            storage.mkdir(parents=True, exist_ok=True)
            token = issue_guest_token(storage)
            if placed.machine.surplus:
                logging.getLogger("orbit.execution").warning(
                    "%s: %s, more than the Task declares; its allocation records what it gives",
                    name,
                    placed.machine.surplus,
                )
            iap = IapTunnel(
                project=self.api.project,
                zone=placed.zone,
                instance=name,
                port=guestd.PORT,
                ready_timeout_sec=BOOT_TIMEOUT_SEC,
            )
            port = await iap.open()
            console = self._console(placed.zone, name, request)
            client = await connect_guest(
                port, token, timeout_sec=_CONNECT_TIMEOUT_SEC, console=console
            )
            clients.append(client)
            agent_user, agent_home, has_desktop = await vm_guest.read_guest_contract(
                client, request
            )
            if request.os is OperatingSystem.WINDOWS:
                await _set_windows_dns(client)
            else:
                await _name_locally(client)
            if viewed is not None:
                await self._attach_view(placed, name, sandbox_id, viewed, request)
                mounted = await vm_guest.mount_views(
                    client, request.os, list(viewed.get("volumes") or [])
                )
            else:
                mounted = await vm_guest.mounted_volumes(client, request.os, volumes["volumes"])
            gpu: GpuAllocation | None = None
            if placed.machine.gpus and not builder:
                gpu = await _observed_gpus(client, request, placed.zone, name, placed.machine)
            desktop: DesktopResolution | None = None
            if has_desktop and not builder:
                # The display manager and session start after guestd answers.
                await vm_guest.await_desktop(client)
                if request.os is OperatingSystem.WINDOWS:
                    await _set_windows_resolution(client, request.desktop_resolution)
                else:
                    await _set_linux_resolution(client, agent_user, request.desktop_resolution)
                desktop = await require_resolution(client, request.desktop_resolution)
            if request.os is OperatingSystem.WINDOWS:
                # Granted per boot by the boot service, from the instance metadata.
                await vm_guest.verify_windows_privileges(client, agent_user, request)
            else:
                await set_and_prove_elevation(client, request, agent_user)
            # Last, once its desktop has written what it writes as it starts.
            storage_mb = await vm_guest.fit_root(
                client, request.os, _room_mb(request, boot), storage, _written_mb(boot)
            )
            if listeners:
                tunnel = GatewayTunnel(
                    GuestdEndpoint("127.0.0.1", port, token), listeners=listeners, targets=targets
                )
                await tunnel.start()
            file_client = await connect_guest(port, token, timeout_sec=_CONNECT_TIMEOUT_SEC)
            clients.append(file_client)
        except BaseException:
            await asyncio.shield(
                self._discard(
                    placed.zone,
                    name,
                    iap=iap,
                    clients=clients,
                    tunnel=tunnel,
                    disks=() if viewed is None else (resource_name(f"{sandbox_id}-view"),),
                    storage=storage,
                )
            )
            raise
        sandbox = GceSandbox(
            sandbox_id=sandbox_id,
            request=request,
            provider=self,
            zone=placed.zone,
            name=name,
            token=token,
            storage=storage,
            iap=iap,
            client=client,
            file_client=file_client,
            tunnel=tunnel,
            local_gateway=local_gateway,
            listeners=listeners,
            targets=targets,
            console=console,
            resolved_image=boot.resolved,
            allocation=ResourceAllocation(
                cpus=placed.machine.cpus,
                memory_mb=placed.machine.memory_mb,
                storage_mb=storage_mb,
                gpu=gpu,
                sudo=request.sudo,
                network_mode=request.network.mode,
                provider=self.id,
                leaf=self.id,
                node=f"{placed.zone}/{placed.machine.machine_type}",
                desktop_resolution=desktop,
            ),
            agent_user=agent_user,
            agent_home=agent_home,
        )
        sandbox.volumes = mounted
        return sandbox

    async def _boot_source(self, request: SandboxRequest) -> _Boot:
        """The image or snapshot a Sandbox of ``request`` boots from, as the RunLock records
        it, its size and what its root held."""
        prepared = request.prepared_image
        if request.snapshot is not None:
            record = self.snapshot_record(request.snapshot)
            if record.get("prepared_identity") != prepared.prepared_identity:
                raise ProviderCapabilityError(
                    f"{request.snapshot!r} was not taken from the Task's prepared solver image"
                )
            if record.get("os") != request.os.value:
                raise ProviderCapabilityError(
                    f"{request.snapshot!r} holds a {record.get('os')} guest"
                )
            disk = await self.api.get_disk(str(record["zone"]), str(record["disk"]))
            if disk is None:
                raise ProviderStartError(f"the disk of snapshot {request.snapshot!r} is gone")
            return _Boot(
                resolved=ResolvedImage(
                    kind=ImageKind.VM,
                    prepared_identity=prepared.prepared_identity,
                    observed_identity=content_hash(
                        {"prepared": prepared.prepared_identity, "snapshot_disk": disk.get("id")}
                    ),
                    observed_ref=str(disk.get("id") or request.snapshot),
                ),
                image=None,
                image_gb=int(disk.get("sizeGb") or 0),
                snapshot=record,
                used_mb=_used(record.get("used_mb")),
            )
        prefix = f"projects/{self.api.project}/global/images/"
        if not prepared.runtime_ref.startswith(prefix):
            raise ProviderCapabilityError(
                f"GCE boots the images it prepared in {self.api.project}, "
                f"not {prepared.runtime_ref}"
            )
        image = await self.api.get_image(prepared.runtime_ref.removeprefix(prefix))
        if image is None or image.get("status") != "READY":
            state = "missing" if image is None else image.get("status")
            raise ProviderStartError(f"GCE image {prepared.runtime_ref} is {state}")
        return _Boot(
            resolved=ResolvedImage(
                kind=ImageKind.VM,
                prepared_identity=prepared.prepared_identity,
                # GCE gives no digest of a disk: the image is named by what it is made of.
                observed_identity=prepared.prepared_identity,
                observed_ref=str(image.get("id") or prepared.runtime_ref),
            ),
            image=prepared.runtime_ref,
            image_gb=int(image.get("diskSizeGb") or 0),
            snapshot=None,
            used_mb=_used((image.get("labels") or {}).get(USED_LABEL)),
        )

    async def _place(
        self,
        request: SandboxRequest,
        machines: Sequence[GceMachine],
        boot: _Boot,
        name: str,
        volumes: Mapping[str, Any],
        viewed: Mapping[str, Any] | None,
    ) -> _Placed:
        """Create the instance on the first machine, in order, in the first configured zone
        that offers it and has room for it. A Sandbox that boots from a snapshot, or views
        one's volumes, tries the snapshot's zone first, where its disk is cloned in
        seconds. Every other failure is raised, leaving nothing behind."""
        zones = list(self.config.zones)
        home = boot.snapshot or viewed
        if home is not None and home.get("zone") in zones:
            zones.remove(home["zone"])
            zones.insert(0, home["zone"])
        elif home is not None:
            zones.insert(0, str(home["zone"]))
        reasons: list[str] = []
        offered_anywhere = False
        for machine in machines:
            accelerator = _accelerator(machine)
            disk_gb = _disk_gb(boot, _room_mb(request, boot), machine.series.boot_disk_type)
            for zone in zones:
                if accelerator is not None and accelerator not in await self._offered(zone):
                    reasons.append(f"{zone} offers no {accelerator}")
                    continue
                offered_anywhere = True
                try:
                    source = await self._boot_disk(zone, name, machine, boot, disk_gb, request)
                    body = self._instance_body(
                        request, zone, name, machine, boot, source, disk_gb, volumes
                    )
                    await self._insert(zone, name, body)
                except BaseException as error:
                    if boot.snapshot is not None:
                        # The copy of the snapshot's disk, made for this zone alone.
                        await asyncio.shield(self._gone(zone, name))
                    if not (isinstance(error, GceError) and error.capacity):
                        raise
                    reasons.append(
                        f"{zone} has no {machine.machine_type} now "
                        f"({', '.join(error.codes)}: {error.reason})"
                    )
                    continue
                return _Placed(zone=zone, machine=machine, disk_gb=disk_gb)
        refused = "; ".join(dict.fromkeys(reasons))
        if not offered_anywhere:
            raise ProviderCapabilityError(f"no zone of sandbox.gce.zones serves it: {refused}")
        raise ProviderCapacityError(f"GCE has no room for this Sandbox now: {refused}")

    async def _boot_disk(
        self,
        zone: str,
        name: str,
        machine: GceMachine,
        boot: _Boot,
        disk_gb: int,
        request: SandboxRequest,
    ) -> str | None:
        """The disk an instance booting from a snapshot boots from, named as the instance,
        made in ``zone``: a clone of the snapshot's disk in its own zone, else a standard
        snapshot of it restored. None for one booting from an image, whose disk the
        instance makes."""
        if boot.snapshot is None:
            return None
        await self._copy_snapshot_disk(
            boot.snapshot, zone, name, machine.series.boot_disk_type, disk_gb, _labels(request)
        )
        return name

    async def _copy_snapshot_disk(
        self,
        record: Mapping[str, Any],
        zone: str,
        name: str,
        disk_type: str,
        size_gb: int | None,
        labels: Mapping[str, str],
    ) -> None:
        """Make the disk ``name`` in ``zone``, a copy of the snapshot's disk, at least
        ``size_gb`` large."""
        if zone == record["zone"]:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + _CLONE_WAIT_SEC
            while True:
                try:
                    await self._insert_disk(
                        zone,
                        name,
                        disk_type=disk_type,
                        labels=labels,
                        disk=str(record["disk"]),
                        size_gb=size_gb,
                    )
                    return
                except GceError as error:
                    if _CLONE_RATE_CODE not in error.codes or loop.time() >= deadline:
                        raise
                await asyncio.sleep(_CLONE_RETRY_SEC)
        portable = await self._portable_snapshot(record)
        await self._insert_disk(
            zone, name, disk_type=disk_type, labels=labels, snapshot=portable, size_gb=size_gb
        )

    async def _portable_snapshot(self, record: Mapping[str, Any]) -> str:
        """A standard snapshot of the snapshot's disk, which restores in any zone, made the
        first time a Sandbox it serves boots elsewhere; destroying the snapshot deletes it."""
        name = _portable_name(str(record["disk"]))
        found = await self.api.get_snapshot(name)
        if found is None:
            try:
                await self.api.insert_snapshot(
                    name,
                    zone=str(record["zone"]),
                    disk=str(record["disk"]),
                    labels={MANAGED_LABEL: "true", RETENTION_LABEL: "snapshot"},
                )
            except GceError as error:
                if not error.already_exists:
                    raise
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 1800
        while (found := await self.api.get_snapshot(name)) is None or found.get(
            "status"
        ) != "READY":
            if found is not None and found.get("status") in {"FAILED", "DELETING"}:
                raise ProviderStartError(f"the standard snapshot {name} is {found['status']}")
            if loop.time() >= deadline:
                raise ProviderStartError(f"the standard snapshot {name} was not ready in time")
            await asyncio.sleep(5)
        return name

    def _instance_body(
        self,
        request: SandboxRequest,
        zone: str,
        name: str,
        machine: GceMachine,
        boot: _Boot,
        disk: str | None,
        disk_gb: int,
        volumes: Mapping[str, Any],
    ) -> dict[str, Any]:
        region = zone_region(zone)
        subnet = subnet_name(self.config.vpc_network, region)
        opened = request.network.mode is NetworkMode.OPEN
        hours = (
            self.config.retained_lifetime_hours
            if request.retention == "keep"
            else self.config.lifetime_hours
        )
        labels = _labels(request)
        windows = request.os is OperatingSystem.WINDOWS
        boot_disk: dict[str, Any] = {
            "boot": True,
            "autoDelete": True,
            "deviceName": BOOT_DEVICE,
        }
        if disk is None:
            boot_disk["initializeParams"] = {
                "diskName": name,
                "sourceImage": boot.image,
                "diskType": f"zones/{zone}/diskTypes/{machine.series.boot_disk_type}",
                "diskSizeGb": str(disk_gb),
                "labels": labels,
            }
        else:
            boot_disk["source"] = f"zones/{zone}/disks/{disk}"
        body: dict[str, Any] = {
            "name": name,
            "machineType": f"zones/{zone}/machineTypes/{machine.machine_type}",
            "labels": labels,
            "tags": {"items": [SANDBOX_TAG, *([OPEN_TAG] if opened else [])]},
            "networkInterfaces": [
                {
                    "subnetwork": f"regions/{region}/subnetworks/{subnet}",
                    "nicType": "GVNIC" if machine.series.requires_gvnic else "VIRTIO_NET",
                    "accessConfigs": (
                        [{"type": "ONE_TO_ONE_NAT", "name": ACCESS_CONFIG}] if opened else []
                    ),
                }
            ],
            # No identity: the metadata server gives the guest no token.
            "serviceAccounts": [],
            "scheduling": {
                "onHostMaintenance": "TERMINATE",
                "automaticRestart": False,
                "provisioningModel": "STANDARD",
                "maxRunDuration": {"seconds": str(hours * 3600)},
                "instanceTerminationAction": "DELETE",
            },
            # A Windows VM with GPUs shows its desktop on them: GCE's display would be a
            # second monitor.
            "displayDevice": {"enableDisplay": not (windows and machine.gpus)},
            "metadata": {
                "items": [
                    {"key": SUDO_METADATA, "value": "1" if request.sudo else "0"},
                    {"key": VOLUMES_METADATA, "value": json.dumps(dict(volumes))},
                ]
            },
            "disks": [boot_disk],
        }
        if machine.guest_accelerator is not None:
            body["guestAccelerators"] = [
                {
                    "acceleratorType": (
                        f"projects/{self.api.project}/zones/{zone}/acceleratorTypes/"
                        f"{machine.guest_accelerator}"
                    ),
                    "acceleratorCount": machine.gpus,
                }
            ]
        return body

    async def _insert(self, zone: str, name: str, body: dict[str, Any]) -> None:
        """Create the instance; GCE may make one before a capacity error fails the create."""
        await self._created(
            zone,
            name,
            self.api.insert_instance(
                zone, body, request_id=str(uuid.uuid4()), timeout_sec=_INSERT_TIMEOUT_SEC
            ),
        )

    async def _insert_disk(self, zone: str, name: str, **made_from: Any) -> None:
        """Create the disk ``name``, of the ``insert_disk`` arguments ``made_from``."""
        await self._created(zone, name, self.api.insert_disk(zone, name, **made_from))

    async def _created(self, zone: str, name: str, creating: Awaitable[Any]) -> None:
        """Wait for ``creating``, the create of an instance or a disk named ``name``. Any way
        out but success leaves no instance, or disk, of that name behind: a create that is
        cancelled, or whose answer is lost, may still make one."""
        inserting = asyncio.ensure_future(creating)
        try:
            await asyncio.shield(inserting)
        except BaseException:
            await asyncio.shield(self._reclaim(inserting, zone, name))
            raise

    async def _reclaim(self, inserting: asyncio.Future[Any], zone: str, name: str) -> None:
        """Delete what an unfinished or failed create made, and its disk; raises only when
        they cannot be shown gone."""
        await asyncio.wait({inserting}, timeout=_CREATE_REPLY_SEC)
        if not inserting.done():
            inserting.cancel()
        await self._gone(zone, name)

    async def _gone(self, zone: str, name: str) -> None:
        """Delete the instance ``name`` and the disk of its name in ``zone`` until GCE shows
        neither, as one GCE is deleting itself refuses a delete for a while."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _GONE_TIMEOUT_SEC
        for find, delete in (
            (self.api.get_instance, self.api.delete_instance),
            (self.api.get_disk, self.api.delete_disk),
        ):
            while await find(zone, name) is not None:
                with contextlib.suppress(GceError):
                    await delete(zone, name)
                if await find(zone, name) is None:
                    break
                if loop.time() >= deadline:
                    raise ProviderStartError(
                        f"GCE still shows {name} in {zone} after a failed create"
                    )
                await asyncio.sleep(5)

    def _console(self, zone: str, name: str, request: SandboxRequest) -> Console | None:
        """A Linux guest's serial console, port 1, where its kernel writes its OOM kills;
        Windows has no OOM killer to explain a lost guest with."""
        if request.os is not OperatingSystem.LINUX:
            return None
        api = self.api

        async def read() -> str | None:
            try:
                text, _ = await api.serial_port_output(zone, name, port=1)
            except GceError:
                return None
            return text

        return Console(read, request.resources.memory_mb)

    async def _attach_view(
        self,
        placed: _Placed,
        name: str,
        sandbox_id: str,
        record: Mapping[str, Any],
        request: SandboxRequest,
    ) -> None:
        """Attach to the running instance a copy of the disk of the snapshot whose volumes
        it views, as ``VIEW_DISK_NAME``: now that the guest is up, since a copy of a bootable
        disk of the same image could otherwise be booted from. The copy goes with the
        instance, which GCE allows of a disk attached read-write alone; a Linux guest mounts
        it read-only, and a Windows guest writes the signature of a disk it brings online."""
        disk = resource_name(f"{sandbox_id}-view")
        await self._copy_snapshot_disk(
            record,
            placed.zone,
            disk,
            placed.machine.series.boot_disk_type,
            None,
            _labels(request),
        )
        await self.api.attach_disk(
            placed.zone, name, disk=disk, device_name=vm_guest.VIEW_DISK_NAME, read_only=False
        )
        await self.api.set_disk_auto_delete(
            placed.zone, name, device_name=vm_guest.VIEW_DISK_NAME, auto_delete=True
        )

    async def _discard(
        self,
        zone: str,
        name: str,
        *,
        iap: IapTunnel | None,
        clients: Sequence[GuestClient],
        tunnel: GatewayTunnel | None,
        disks: Sequence[str],
        storage: Path,
    ) -> None:
        """Undo a failed start: nothing it made is left. Never raises."""
        if tunnel is not None:
            with contextlib.suppress(Exception):
                await tunnel.close()
        for client in clients:
            with contextlib.suppress(Exception):
                await client.close()
        if iap is not None:
            with contextlib.suppress(Exception):
                await iap.close()
        with contextlib.suppress(Exception):
            await self._gone(zone, name)
        for disk in disks:
            with contextlib.suppress(Exception):
                await self.api.delete_disk(zone, disk)
        shutil.rmtree(storage, ignore_errors=True)

    def _storage(self, zone: str, name: str) -> Path:
        """Where the Host keeps the guestd token of the instance ``name``."""
        return self.cache_dir / "sandboxes" / zone / name

    # --- snapshots -------------------------------------------------------------

    def snapshot_path(self, handle: str) -> Path:
        """Where the Host keeps the record of the snapshot ``handle``."""
        location = handle.removeprefix(SNAPSHOT_PREFIX)
        zone, _, disk = location.partition("/")
        if (
            not handle.startswith(SNAPSHOT_PREFIX)
            or not zone
            or not disk
            or "/" in disk
            or zone.startswith(".")
            or disk.startswith(".")
        ):
            raise ProviderCapabilityError(f"{handle!r} is not a GCE snapshot handle")
        return self.cache_dir / "snapshots" / zone / f"{disk}.json"

    def record_snapshot(self, handle: str, record: Mapping[str, Any]) -> None:
        """Keep a snapshot's record on the Host, where Sandboxes booted from it read it."""
        path = self.snapshot_path(handle)
        path.parent.mkdir(parents=True, exist_ok=True)
        written = path.with_suffix(".partial")
        written.write_text(json.dumps(dict(record), indent=2) + "\n")
        written.replace(path)

    def snapshot_record(self, handle: str) -> dict[str, Any]:
        """A snapshot's record, once it is shown to be one Orbit saved."""
        path = self.snapshot_path(handle)
        try:
            record = json.loads(path.read_text())
        except FileNotFoundError as exc:
            raise ProviderStartError(f"snapshot {handle!r} does not exist") from exc
        except (OSError, ValueError) as exc:
            raise ProviderCapabilityError(f"{handle!r} has no valid snapshot record") from exc
        if not isinstance(record, dict) or record.get("managed") is not True:
            raise ProviderCapabilityError(f"{handle!r} is not an Orbit snapshot")
        return record

    # --- retained sandboxes ----------------------------------------------------

    async def list_retained(self) -> list[dict[str, object]]:
        found: list[dict[str, object]] = []
        snapshots = self.cache_dir / "snapshots"
        for path in sorted(snapshots.glob("*/*.json")) if snapshots.is_dir() else ():
            handle = f"{SNAPSHOT_PREFIX}{path.parent.name}/{path.stem}"
            try:
                record = self.snapshot_record(handle)
            except (ProviderCapabilityError, ProviderStartError):
                continue
            found.append(
                {
                    "provider": "gce",
                    "handle": handle,
                    "episode": record.get("episode", ""),
                    "role": record.get("role", ""),
                    "image": record.get("image", ""),
                    "gpus": (),
                    "running": False,
                    "cleanup_command": f"orbit sandbox destroy {handle}",
                }
            )
        if self.config.project is None or shutil.which(GCLOUD) is None:
            # No project named here, or no gcloud to have made an instance with.
            return found
        for instance in await self.api.list_instances(
            {MANAGED_LABEL: "true", RETENTION_LABEL: "keep"}
        ):
            labels = instance.get("labels") or {}
            zone = last_segment(str(instance.get("zone", "")))
            handle = f"{HANDLE_PREFIX}{zone}/{instance['name']}"
            found.append(
                {
                    "provider": "gce",
                    "handle": handle,
                    "episode": labels.get(EPISODE_LABEL, ""),
                    "role": labels.get(ROLE_LABEL, ""),
                    # GCE names no image of an instance; its boot disk's record does.
                    "image": "",
                    "gpus": tuple(
                        f"{last_segment(str(accelerator.get('acceleratorType', '')))}"
                        f":{accelerator.get('acceleratorCount', 0)}"
                        for accelerator in instance.get("guestAccelerators") or ()
                    ),
                    "running": instance.get("status") == "RUNNING",
                    "cleanup_command": f"orbit sandbox destroy {handle}",
                }
            )
        return sorted(found, key=lambda item: str(item["handle"]))

    async def destroy_retained(self, handle: str) -> None:
        if handle.startswith(SNAPSHOT_PREFIX):
            await self._destroy_snapshot(handle)
            return
        zone, name = _instance_handle(handle)
        instance = await self.api.get_instance(zone, name)
        if instance is None:
            raise ProviderStartError(f"sandbox {handle!r} does not exist")
        labels = instance.get("labels") or {}
        if labels.get(MANAGED_LABEL) != "true" or labels.get(RETENTION_LABEL) != "keep":
            raise ProviderCapabilityError(f"{handle!r} is not an Orbit-retained GCE sandbox")
        await self.api.delete_instance(zone, name)
        shutil.rmtree(self._storage(zone, name), ignore_errors=True)

    async def _destroy_snapshot(self, handle: str) -> None:
        """Delete the snapshot's disk and the standard snapshot made of it, each only once it
        is shown to be the one the record names, Orbit's label on it: a disk deleted by hand
        and another made under its name is not the snapshot's."""
        record = self.snapshot_record(handle)
        project = str(record.get("project") or "")
        # Its record names its project, which this Host's configuration may not.
        api = self.api if self.config.project == project else GceApi(project)
        zone, disk = str(record["zone"]), str(record["disk"])
        recorded = str(record.get("disk_id") or "")
        found = await api.get_disk(zone, disk)
        if found is not None and not _orbits(found, str(found.get("id") or ""), recorded):
            found = None
        if found is not None and found.get("users"):
            users = ", ".join(last_segment(str(user)) for user in found["users"])
            raise ProviderStartError(f"could not destroy {handle}: {users} runs on it")
        portable = await api.get_snapshot(_portable_name(disk))
        if portable is not None and _orbits(
            portable, str(portable.get("sourceDiskId") or ""), recorded
        ):
            await api.delete_snapshot(_portable_name(disk))
        if found is not None:
            await api.delete_disk(zone, disk)
        self.snapshot_path(handle).unlink(missing_ok=True)

    async def attach_retained(
        self,
        handle: str,
        request: SandboxRequest,
        allocation: ResourceAllocation,
        image: ResolvedImage,
    ) -> GceSandbox:
        """Reconnect to a running retained instance without taking ownership of it."""
        zone, name = _instance_handle(handle)
        instance = await self.api.get_instance(zone, name)
        if instance is None:
            raise ProviderStartError(f"sandbox {handle!r} does not exist")
        labels = instance.get("labels") or {}
        role = labels.get(ROLE_LABEL, "")
        if (
            labels.get(MANAGED_LABEL) != "true"
            or labels.get(RETENTION_LABEL) != "keep"
            or role not in {SandboxRole.SOLVER.value, SandboxRole.SHARED.value}
        ):
            raise ProviderCapabilityError(f"{handle!r} is not a retained Orbit solver sandbox")
        if instance.get("status") != "RUNNING":
            raise ProviderStartError(f"retained sandbox {handle!r} is not running")
        if image.observed_ref not in await self._origins(zone, instance):
            raise ProviderCapabilityError(f"{handle!r} does not run the expected image")
        storage = self._storage(zone, name)
        token = read_guest_token(storage)
        attached = request.model_copy(update={"role": SandboxRole(role)})
        local_gateway, listeners, targets = tunnel_plan(attached)
        iap = IapTunnel(
            project=self.api.project,
            zone=zone,
            instance=name,
            port=guestd.PORT,
            ready_timeout_sec=_CONNECT_TIMEOUT_SEC,
        )
        clients: list[GuestClient] = []
        tunnel: GatewayTunnel | None = None
        console = self._console(zone, name, attached)
        try:
            port = await iap.open()
            client = await connect_guest(
                port, token, timeout_sec=_CONNECT_TIMEOUT_SEC, console=console
            )
            clients.append(client)
            agent_user, agent_home, _ = await vm_guest.read_guest_contract(client, attached)
            mounted = await vm_guest.mounted_volumes(client, attached.os, attached.volumes)
            if listeners:
                # A later run's Gateway; guestd gives it the ports an earlier tunnel held.
                tunnel = GatewayTunnel(
                    GuestdEndpoint("127.0.0.1", port, token), listeners=listeners, targets=targets
                )
                await tunnel.start()
            file_client = await connect_guest(port, token, timeout_sec=_CONNECT_TIMEOUT_SEC)
            clients.append(file_client)
        except BaseException:
            # Not ours to delete: only the connections are undone.
            if tunnel is not None:
                with contextlib.suppress(Exception):
                    await tunnel.close()
            for opened in clients:
                with contextlib.suppress(Exception):
                    await opened.close()
            with contextlib.suppress(Exception):
                await iap.close()
            raise
        # The instance, not this run's configuration, says whether it is sealed now.
        sealed = attached.network.mode is not NetworkMode.OPEN and not _access_configs(instance)
        sandbox = GceSandbox(
            sandbox_id=name,
            request=attached,
            provider=self,
            zone=zone,
            name=name,
            token=token,
            storage=storage,
            iap=iap,
            client=client,
            file_client=file_client,
            tunnel=tunnel,
            local_gateway=local_gateway,
            listeners=listeners,
            targets=targets,
            console=console,
            resolved_image=image,
            allocation=allocation,
            agent_user=agent_user,
            agent_home=agent_home,
            sealed=sealed,
        )
        sandbox.volumes = mounted
        if sealed:
            try:
                # This run's proxy and token, not those of the run that sealed it.
                sandbox._relay = await relay.start(
                    client,
                    attached,
                    allocation,
                    proxy=f"http://127.0.0.1:{PROXY_PORT}",
                    host="127.0.0.1",
                )
            except BaseException:
                await sandbox._disconnect()
                raise
        return sandbox

    async def _origins(self, zone: str, instance: Mapping[str, Any]) -> set[str]:
        """What the instance's boot disk was made from: the image's id, or the id of the
        snapshot disk it is a copy of."""
        boot = next((disk for disk in instance.get("disks") or () if disk.get("boot")), {})
        disk = await self.api.get_disk(zone, last_segment(str(boot.get("source", ""))))
        if disk is None:
            return set()
        origins = {str(disk[key]) for key in ("sourceImageId", "sourceDiskId") if disk.get(key)}
        if disk.get("sourceSnapshot"):
            snapshot = await self.api.get_snapshot(last_segment(str(disk["sourceSnapshot"])))
            if snapshot is not None and snapshot.get("sourceDiskId"):
                origins.add(str(snapshot["sourceDiskId"]))
        return origins


# --- steps in the guest --------------------------------------------------------------


async def _ended(watching: asyncio.Future[Any]) -> None:
    """Cancel the command ``watching`` waits for unless it is done, and wait until it ends."""
    watching.cancel()
    await asyncio.gather(watching, return_exceptions=True)


async def _uptime(client: GuestClient, operating_system: OperatingSystem) -> float:
    """How long ago the guest booted, in seconds, as its kernel counts."""
    _, stdout, stderr, _ = await client.exec(
        [guestd.PYTHON[operating_system.value], "-I", "-c", _UPTIME], timeout_sec=30
    )
    try:
        return float(stdout.strip())
    except ValueError:
        raise ProviderStartError(f"could not read the guest's uptime: {stderr.strip()}") from None


async def _forget_names(client: GuestClient, operating_system: OperatingSystem) -> None:
    """Empty the guest's cache of names it resolved while open, so that a sealed guest
    resolves none; a guest without a cache has nothing to empty."""
    if operating_system is OperatingSystem.WINDOWS:
        argv = [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "Clear-DnsClientCache",
        ]
    else:
        argv = ["sh", "-c", "! command -v resolvectl >/dev/null || resolvectl flush-caches"]
    code, stdout, stderr, _ = await client.exec(argv, timeout_sec=60)
    if code != 0:
        raise ProviderStartError(
            f"could not empty the guest's name cache: {(stderr or stdout).strip()[-500:]}"
        )


async def _name_locally(client: GuestClient) -> None:
    """Map a Linux guest's hostname to a loopback address, as Debian's installer does, so
    that a program that looks its own name up needs no DNS. GCE's DHCP names the guest by a
    name only the metadata server resolves, and a sealed guest resolves none: ``sudo``
    waited on DNS to say it could not resolve its own host (AGENTS.md)."""
    code, stdout, stderr, _ = await client.exec(["sh", "-c", _LOCAL_NAME], timeout_sec=60)
    if code != 0:
        raise ProviderStartError(
            f"could not name the guest in /etc/hosts: {(stderr or stdout).strip()[-500:]}"
        )


async def _set_windows_dns(client: GuestClient) -> None:
    """Point every Windows adapter that is up at public resolvers."""
    code, stdout, stderr, _ = await client.exec(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _WINDOWS_DNS],
        timeout_sec=120,
    )
    if code != 0:
        raise ProviderStartError(
            f"could not set the guest's resolvers: {(stderr or stdout).strip()[-500:]}"
        )


async def _set_windows_resolution(client: GuestClient, resolution: DesktopResolution) -> None:
    """Set a Windows desktop to ``resolution`` from inside the guest, for a display that
    starts at a size of its own: ``ChangeDisplaySettingsExW`` on the primary display.

    guestd runs in the agent's interactive session, and so does a command it runs, which
    is the session whose display this changes. A size the display does not offer is refused
    with the sizes it does. ``desktop.require_resolution`` then checks what the desktop got.
    """
    wanted = (resolution.width, resolution.height)
    code, stdout, stderr, _ = await client.exec(
        [guestd.PYTHON["windows"], "-I", "-c", _WINDOWS_RESOLUTION, *map(str, wanted)],
        timeout_sec=60,
    )
    try:
        report = json.loads(stdout.strip().splitlines()[-1]) if code == 0 else None
    except (IndexError, ValueError):
        report = None
    if not isinstance(report, dict):
        raise ProviderStartError(
            f"could not set the Windows desktop to {resolution}: {stderr.strip() or stdout.strip()}"
        )
    if "error" in report:
        raise ProviderCapabilityError(
            f"cannot set the Windows desktop to {resolution}: {report['error']}"
        )
    offered = sorted((int(width), int(height)) for width, height in report["modes"])
    if wanted not in offered:
        raise ProviderCapabilityError(
            f"the Windows display offers no {resolution} mode; it offers "
            + ", ".join(f"{width}x{height}" for width, height in offered)
        )
    if report["result"] != 0:
        # DISP_CHANGE_*: 1 asks for a restart, -2 calls the mode bad, -1 failed.
        raise ProviderStartError(
            f"Windows did not set its desktop to {resolution}: ChangeDisplaySettingsExW "
            f"returned {report['result']} for {report['display']}"
        )


async def _set_linux_resolution(
    client: GuestClient, agent_user: str, resolution: DesktopResolution
) -> None:
    """Set the agent's X desktop to ``resolution`` with ``xrandr``; a mode the display does
    not offer is refused with those it does. GCE's display, which the bochs driver drives,
    offers 640x480 to 1360x768 (see AGENTS.md)."""
    code, stdout, stderr, _ = await client.exec(
        [
            guestd.PYTHON["linux"],
            "-I",
            "-c",
            _LINUX_RESOLUTION,
            str(resolution.width),
            str(resolution.height),
        ],
        run_as=agent_user,
        timeout_sec=60,
    )
    try:
        report = json.loads(stdout.strip().splitlines()[-1]) if code == 0 else None
    except (IndexError, ValueError):
        report = None
    if not isinstance(report, dict):
        raise ProviderStartError(
            f"could not set the Linux desktop to {resolution}: {stderr.strip() or stdout.strip()}"
        )
    if "error" in report:
        raise ProviderStartError(
            f"could not set the Linux desktop to {resolution}: {report['error']}"
        )
    if str(resolution) not in report["modes"]:
        raise ProviderCapabilityError(
            f"the Linux display {report['output']} offers no {resolution} mode; it offers "
            + ", ".join(report["modes"])
        )
    if report["code"] != 0:
        raise ProviderStartError(
            f"xrandr did not set {report['output']} to {resolution}: {report['stderr']}"
        )


async def _observed_gpus(
    client: GuestClient,
    request: SandboxRequest,
    zone: str,
    name: str,
    machine: GceMachine,
) -> GpuAllocation:
    """The GPUs as the guest's driver sees them, as many as requested and each of a model
    the Task accepts, which is what the RunLock records."""
    if not await client.exists(_NVIDIA_SMI[request.os]):
        raise ProviderCapabilityError(
            f"{name}'s image has no NVIDIA driver ({_NVIDIA_SMI[request.os]} is missing); "
            "GCE prepares a GPU Sandbox's image with it from its Task"
        )
    code, stdout, stderr, _ = await client.exec(
        [
            _NVIDIA_SMI[request.os],
            f"--query-gpu={_NVIDIA_QUERY}",
            "--format=csv,noheader,nounits",
        ],
        timeout_sec=60,
    )
    if code != 0:
        raise ProviderCapabilityError(
            f"nvidia-smi failed in {name}, whose image may lack NVIDIA's driver: "
            f"{(stderr or stdout).strip()[-500:]}"
        )
    devices: tuple[GpuDevice, ...] = parse_nvidia_smi(stdout)
    wanted = request.resources.gpus
    if len(devices) != wanted:
        raise ProviderStartError(f"GCE attached {len(devices)} GPUs to {name}, not {wanted}")
    gpu_types = request.resources.gpu_types
    foreign = [device.model for device in devices if not accepts_model(gpu_types, device.model)]
    if foreign:
        raise ProviderStartError(
            f"GCE attached {', '.join(foreign)}, none of gpu_types {list(gpu_types)}"
        )
    # The instance holds its GPUs for its life, so the instance is the lease.
    return GpuAllocation(
        requested_count=wanted,
        provider_addresses=(_accelerator(machine) or machine.machine_type,),
        lease_keys=tuple(f"{HANDLE_PREFIX}{zone}/{name}/{device.id}" for device in devices),
        observed_devices=devices,
        runtime_identity=f"gce/{zone}/{machine.machine_type}",
    )


# --- pure helpers --------------------------------------------------------------------


def _accelerator(machine: GceMachine) -> str | None:
    """The accelerator type a zone must offer for ``machine``: the one it names, or the one
    its machine type brings."""
    if machine.guest_accelerator is not None:
        return machine.guest_accelerator
    return machine.gpu.accelerator if machine.gpu is not None else None


def _disk_gb(boot: _Boot, room_mb: int, disk_type: str) -> int:
    """A boot disk of what the root of its image or snapshot holds and the room its Sandbox
    may write (``storage.disk_mb``), in whole GiB as GCE makes disks, and no smaller than
    that image or snapshot's disk, nor than the smallest GCE makes of the type. An image
    with no record of its root counts its whole size."""
    held_mb = boot.image_gb * 1024 if boot.used_mb is None else boot.used_mb
    size_gb = -(-disk_mb(held_mb, room_mb) // 1024)
    return max(size_gb, boot.image_gb, _SMALLEST_DISK_GB.get(disk_type, 10))


def _used(value: object) -> int | None:
    """What a record or a label says a root held, in MiB; None where it says nothing."""
    return None if value is None or value == "" else int(str(value))


def _written_mb(boot: _Boot) -> int:
    """What the snapshot a Sandbox boots from holds over its Task's image, in MiB."""
    return int((boot.snapshot or {}).get("written_mb") or 0)


def _room_mb(request: SandboxRequest, boot: _Boot) -> int:
    """What a Sandbox may write over its image: its ``storage_mb``, less what the snapshot it
    boots from holds of that."""
    return max(0, request.resources.storage_mb - _written_mb(boot))


def _labels(request: SandboxRequest) -> dict[str, str]:
    return {
        MANAGED_LABEL: "true",
        EPISODE_LABEL: label_value(request.episode_id),
        ROLE_LABEL: request.role.value,
        RETENTION_LABEL: request.retention,
    }


def _tags(instance: Mapping[str, Any]) -> list[str]:
    return list((instance.get("tags") or {}).get("items") or ())


def _access_configs(instance: Mapping[str, Any]) -> list[dict[str, Any]]:
    interfaces = instance.get("networkInterfaces") or [{}]
    return list(interfaces[0].get("accessConfigs") or ())


def _orbits(resource: Mapping[str, Any], disk_id: str, recorded: str) -> bool:
    """Whether ``resource``, a disk or a snapshot of one, carries Orbit's label and comes of
    the disk ``recorded`` names, when the record names one, as ``disk_id`` says."""
    labelled = (resource.get("labels") or {}).get(MANAGED_LABEL) == "true"
    return labelled and (not recorded or disk_id == recorded)


def _portable_name(disk: str) -> str:
    """The standard snapshot of a snapshot's disk, which restores in another zone."""
    return resource_name(f"{disk.removeprefix('orbit-')}-portable")


def _instance_handle(handle: str) -> tuple[str, str]:
    location = handle.removeprefix(HANDLE_PREFIX)
    zone, _, name = location.partition("/")
    if not handle.startswith(HANDLE_PREFIX) or handle.startswith(SNAPSHOT_PREFIX):
        raise ProviderCapabilityError(f"{handle!r} is not a GCE sandbox handle")
    if not zone or not name or "/" in name:
        raise ProviderCapabilityError(f"{handle!r} is not a GCE sandbox handle")
    return zone, name


def _with_verifiers(needs: Sequence[SandboxNeeds]) -> list[SandboxNeeds]:
    """``needs`` and the needs of every verifier booted from their snapshots."""
    found: list[SandboxNeeds] = []
    for need in needs:
        current: SandboxNeeds | None = need
        while current is not None:
            found.append(current)
            current = current.verifier
    return found
