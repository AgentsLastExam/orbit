"""A macOS Station: Lanes on a Mac, each a login session of its own, which Screen Sharing opens.

* **Framework.** Each engine's in a version of its own, ``/opt/orbit-station/<version>``: the
  framework's Python, guestd and ``stationctl.py``, unpacked by a short shell script under
  ``lockf``, since nothing else runs before the Python does. It stays installed between
  Runs; each Run's beginning points ``/opt/orbit-python``, where the engine names the
  framework's Python on every Mac, at its version's and turns Screen Sharing on where it is
  off. Each Lane has an APFS clone of that Python as its own, first on its ``PATH``, so
  nothing a Lane's verification adds to it reaches another Lane, and nothing the framework
  runs is the Mac's own Python.
* **Lane.** One of the Mac's Lane accounts, which stay between Sandboxes: each made at its
  first need, signed in once to click through Setup Assistant and logged out to record its
  home's baseline, then put back as that baseline after each Sandbox (``stationctl.py``).
* **Desktop.** Screen Sharing opens each Lane's own login session: ``guestd/screen.py``,
  run as root on the Mac, signs the Lane in with the password only root keeps, one sign-in
  at a time, and stays as the Lane's screen relay, through which every capture and every key
  and click reaches that session alone (``gui.py``). Its display is Screen Sharing's,
  1920x1080.
* **guestd.** Over SSH as root, inside the Lane's login session (``launchctl asuser``), so
  that every program the agent starts runs there, never in the console's.
* **Memory.** macOS limits no account's memory: Orbit's own watch, as root, ends the
  Lane's largest process once the Lane's processes together take more than its Task's
  memory and its desktop's cost, and a guestd lost then is reported as lost to memory.
  Nothing limits a Lane's CPUs.
* **Gateway.** Each Lane's tunnel listens on the Gateway's port at the Lane's own loopback
  address, an alias of ``lo0`` for as long as the Lane lives.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shlex
from pathlib import Path

from orbit.core.capability import Arch
from orbit.core.errors import (
    GuestUnreachableError,
    ProviderCapabilityError,
    ProviderStartError,
)
from orbit.core.sandbox import SANDBOX_GATEWAY_PORT, DesktopResolution, SandboxRequest
from orbit.core.taskspec import OperatingSystem
from orbit.run.framework import station_framework, station_framework_identity
from orbit.run.providers.desktop import await_drawn, require_resolution
from orbit.run.providers.memory import GuestEvents
from orbit.run.providers.station import stationctl
from orbit.run.providers.station.machine import (
    Backend,
    Channel,
    Facts,
    Lane,
    LaneMemory,
    LaneSession,
    Machine,
    Opened,
    answer_of,
)
from orbit.run.providers.tunnel import GatewayTunnel
from orbit.run.transport import GuestClient

__all__ = ["RESOLUTION", "WATCHER", "MacosBackend"]

_log = logging.getLogger("orbit.execution")

ROOT = "/opt/orbit-station"
#: What a Lane's login session took idle besides its Task's processes before the Mac measured
#: one: 2.5 to 3.6 GB of physical footprint, Setup Assistant done and the desktop drawn.
DESKTOP_MB = 3584
#: The display Screen Sharing gives a session of its own, which has this one mode.
RESOLUTION = DesktopResolution(width=1920, height=1080)
#: How long guestd may take to answer: another Lane's first login held a 16 GB Mac's load
#: past 150 for a minute and a half, and a guestd started then did not answer within 30 s.
GUESTD_START_SEC = 300
#: What the Mac needs, which preflight names when it is missing.
_TOOLS = (
    "sysadminctl", "dscl", "dseditgroup", "dsmemberutil", "createhomedir", "launchctl",
    "lockf", "tar", "ifconfig", "find", "cp",
)  # fmt: skip
_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
#: Run as root. One ``key=value`` per line: the Mac, and what it lacks for Lanes.
_PROBE = rf"""
export LC_ALL=C PATH={_PATH}
echo "kernel=$(uname -s)"
echo "arch=$(uname -m)"
echo "cpus=$(sysctl -n hw.logicalcpu)"
echo "memory_kb=$(( $(sysctl -n hw.memsize) / 1024 ))"
echo "free_kb=$(df -Pk /System/Volumes/Data | awk 'NR == 2 {{print $4}}')"
echo "details=macOS $(sw_vers -productVersion) $(sw_vers -buildVersion)"
missing=""
for tool in {" ".join(_TOOLS)}; do
    command -v "$tool" >/dev/null 2>&1 || missing="$missing $tool"
done
echo "missing=$missing"
echo "framework=$(ls {ROOT} 2>/dev/null | grep -E '^[0-9a-f]{{16}}$' | tr '\n' ' ')"
echo "desktop_mb=$(cat {ROOT}/state/desktop-mb 2>/dev/null)"
"""
#: Run as root with a framework version's archive on standard input: unpacks it and sets it
#: up under the machine-wide lock, or, when another Run installed it meanwhile, joins it.
#: macOS has ``lockf`` where Linux has ``flock``: given a descriptor, it locks it and leaves
#: it locked for the shell, and the program the shell becomes, that holds it.
_INSTALL = rf"""
set -eu
export PATH={_PATH}
station={ROOT} version=$1 identity=$2 run=$3
root=$station/$version
parent=$(dirname "$station") made=""
[ -d "$parent" ] || {{ mkdir -p "$parent"; made=$parent; }}
exec 9<"$parent"
lockf 9
if [ -e "$root/stationctl.py" ]; then
    cat >/dev/null
    exec "$root/python/bin/python3" -I "$root/stationctl.py" --locked join \
        --identity "$identity" --run "$run"
fi
[ -d "$station" ] || mkdir -m 0755 "$station"
rm -rf "$root.unpacking"
mkdir -m 0755 "$root.unpacking"
umask 022
if ! tar -xzf - -C "$root.unpacking" --no-same-owner --no-same-permissions; then
    rm -rf "$root.unpacking"
    exit 1
fi
chown -R 0:0 "$root.unpacking"
chmod -R go-w "$root.unpacking"
mv "$root.unpacking" "$root"
exec "$root/python/bin/python3" -I "$root/stationctl.py" --locked install --identity "$identity" \
    --run "$run" ${{made:+--made-parent "$made"}}
"""
#: Run as root: joins a framework version installed already, under the machine-wide lock, or
#: exits 5 when it is not there.
_JOIN = rf"""
set -eu
export PATH={_PATH}
station={ROOT} version=$1 identity=$2 run=$3
root=$station/$version
parent=$(dirname "$station")
[ -d "$parent" ] || exit 5
exec 9<"$parent"
lockf 9
[ -e "$root/stationctl.py" ] || exit 5
exec "$root/python/bin/python3" -I "$root/stationctl.py" --locked join \
    --identity "$identity" --run "$run"
"""
#: Run as root on the framework's Python: watches the memory of the uid's processes, their
#: physical footprint as macOS counts it, every second until its standard input closes.
#: When together they take more than the limit, it ends the largest of them, one begun
#: since the watch did if any is, never the session's login window, and writes its counts
#: on one line at every change: ``oom``, the times the Lane reached its limit, and
#: ``oom_kill``, the processes it ended, as a cgroup counts them on Linux.
WATCHER = r"""
import ctypes, os, select, signal, struct, sys, time
uid, limit = int(sys.argv[1]), int(sys.argv[2]) << 20
libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
libc.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
libc.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
libc.proc_name.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]

def pids():
    found = set()
    for kind in (4, 5):  # PROC_UID_ONLY, PROC_RUID_ONLY
        buffer = (ctypes.c_int * 8192)()
        size = libc.proc_listpids(kind, uid, buffer, ctypes.sizeof(buffer))
        found.update(pid for pid in buffer[: max(0, size) // 4] if pid > 0)
    return found

def footprint(pid):
    usage = ctypes.create_string_buffer(96)  # struct rusage_info_v0
    if libc.proc_pid_rusage(pid, 0, usage) != 0:
        return 0
    return struct.unpack_from("Q", usage.raw, 72)[0]  # ri_phys_footprint

def name(pid):
    buffer = ctypes.create_string_buffer(256)
    libc.proc_name(pid, buffer, 256)
    return buffer.value.decode(errors="replace")

first = pids()
oom = kills = 0
last = None
while True:
    sizes = {pid: footprint(pid) for pid in pids()}
    if sum(sizes.values()) > limit:
        oom += 1
        candidates = [pid for pid in sizes if name(pid) != "loginwindow"]
        newer = [pid for pid in candidates if pid not in first] or candidates
        if newer:
            try:
                os.kill(max(newer, key=sizes.get), signal.SIGKILL)
                kills += 1
            except OSError:
                pass
    counts = f"oom {oom} oom_kill {kills}"
    if counts != last:
        sys.stdout.write(counts + "\n")
        sys.stdout.flush()
        last = counts
    if select.select([0], [], [], 1.0)[0] and not os.read(0, 4096):
        break
"""


class MacosBackend(Backend):
    os = OperatingSystem.MACOS
    root = ROOT
    desktop_mb = DESKTOP_MB
    resolution = RESOLUTION

    def __init__(self) -> None:
        #: The framework version ``stationctl`` and guestd run from: this engine's once it is
        #: installed, until then one on the Mac already.
        self.version = ""

    @property
    def home(self) -> str:
        return f"{ROOT}/{self.version}"

    @property
    def python(self) -> str:
        return f"{self.home}/python/bin/python3"

    async def probe(self, machine: Machine) -> Facts:
        code, stdout, stderr = await machine.run(
            f"sh -c {shlex.quote(_PROBE)}", root=True, timeout_sec=120
        )
        found = dict(
            line.split("=", 1) for line in stdout.splitlines() if "=" in line and line[0] != " "
        )
        if code or found.get("kernel") != "Darwin":
            raise ProviderStartError(
                f"{machine.destination} did not answer the probe as root: "
                f"{(stderr or stdout).strip()[-500:] or f'exit {code}'}; its administrator must "
                "be root, or run sudo without a password or with the one "
                "sandbox.station.sudo_password_file names"
            )
        if found.get("arch") != "arm64":
            raise ProviderCapabilityError(
                f"{machine.destination} is a Mac of {found.get('arch')}; the station Provider "
                "serves Apple silicon"
            )
        installed = found.get("framework", "").split()
        own = stationctl.version_name(
            station_framework_identity("macos", Path(stationctl.__file__), driver=False)
        )
        self.version = own if own in installed or not installed else installed[0]
        measured = found.get("desktop_mb", "").strip()
        return Facts(
            os=OperatingSystem.MACOS,
            arch=Arch.ARM64,
            cpus=int(found.get("cpus") or 1),
            memory_mb=int(found.get("memory_kb") or 0) // 1024,
            free_mb=int(found.get("free_kb") or 0) // 1024,
            missing=tuple(found.get("missing", "").split()),
            framework=" ".join(installed),
            details=found.get("details", "").strip(),
            desktop_mb=int(measured) if measured.isdigit() else None,
        )

    def framework(self, facts: Facts) -> tuple[str, Path]:
        return station_framework("macos", Path(stationctl.__file__), driver=False)

    async def install(self, machine: Machine, facts: Facts, token: str) -> list[str]:
        # Made on the Host before anything is sent: a missing download fails here.
        identity, archive = await asyncio.to_thread(self.framework, facts)
        version = stationctl.version_name(identity)
        arguments = f"orbit {version} {shlex.quote(identity)} {token}"
        code, stdout, stderr = 5, "", ""
        if version in facts.framework.split():
            code, stdout, stderr = await machine.run(
                f"bash -c {shlex.quote(_JOIN)} {arguments}", root=True, timeout_sec=600
            )
        if code == 5:
            code, stdout, stderr = await machine.run(
                f"bash -c {shlex.quote(_INSTALL)} {arguments}",
                root=True,
                stdin=archive,
                timeout_sec=1800,
            )
        answer = answer_of(stdout) or {}
        if code:
            said = answer.get("refused") or stderr.strip()[-1000:] or f"exit {code}"
            raise ProviderStartError(
                f"could not install Orbit's framework on {machine.destination}: {said}"
            )
        self.version = version
        return [str(line) for line in answer.get("done", [])]

    # --- a Lane ----------------------------------------------------------------------------

    def lane_dir(self, lane: Lane) -> str:
        return f"{ROOT}/lanes/{lane.id}"

    def stage_root(self, lane: Lane) -> str:
        """The Lane's own, below its directory, which only root enters."""
        return f"{self.lane_dir(lane)}/stage"

    def environment(
        self, lane: Lane, request: SandboxRequest, local_gateway: str | None
    ) -> dict[str, str]:
        """What guestd runs with, and so every command it starts: the Lane's own Python first
        for the framework's commands, never the agent's, the Lane's screen relay, the Task's
        variables and the Gateway at the Lane's address."""
        return {
            "PATH": f"{self.lane_dir(lane)}/bin:{_PATH}",
            "ORBIT_FRAMEWORK_PATH": f"{self.lane_dir(lane)}/bin",
            "HOME": "/var/root",
            "LANG": "en_US.UTF-8",
            "SHELL": "/bin/zsh",
            "ORBIT_AGENT_USER": lane.user,
            "ORBIT_AGENT_HOME": lane.home,
            # The relay's own socket, in the Lane's directory, which the Lane cannot change, not
            # the link in its home, which it could point at another Lane's relay.
            "ORBIT_SCREEN_SOCKET": f"{self.lane_dir(lane)}/screen.sock",
            **request.env,
            **({"ORBIT_GATEWAY_URL": local_gateway} if local_gateway else {}),
        }

    async def screen(self, machine: Machine, lane: Lane) -> dict[str, object]:
        """Sign the Lane in, or attach to its session, and keep its screen relay serving."""
        own = self.lane_dir(lane)
        command = shlex.join(
            [
                self.python, "-I", f"{self.home}/guestd/screen.py", "up", "--user", lane.user,
                "--uid", str(lane.uid), "--gid", str(lane.uid),
                "--password-file", f"{own}/password", "--socket", f"{own}/screen.sock",
                "--pid-file", f"{own}/screen.pid", "--lock", f"{ROOT}/state/login.lock",
                "--expect", str(RESOLUTION.width), str(RESOLUTION.height),
            ]
        )  # fmt: skip
        code, stdout, stderr = await machine.run(command, root=True, timeout_sec=900)
        lines = stdout.strip().splitlines()
        try:
            answer = json.loads(lines[-1]) if lines else {}
        except ValueError:
            answer = {}
        if code == 3 and answer.get("refused") == "size":
            raise ProviderCapabilityError(
                f"Screen Sharing gave Lane {lane.id} a {answer.get('width')}x"
                f"{answer.get('height')} desktop, not {RESOLUTION}"
            )
        if code or not answer.get("serving"):
            raise ProviderStartError(
                f"could not open the desktop of Lane {lane.id}: "
                f"{answer.get('refused') or (stderr or stdout).strip()[-1000:]}"
            )
        return answer

    async def open(
        self,
        machine: Machine,
        lane: Lane,
        request: SandboxRequest,
        *,
        local_gateway: str | None,
        targets: list[tuple[str, int]],
        start_desktop: bool,
    ) -> Opened:
        try:
            await self.screen(machine, lane)
        except ProviderStartError as error:
            # Measured on macOS 27.2, in 3 of about 90 sign-ins: Screen Sharing's agent in the
            # new session refused the server's messages ("not the registered screensharingd")
            # and the session drew nothing; the next session of the account drew.
            _log.warning(
                "station %s: Lane %s showed nothing (%s); signing it in again",
                machine.destination,
                lane.id,
                error,
            )
            code, answer = await self.control(machine, "logout", "--id", lane.id)
            if code:
                raise ProviderStartError(
                    f"could not log Lane {lane.id} out to sign it in again: {answer}"
                ) from error
            await self.screen(machine, lane)
        environment = self.environment(lane, request, local_gateway)
        guestd = [
            "launchctl", "asuser", str(lane.uid), "env", "-i",
            *(f"{name}={value}" for name, value in environment.items()),
            self.python, "-I", f"{self.home}/guestd/main.py", "--stdio",
        ]  # fmt: skip
        memory = LaneMemory(request.resources.memory_mb)
        opened: list[GuestClient] = []
        tunnel: GatewayTunnel | None = None
        try:
            # What admission held for the Lane: its Task's memory and its desktop's cost.
            limit = request.resources.memory_mb + (lane.desktop_mb or self.desktop_mb)
            watch = machine.as_root(
                shlex.join([self.python, "-I", "-c", WATCHER, str(lane.uid), str(limit)])
            )
            memory.watcher = await GuestEvents.start(
                machine.argv(watch),
                counter="Orbit's watch of its memory",
                preamble=machine.password_line(),
            )
            client = await self._connect(machine, lane, guestd, memory)
            opened.append(client)
            if targets:
                relay = [
                    self.python, "-I", f"{self.home}/guestd/tunnel.py", "--bind", lane.address,
                ]  # fmt: skip

                def command(listeners: list[tuple[int, int]]) -> str:
                    listening = [f"--listen={port}:{target}" for port, target in listeners]
                    return machine.as_root(shlex.join([*relay, *listening]))

                tunnel = GatewayTunnel(
                    Channel(machine),
                    listeners=[(SANDBOX_GATEWAY_PORT, 0)],
                    targets=targets,
                    relay=command,
                    preamble=machine.password_line(),
                )
                await tunnel.start()
            await await_drawn(client)
            desktop = await require_resolution(client, request.desktop_resolution)
            _, _, free = await client.disk_usage(lane.home)
            file_client = await self._connect(machine, lane, guestd, memory)
            opened.append(file_client)
        except BaseException:
            for each in opened:
                await asyncio.shield(each.close())
            if tunnel is not None:
                await asyncio.shield(tunnel.close())
            await asyncio.shield(memory.close())
            raise
        return Opened(
            client=client,
            file_client=file_client,
            tunnel=tunnel,
            watcher=memory.watcher,
            desktop=desktop,
            free_mb=free >> 20,
        )

    async def _connect(
        self, machine: Machine, lane: Lane, guestd: list[str], memory: LaneMemory
    ) -> GuestClient:
        command = machine.as_root(shlex.join(guestd))
        transport = LaneSession(
            machine.argv(f"cd / && exec {command}"), memory, machine.password_line()
        )
        await transport.start()
        # Output acknowledged, as from Orchard's macOS VMs: the SSH session's own buffers
        # cannot then hold a command's output past its exit.
        client = GuestClient(transport, acknowledge_exec_output=True)
        try:
            health = await client.health(timeout_sec=GUESTD_START_SEC)
        except BaseException as error:
            await client.close()
            if isinstance(error, (GuestUnreachableError, TimeoutError)):
                raise ProviderStartError(
                    f"guestd did not answer in Lane {lane.id}: {error}"
                ) from error
            raise
        served = (health.get("agent_user"), health.get("framework_uid"), health.get("agent_uid"))
        if served != (lane.user, 0, lane.uid) or health.get("os") != "macos":
            await client.close()
            raise ProviderStartError(
                f"guestd in Lane {lane.id} serves {served}, not {lane.user} ({lane.uid}) as root"
            )
        return client
