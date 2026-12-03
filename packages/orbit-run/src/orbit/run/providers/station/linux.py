"""A Linux Station: Lanes on a machine with systemd, cgroup v2 and an X11 desktop session.

* **Framework.** One directory, ``/opt/orbit-station``: the framework's Python, Cua Driver,
  guestd and ``stationctl.py``, unpacked by a short shell script, since nothing else runs
  before the Python does.
* **Lane.** Each guestd session runs as root in a scope of the Lane's slice
  (``orbit-<id>.slice``, holding its memory, CPUs and tasks), ``OOMPolicy=continue`` so that a
  process past the memory dies alone, and in the Lane's own mount namespace, where the paths
  the engine names on every Linux Sandbox are the Lane's (``stationctl.namespace_script``).
* **Desktop.** Orbit starts ``Xvfb`` at the Run's resolution with a cookie only the Lane holds,
  a session bus of its own, and the machine's own X session, its screen lockers hidden in
  the Lane's own autostart. guestd starts Cua Driver in it on the Lane's own socket.
* **Gateway.** Lanes share the machine's network, so each Lane's tunnel listens on the
  Gateway's port at the Lane's own loopback address.
"""

from __future__ import annotations

import asyncio
import shlex
import uuid
from pathlib import Path

from orbit.core.capability import Arch
from orbit.core.errors import (
    GuestUnreachableError,
    MemoryExhaustedError,
    ProviderCapabilityError,
    ProviderStartError,
)
from orbit.core.sandbox import SANDBOX_GATEWAY_PORT, SandboxRequest
from orbit.core.taskspec import OperatingSystem
from orbit.run.framework import station_framework
from orbit.run.guestd.gui import ACCOUNT_SOCKET, DRIVER_ENVIRONMENT
from orbit.run.providers.desktop import await_drawn, require_resolution
from orbit.run.providers.memory import WATCHER, GuestEvents
from orbit.run.providers.station import stationctl
from orbit.run.providers.station.machine import Backend, Facts, Lane, Machine, Opened
from orbit.run.providers.tunnel import GatewayTunnel
from orbit.run.transport import GuestClient, StdioTransport

__all__ = ["LinuxBackend"]

ROOT = "/opt/orbit-station"
PYTHON = f"{ROOT}/python/bin/python3"
#: What a Lane's full XFCE session took idle, measured at 0.40 to 0.48 GiB of its slice.
OVERHEAD_MB = 512
#: What the machine needs, which preflight names when it is missing.
_TOOLS = (
    "Xvfb", "dbus-daemon", "useradd", "usermod", "userdel", "groupdel", "systemd-run",
    "systemctl", "loginctl", "journalctl", "unshare", "mount", "umount", "tar", "flock",
)  # fmt: skip
#: Run as root. One ``key=value`` per line: the machine, and what it lacks for Lanes.
_PROBE = rf"""
export LC_ALL=C
echo "kernel=$(uname -s)"
echo "arch=$(uname -m)"
echo "cpus=$(nproc 2>/dev/null || getconf _NPROCESSORS_ONLN)"
echo "memory_kb=$(awk '/^MemTotal:/ {{print $2}}' /proc/meminfo)"
echo "free_kb=$(df -Pk /home 2>/dev/null | awk 'NR == 2 {{print $4}}')"
echo "details=$(. /etc/os-release 2>/dev/null; echo "$PRETTY_NAME") $(uname -r)"
missing=""
[ "$(cat /proc/1/comm 2>/dev/null)" = systemd ] || missing="$missing systemd"
[ -e /sys/fs/cgroup/cgroup.controllers ] || missing="$missing cgroup-v2"
ls /usr/share/xsessions/*.desktop >/dev/null 2>&1 || missing="$missing an-X11-session"
for tool in {" ".join(_TOOLS)}; do
    command -v "$tool" >/dev/null 2>&1 || missing="$missing $tool"
done
echo "missing=$missing"
echo "framework=$(cat {ROOT}/state/identity 2>/dev/null)"
"""
#: Run as root with the framework archive on standard input: unpacks it and records the
#: machine under the machine-wide lock, or, when another Run installed it meanwhile, joins.
_INSTALL = rf"""
set -eu
root={ROOT} identity=$1 run=$2
parent=$(dirname "$root") made=""
[ -d "$parent" ] || {{ mkdir -p "$parent"; made=$parent; }}
exec 9<"$parent"
flock 9
if [ -e "$root" ]; then
    cat >/dev/null
    exec "$root/python/bin/python3" -I "$root/stationctl.py" --locked join \
        --identity "$identity" --run "$run"
fi
mkdir -m 0755 "$root"
if ! tar -xz -C "$root" --no-same-owner --no-same-permissions; then rm -rf "$root"; exit 1; fi
chown -R 0:0 "$root"
exec "$root/python/bin/python3" -I "$root/stationctl.py" --locked install --identity "$identity" \
    --run "$run" ${{made:+--made-parent "$made"}}
"""
#: Run as root: joins the framework another Run installed, under the machine-wide lock, or
#: exits 5 when there is none.
_JOIN = rf"""
set -eu
root={ROOT} identity=$1 run=$2
parent=$(dirname "$root")
[ -d "$parent" ] || exit 5
exec 9<"$parent"
flock 9
[ -e "$root/stationctl.py" ] || exit 5
exec "$root/python/bin/python3" -I "$root/stationctl.py" --locked join \
    --identity "$identity" --run "$run"
"""
#: Run as the Lane, on the framework's Python, with the Lane's environment: starts its X
#: server (only the holder of its cookie may connect), its session bus and the machine's own
#: X session, as a display manager would, each detached with its output in the Lane's log
#: directory. Prints the session it started.
_DESKTOP = r"""
import glob, os, shutil, subprocess, sys, time
width, height = sys.argv[1], sys.argv[2]
home, display = os.environ["HOME"], os.environ["DISPLAY"]
logs = os.path.join(home, ".orbit", "log")

def start(argv, name):
    with open(os.path.join(logs, name + ".log"), "ab") as output:
        return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                                start_new_session=True)

def wait(ready, process, what):
    deadline = time.monotonic() + 30
    while not ready():
        if process.poll() is not None or time.monotonic() > deadline:
            with open(os.path.join(logs, what + ".log"), "rb") as log:
                said = log.read()[-800:].decode(errors="replace")
            sys.exit(f"{what} did not start: {said}")
        time.sleep(0.1)

server = start(["Xvfb", display, "-screen", "0", f"{width}x{height}x24", "-auth",
                os.environ["XAUTHORITY"], "-nolisten", "tcp", "-noreset"], "xvfb")
wait(lambda: os.path.exists("/tmp/.X11-unix/X" + display.lstrip(":")), server, "xvfb")
address = os.environ["DBUS_SESSION_BUS_ADDRESS"]
bus = start(["dbus-daemon", "--session", "--address=" + address, "--nofork", "--nopidfile"], "dbus")
wait(lambda: os.path.exists(address.split("path=", 1)[1]), bus, "dbus")
# No screen locker or saver: nobody could unlock it, and without a display manager
# light-locker crashes at every start, a crash report each time.
autostart = os.path.join(home, ".config", "autostart")
os.makedirs(autostart, exist_ok=True)
for name in ("light-locker", "xscreensaver", "xfce4-screensaver", "gnome-screensaver",
             "mate-screensaver"):
    if os.path.exists(f"/etc/xdg/autostart/{name}.desktop"):
        with open(os.path.join(autostart, name + ".desktop"), "w") as entry:
            entry.write("[Desktop Entry]\nHidden=true\n")
if shutil.which("xset"):
    subprocess.run(["xset", "s", "off", "-dpms"], stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, check=False)
for path in sorted(glob.glob("/usr/share/xsessions/*.desktop")):
    with open(path, errors="replace") as entry:
        command = next((line.split("=", 1)[1].strip() for line in entry
                        if line.startswith("Exec=")), "")
    if command:
        break
else:
    sys.exit("no X session in /usr/share/xsessions")
if os.access("/etc/X11/Xsession", os.X_OK):
    start(["/etc/X11/Xsession", command], "session")
else:
    start(["sh", "-c", "exec " + command], "session")
print(command)
"""
#: How long a lost guestd session waits for the memory watcher's session to end too.
_SETTLE_SEC = 10.0


class LinuxBackend(Backend):
    os = OperatingSystem.LINUX
    root = ROOT
    overhead_mb = OVERHEAD_MB
    #: Each Lane's mount namespace (``stationctl.namespace_script``).
    own_paths = True

    async def probe(self, machine: Machine) -> Facts:
        code, stdout, stderr = await machine.run(
            f"sh -c {shlex.quote(_PROBE)}", root=True, timeout_sec=120
        )
        found = dict(
            line.split("=", 1) for line in stdout.splitlines() if "=" in line and line[0] != " "
        )
        if code or "kernel" not in found:
            raise ProviderStartError(
                f"{machine.destination} did not answer the probe as root: "
                f"{(stderr or stdout).strip()[-500:] or f'exit {code}'}; its administrator must "
                "be root, or run sudo without a password or with the one "
                "sandbox.station.sudo_password_file names"
            )
        machine_arch = {"x86_64": Arch.X86_64, "aarch64": Arch.ARM64, "arm64": Arch.ARM64}
        arch = machine_arch.get(found.get("arch", ""))
        if arch is None:
            raise ProviderCapabilityError(f"{machine.destination} runs {found.get('arch')}")
        return Facts(
            os=OperatingSystem.LINUX,
            arch=arch,
            cpus=int(found.get("cpus") or 1),
            memory_mb=int(found.get("memory_kb") or 0) // 1024,
            free_mb=int(found.get("free_kb") or 0) // 1024,
            missing=tuple(found.get("missing", "").split()),
            framework=found.get("framework", "").strip(),
            details=found.get("details", "").strip(),
        )

    def framework(self, facts: Facts) -> tuple[str, Path]:
        platform = "linux-arm64" if facts.arch is Arch.ARM64 else "linux"
        return station_framework(platform, Path(stationctl.__file__))

    async def install(self, machine: Machine, facts: Facts, token: str) -> None:
        # Made on the Host before anything is sent: a missing download fails here.
        identity, archive = await asyncio.to_thread(self.framework, facts)
        arguments = f"orbit {shlex.quote(identity)} {token}"
        code, stdout, stderr = 5, "", ""
        if facts.framework:
            code, stdout, stderr = await machine.run(
                f"bash -c {shlex.quote(_JOIN)} {arguments}", root=True, timeout_sec=600
            )
        # Absent, or another engine's that its join removed: this engine's is installed.
        for _ in range(2):
            if code not in (4, 5):
                break
            code, stdout, stderr = await machine.run(
                f"bash -c {shlex.quote(_INSTALL)} {arguments}",
                root=True,
                stdin=archive,
                timeout_sec=1800,
            )
        if code:
            said = stdout.strip().splitlines()[-1:] or [stderr.strip()[-1000:]]
            raise ProviderStartError(
                f"could not install Orbit's framework on {machine.destination}: {said[0]}"
            )

    def hold_argv(self, machine: Machine, token: str) -> list[str]:
        return machine.argv(machine.as_root(self.stationctl("hold", "--run", token)))

    # --- a Lane ----------------------------------------------------------------------------

    def environment(
        self, lane: Lane, request: SandboxRequest, local_gateway: str | None
    ) -> dict[str, str]:
        """What guestd runs with, and so every command it starts: the Lane's session, the
        Lane's own Cua Driver, the Task's variables and the Gateway at the Lane's address."""
        run = f"{lane.home}/.orbit/run"
        return {
            "PATH": f"/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:{ROOT}/bin",
            "HOME": "/root",
            "LANG": "C.UTF-8",
            "SHELL": "/bin/bash",
            "ORBIT_AGENT_USER": lane.user,
            "ORBIT_AGENT_HOME": lane.home,
            "DISPLAY": f":{lane.display}",
            "XAUTHORITY": f"{lane.home}/.orbit/Xauthority",
            "XDG_RUNTIME_DIR": run,
            "XDG_SESSION_TYPE": "x11",
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path={run}/bus",
            "ORBIT_CUA_DRIVER": f"{ROOT}/bin/cua-driver",
            "ORBIT_CUA_DRIVER_SOCKET": f"{lane.home}/{ACCOUNT_SOCKET}",
            "ORBIT_CUA_DRIVER_LOG": f"{lane.home}/.orbit/log/cua-driver.log",
            **DRIVER_ENVIRONMENT,
            **request.env,
            **({"ORBIT_GATEWAY_URL": local_gateway} if local_gateway else {}),
        }

    def in_lane(self, lane: Lane, tag: str, argv: list[str]) -> str:
        """``argv`` as root in a scope of the Lane's slice and in the Lane's mount namespace,
        where the engine's paths are the Lane's (``stationctl.namespace_script``)."""
        holder = stationctl.namespace_unit(lane.id)
        enter = (
            f'pid=$(systemctl show -p MainPID --value {holder}) && [ "$pid" -gt 0 ] '
            '&& exec nsenter --target "$pid" --mount -- "$@"'
        )
        scoped = [
            "systemd-run", "--quiet", "--scope", f"--slice={lane.slice}",
            f"--unit=orbit-{lane.id}-{tag}-{uuid.uuid4().hex[:8]}", "-p", "OOMPolicy=continue",
            "--", "/bin/sh", "-c", enter, "sh", *argv,
        ]  # fmt: skip
        return shlex.join(scoped)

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
        environment = self.environment(lane, request, local_gateway)
        guestd = [
            "env", "-i", *(f"{name}={value}" for name, value in environment.items()),
            PYTHON, "-I", f"{ROOT}/guestd/main.py", "--stdio",
        ]  # fmt: skip
        memory = _Memory(request.resources.memory_mb)
        opened: list[GuestClient] = []
        tunnel: GatewayTunnel | None = None
        try:
            client = await self._connect(machine, lane, guestd, memory, "guestd")
            opened.append(client)
            if start_desktop:
                code, stdout, stderr, _ = await client.exec(
                    [
                        PYTHON,
                        "-I",
                        "-c",
                        _DESKTOP,
                        *map(
                            str,
                            (request.desktop_resolution.width, request.desktop_resolution.height),
                        ),
                    ],
                    run_as=lane.user,
                    timeout_sec=120,
                )
                if code != 0:
                    raise ProviderStartError(
                        f"could not open the desktop of Lane {lane.id}: "
                        f"{(stderr or stdout).strip()[-1000:]}"
                    )
            watch = machine.as_root(
                shlex.join(
                    [
                        PYTHON,
                        "-I",
                        "-c",
                        WATCHER,
                        f"/sys/fs/cgroup/orbit.slice/{lane.slice}/memory.events",
                    ]
                )
            )
            memory.watcher = await GuestEvents.start(
                machine.argv(watch), counter="its cgroup", preamble=machine.password_line()
            )
            if targets:
                relay = [
                    "env", "-i", PYTHON, "-I", f"{ROOT}/guestd/tunnel.py", "--bind", lane.address,
                ]  # fmt: skip

                def command(listeners: list[tuple[int, int]]) -> str:
                    listening = [f"--listen={port}:{target}" for port, target in listeners]
                    return machine.as_root(self.in_lane(lane, "tunnel", [*relay, *listening]))

                tunnel = GatewayTunnel(
                    _Channel(machine),
                    listeners=[(SANDBOX_GATEWAY_PORT, 0)],
                    targets=targets,
                    relay=command,
                    preamble=machine.password_line(),
                )
                await tunnel.start()
            await await_drawn(client)
            desktop = await require_resolution(client, request.desktop_resolution)
            _, _, free = await client.disk_usage(lane.home)
            file_client = await self._connect(machine, lane, guestd, memory, "files")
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
        self, machine: Machine, lane: Lane, guestd: list[str], memory: _Memory, tag: str
    ) -> GuestClient:
        command = machine.as_root(self.in_lane(lane, tag, guestd))
        transport = _Session(
            machine.argv(f"cd / && exec {command}"), memory, machine.password_line()
        )
        await transport.start()
        client = GuestClient(transport)
        try:
            health = await asyncio.wait_for(client.health(), timeout=60)
        except BaseException as error:
            await client.close()
            if isinstance(error, (GuestUnreachableError, TimeoutError)):
                raise ProviderStartError(
                    f"guestd did not answer in Lane {lane.id}: {error}"
                ) from error
            raise
        served = (health.get("agent_user"), health.get("framework_uid"), health.get("agent_uid"))
        if served != (lane.user, 0, lane.uid):
            await client.close()
            raise ProviderStartError(
                f"guestd in Lane {lane.id} serves {served}, not {lane.user} ({lane.uid}) as root"
            )
        return client


class _Channel:
    """SSH sessions into the machine, for the Gateway's tunnel."""

    def __init__(self, machine: Machine) -> None:
        self._machine = machine

    async def argv(self, remote_command: str) -> list[str]:
        return self._machine.argv(f"cd / && exec {remote_command}")


class _Memory:
    """The OOM kills in the Lane's slice as its cgroup counts them, which guestd's sessions
    consult when their stream ends unasked: guestd runs in the slice, so its memory's limit
    can end guestd too."""

    def __init__(self, memory_mb: int) -> None:
        self.memory_mb = memory_mb
        self.watcher: GuestEvents | None = None

    async def close(self) -> None:
        if self.watcher is not None:
            await self.watcher.close()


class _Session(StdioTransport):
    """guestd over SSH as root: given the sudo password first, where the Run gives one, and
    whose stream ending unasked, once guestd has answered, says whether an OOM kill in the
    Lane came first."""

    def __init__(self, argv: list[str], memory: _Memory, preamble: bytes = b"") -> None:
        super().__init__(argv)
        self._memory = memory
        self._preamble = preamble
        self._answered = False
        self._closing = False
        self._explained: GuestUnreachableError | None = None

    async def start(self) -> None:
        await super().start()
        if self._preamble:
            await self.send(self._preamble)

    async def recv(self) -> str:
        line = await super().recv()
        self._answered = True
        return line

    async def close(self) -> None:
        self._closing = True
        await super().close()

    async def explain(self, error: GuestUnreachableError) -> GuestUnreachableError:
        watcher = self._memory.watcher
        if self._closing or not self._answered or watcher is None:
            return error
        if self._explained is not None:
            return self._explained
        await watcher.settled(_SETTLE_SEC)
        explained = error
        if (evidence := watcher.oom_killed()) is not None:
            explained = MemoryExhaustedError(
                f"the Lane was lost after an OOM kill in it (its Task declares "
                f"{self._memory.memory_mb} MiB): {evidence} ({error})"
            )
            explained.__cause__ = error
        self._explained = explained
        return explained
