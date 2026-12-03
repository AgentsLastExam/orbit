r"""A Windows Station: Lanes on Windows Server, or one at a time on a client edition, each a
desktop session the Host opens over Remote Desktop.

* **Framework.** Each engine's in a version of its own, ``C:\ProgramData\Orbit\<version>``:
  the framework's Python, Cua Driver, Git for Windows, guestd and ``stationctl.py``. The paths
  the engine names on every Windows Sandbox, ``C:\ProgramData\Orbit\python`` and
  ``cua-driver``, are links to the version of the latest Run to begin; Lanes have their own
  stage roots (``lanes\<id>\stage``). Unpacked by a short PowerShell script under the
  machine-wide mutex, since nothing else runs before the Python does; ``stationctl`` then
  unpacks Git, installs the version's launcher service ``OrbitStation-<version>``, turns
  Remote Desktop on where it is off, and records the machine at its first install. It stays
  installed between Runs.
* **Lane.** A fresh standard account allowed to sign in over Remote Desktop, with a fresh
  password. The Host's RDP client (FreeRDP in a container, ``RDP_CLIENT``) signs it in through
  the Lane's SSH session, which forwards the machine's Remote Desktop port; the launcher then
  starts guestd as SYSTEM in that session and Cua Driver as the Lane, each in a job, guestd's
  with the Task's memory and the desktop's cost, its share of the CPUs and the session's
  shell. Windows Server without the Remote Desktop Session Host role signs two accounts in at
  once and a client edition one, which caps the Lanes (``capacity``); Home has no Remote
  Desktop server and is refused.
* **guestd.** Listens at the Lane's own loopback address and a port of its own with the Lane's
  token, reached through the same SSH session; the Gateway's tunnel runs over a connection
  of its own and listens at that address. CLIs launch through the framework's Git Bash
  (``git_bash``).
* **Verification.** The verifier directory, which Tasks name, is the machine's: a Lane holds
  the machine's verification slot while it verifies (``Backend.verification_slot``).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import shutil
import socket
import subprocess
import tarfile
import tempfile
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path, PureWindowsPath

from orbit.core.capability import Arch
from orbit.core.errors import GuestUnreachableError, ProviderCapabilityError, ProviderStartError
from orbit.core.sandbox import SANDBOX_GATEWAY_PORT, SandboxRequest
from orbit.core.taskspec import OperatingSystem
from orbit.run import HELPER_RUNTIME, orbit_image
from orbit.run.framework import station_framework, station_framework_identity
from orbit.run.process import end
from orbit.run.providers.desktop import await_drawn, require_resolution
from orbit.run.providers.station import stationctl
from orbit.run.providers.station.machine import Backend, Facts, Lane, Machine, Opened, answer_of
from orbit.run.providers.tunnel import GatewayTunnel, GuestdEndpoint
from orbit.run.transport import GuestClient, TcpTransport

__all__ = ["RDP_CLIENT", "WindowsBackend"]

ROOT = r"C:\ProgramData\Orbit"
#: What a Lane's idle desktop session took beside its Task's memory before the machine
#: measured one: 0.3 to 0.5 GiB measured.
DESKTOP_MB = 512
#: The Host's Remote Desktop client of every Lane.
RDP_CLIENT = orbit_image("orbit-rdp-client")
#: How long a Lane's session may take to sign in, its first sign-in making its profile.
_SIGN_IN_SEC = 180
#: Run by PowerShell as the administrator, one ``key=value`` per line: the machine, and what
#: it lacks for Lanes.
_PROBE = r"""$ErrorActionPreference = 'Stop'
Remove-Item -LiteralPath $PSCommandPath -ErrorAction SilentlyContinue
$os = Get-CimInstance Win32_OperatingSystem
$edition = (Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion').EditionID
$missing = @()
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$role = [Security.Principal.WindowsBuiltInRole]::Administrator
if (-not ([Security.Principal.WindowsPrincipal]$identity).IsInRole($role)) {
  $missing += 'an elevated administrator session over SSH'
}
if ($edition -like 'Core*') {
  $missing += "a Remote Desktop server, which $($os.Caption) lacks: " +
    'Pro, Enterprise, Education and Server have one'
}
$host_role = $false
if (Get-Command Get-WindowsFeature -ErrorAction SilentlyContinue) {
  $host_role = [bool](Get-WindowsFeature RDS-RD-Server).Installed
}
$root = 'C:\ProgramData\Orbit'
$ours = (Test-Path -LiteralPath "$root\state") -or (Test-Path -LiteralPath "$root\uninstalled")
if ((Test-Path -LiteralPath $root) -and -not $ours) {
  $missing += 'C:\ProgramData\Orbit for its own framework (it holds something else)'
}
$versions = @()
if ((Test-Path -LiteralPath "$root\state") -and -not (Test-Path -LiteralPath "$root\uninstalled")) {
  $versions = @(Get-ChildItem -LiteralPath $root -Directory | Where-Object {
    $_.Name -match '^[0-9a-f]{16}$' -and (Test-Path -LiteralPath "$($_.FullName)\stationctl.py")
  } | ForEach-Object Name)
}
$desktop = ''
if (Test-Path -LiteralPath "$root\state\desktop-mb") {
  $desktop = (Get-Content -Raw -LiteralPath "$root\state\desktop-mb").Trim()
}
$drive = [IO.DriveInfo]::new($env:SystemDrive)
"arch=$env:PROCESSOR_ARCHITECTURE"
"cpus=$([Environment]::ProcessorCount)"
"memory_kb=$($os.TotalVisibleMemorySize)"
"free_kb=$([math]::Floor($drive.AvailableFreeSpace / 1024))"
"details=$($os.Caption) $($os.Version)"
"name=$env:COMPUTERNAME"
"session_host=$host_role"
"product_type=$($os.ProductType)"
"console=$((Get-CimInstance Win32_ComputerSystem).UserName)"
"missing=$($missing -join ';')"
"framework=$($versions -join ' ')"
"desktop_mb=$desktop"
"""
#: Run by PowerShell as the administrator under the machine-wide mutex, with a framework
#: version's archive beside it: unpacks the version and has its ``stationctl`` install it, or,
#: when another Run installed it meanwhile, join it. Its files are deleted as it starts.
_INSTALL = r"""param([Parameter(Mandatory)][string]$Archive,
      [Parameter(Mandatory)][string]$Version, [Parameter(Mandatory)][string]$Identity,
      [Parameter(Mandatory)][string]$Run)
$ErrorActionPreference = 'Stop'
Remove-Item -LiteralPath $PSCommandPath -ErrorAction SilentlyContinue
$root = 'C:\ProgramData\Orbit'
$framework = "$root\$Version"
$python = "$framework\python\python.exe"
$lock = [Threading.Mutex]::new($false, 'Global\OrbitStation')
try { [void]$lock.WaitOne() } catch [Threading.AbandonedMutexException] { }
try {
  # What an earlier uninstall left for its caller: nothing of it runs any more.
  if (Test-Path -LiteralPath "$root\uninstalled") { & cmd.exe /d /c rd /s /q $root }
  if (Test-Path -LiteralPath "$framework\stationctl.py") {
    Remove-Item -LiteralPath $Archive
    & $python -I "$framework\stationctl.py" --locked join --identity $Identity --run $Run
    exit $LASTEXITCODE
  }
  if ((Test-Path -LiteralPath $root) -and -not (Test-Path -LiteralPath "$root\state")) {
    throw "$root holds something other than Orbit's framework"
  }
  if (-not (Test-Path -LiteralPath $root)) {
    # SYSTEM and Administrators alone, but for what every account runs of a version: its
    # Python, Cua Driver and Git. Made before anything is unpacked into it, which inherits it.
    [void](New-Item -ItemType Directory -Path $root)
    & icacls.exe $root /setowner '*S-1-5-32-544' /q | Out-Null
    & icacls.exe $root /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' /q |
      Out-Null
    [void](New-Item -ItemType Directory -Path "$root\state")
  }
  $unpacking = "$framework.unpacking"
  if (Test-Path -LiteralPath $unpacking) { & cmd.exe /d /c rd /s /q $unpacking }
  [void](New-Item -ItemType Directory -Path $unpacking)
  foreach ($shared in 'python', 'cua-driver', 'git') {
    [void](New-Item -ItemType Directory -Path "$unpacking\$shared")
    & icacls.exe "$unpacking\$shared" /grant '*S-1-5-32-545:(OI)(CI)RX' /q | Out-Null
  }
  & "$env:SystemRoot\System32\tar.exe" -xzf $Archive -C $unpacking
  if ($LASTEXITCODE) { & cmd.exe /d /c rd /s /q $unpacking; throw "tar exited $LASTEXITCODE" }
  Remove-Item -LiteralPath $Archive
  Rename-Item -LiteralPath $unpacking -NewName $Version
  & $python -I "$framework\stationctl.py" --locked install --identity $Identity --run $Run
  exit $LASTEXITCODE
} finally {
  $lock.ReleaseMutex()
}
"""


class WindowsBackend(Backend):
    os = OperatingSystem.WINDOWS
    root = ROOT
    desktop_mb = DESKTOP_MB
    #: An administrator's SSH session on Windows is elevated already.
    sudo = False

    def __init__(self) -> None:
        self._name = ""
        #: The framework version ``stationctl`` and guestd run from: this engine's once it is
        #: installed, until then one on the machine already.
        self.version = ""
        #: Who is signed in at the machine's own console, which a Lane's sign-in disconnects
        #: on a client edition.
        self._console = ""

    @property
    def home(self) -> str:
        return rf"{ROOT}\{self.version}"

    @property
    def git_bash(self) -> str:
        """The framework's Git Bash, whatever Git the machine has of its own."""
        return PureWindowsPath(self.home, "git", "bin", "bash.exe").as_posix()

    def stationctl(self, *args: str) -> str:
        """The command line that runs ``stationctl`` there, as the SSH server's ``cmd.exe``
        runs it: nothing in it needs quoting, so ``cmd.exe`` changes none of it."""
        line = [rf"{self.home}\python\python.exe", "-I", rf"{self.home}\stationctl.py", *args]
        if any(not part or set(part) & set(' "&|<>^%()') for part in line):
            raise ProviderStartError(f"cmd.exe would read an argument of stationctl's: {line}")
        return subprocess.list2cmdline(line)

    def stage_root(self, lane: Lane) -> str:
        return rf"{ROOT}\lanes\{lane.id}\stage"

    async def powershell(
        self,
        machine: Machine,
        script: str,
        *args: str,
        files: dict[str, Path] | None = None,
        timeout_sec: float = 300,
    ) -> tuple[int, str, str]:
        """``script`` as a file in the administrator's home there, with ``files`` beside it,
        run by PowerShell, which deletes it as it starts: never an encoded command line."""
        name = f"orbit-station-{uuid.uuid4().hex}.ps1"
        with tempfile.TemporaryDirectory(prefix="orbit-station-") as directory:
            path = Path(directory) / name
            path.write_text(script, encoding="utf-8-sig")
            await _deliver(machine, {name: path, **(files or {})}, Path(directory))
        command = subprocess.list2cmdline(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", name, *args]
        )  # fmt: skip
        return await machine.run(command, timeout_sec=timeout_sec)

    async def probe(self, machine: Machine) -> Facts:
        code, stdout, stderr = await self.powershell(machine, _PROBE, timeout_sec=180)
        found = dict(line.split("=", 1) for line in stdout.splitlines() if "=" in line)
        if code or "cpus" not in found:
            raise ProviderStartError(
                f"{machine.destination} did not answer the probe: "
                f"{(stderr or stdout).strip()[-500:] or f'exit {code}'}; its administrator must "
                "sign in over SSH with an elevated token"
            )
        arch = {"AMD64": Arch.X86_64, "ARM64": Arch.ARM64}.get(found.get("arch", "").strip())
        if arch is None:
            raise ProviderCapabilityError(f"{machine.destination} runs {found.get('arch')}")
        missing = [item for item in found.get("missing", "").strip().split(";") if item]
        if shutil.which("docker") is None:
            missing.append("Docker on the Host, which runs each Lane's Remote Desktop client")
        self._name = found.get("name", "").strip()
        self._console = found.get("console", "").strip()
        installed = found.get("framework", "").split()
        own = stationctl.version_name(
            station_framework_identity("windows", Path(stationctl.__file__))
        )
        self.version = own if own in installed or not installed else installed[0]
        measured = found.get("desktop_mb", "").strip()
        return Facts(
            os=OperatingSystem.WINDOWS,
            arch=arch,
            cpus=int(found.get("cpus") or 1),
            memory_mb=int(found.get("memory_kb") or 0) // 1024,
            free_mb=int(found.get("free_kb") or 0) // 1024,
            missing=tuple(missing),
            framework=" ".join(installed),
            details=found.get("details", "").strip(),
            lanes=self._sessions(found),
            desktop_mb=int(measured) if measured.isdigit() else None,
            name=self._name,
        )

    @staticmethod
    def _sessions(found: dict[str, str]) -> int | None:
        """The most accounts Windows lets sign in at once: one on a client edition, two on
        Windows Server for its administration, as many as fit with the Remote Desktop Session
        Host role."""
        if found.get("product_type", "").strip() == "1":
            return 1
        if found.get("session_host", "").strip() == "True":
            return None
        return stationctl.ADMINISTRATION_SESSIONS

    def framework(self, facts: Facts) -> tuple[str, Path]:
        if facts.arch is not Arch.X86_64:
            raise ProviderCapabilityError("the station Provider runs Windows on x86-64 only")
        return station_framework("windows", Path(stationctl.__file__))

    async def install(self, machine: Machine, facts: Facts, token: str) -> list[str]:
        # Made on the Host before anything is sent: a missing download fails here.
        identity, archive = await asyncio.to_thread(self.framework, facts)
        version = stationctl.version_name(identity)
        code, stdout, stderr = 5, "", ""
        if version in facts.framework.split():
            self.version = version
            code, stdout, stderr = await machine.run(
                self.stationctl("join", "--identity", identity, "--run", token), timeout_sec=600
            )
            if answer_of(stdout) is None:
                code = 5  # gone meanwhile: its install joins it, should another Run make it
        if code == 5:
            name = f"orbit-station-{uuid.uuid4().hex}.tar.gz"
            code, stdout, stderr = await self.powershell(
                machine,
                _INSTALL,
                "-Archive", name, "-Version", version, "-Identity", identity, "-Run", token,
                files={name: archive},
                timeout_sec=1800,
            )  # fmt: skip
        if code:
            said = stdout.strip().splitlines()[-1:] or [stderr.strip()[-1000:]]
            reason = (answer_of(stdout) or {}).get("refused") or said[0]
            raise ProviderStartError(
                f"could not set up Orbit's framework on {machine.destination}: {reason}"
            )
        self.version = version
        done = [str(line) for line in (answer_of(stdout) or {}).get("done", [])]
        if self._console and self.capacity(facts) == 1:
            done.append(
                f"{self._console} is signed in at its console, whom each Lane's sign-in "
                "disconnects: this edition of Windows signs one account in at a time"
            )
        return done

    async def uninstalled(self, machine: Machine) -> None:
        """The framework's directory, which ``stationctl`` emptied but for its own Python:
        removed once it has ended, without entering a link (``rd`` never does)."""
        remove = rf"if exist {ROOT}\uninstalled rd /s /q {ROOT} & if exist {ROOT} echo left"
        _, stdout, stderr = await machine.run(remove, timeout_sec=300)
        if "left" in stdout:
            raise ProviderStartError(
                f"could not remove {ROOT} from {machine.destination}: {stderr.strip()[-500:]}"
            )

    # --- a Lane ----------------------------------------------------------------------------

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
        """The Lane's session, signed in by the Host's client through the Lane's SSH session,
        and its guestd started there, or found running where it was kept. A session is drawn
        only while a client is signed in to it, so a kept Lane's gets one again whatever
        ``start_desktop`` says."""
        code, held = await self.control(machine, "secret", "--id", lane.id)
        if code or not held.get("token"):
            raise ProviderStartError(f"Lane {lane.id} has no secrets on {machine.destination}")
        token, password = str(held["token"]), str(held["password"])
        sessions: list[Callable[[], Awaitable[None]]] = []
        clients: list[GuestClient] = []
        tunnel: GatewayTunnel | None = None
        try:
            remote_desktop, guest = _free_port(), _free_port()
            forward = await asyncio.create_subprocess_exec(
                *machine.forward_argv(
                    [(remote_desktop, "127.0.0.1", 3389), (guest, lane.address, lane.port)]
                ),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            sessions.append(lambda: end(forward))
            await _listening(forward, remote_desktop)
            # Connected before anything of the sign-in begins (``stationctl.start_windows``).
            starting = await machine.session(
                self.stationctl("start", "--id", lane.id, "--wait-sec", str(_SIGN_IN_SEC))
            )
            sessions.append(lambda: end(starting))
            assert starting.stdout is not None and starting.stderr is not None
            waiting = await asyncio.wait_for(starting.stdout.readline(), 120)
            resolution = request.desktop_resolution
            client_of_desktop = _RemoteDesktop(lane)
            sessions.append(client_of_desktop.stop)
            if waiting:
                await client_of_desktop.start(
                    lane, self._name, remote_desktop, password, resolution.width, resolution.height
                )
            said, complaint = await asyncio.wait_for(
                asyncio.gather(starting.stdout.read(), starting.stderr.read()),
                _SIGN_IN_SEC + 120,
            )
            started = answer_of(said.decode(errors="replace")) or {}
            if await starting.wait() or "refused" in started or not started:
                reason = started.get("refused") or complaint.decode(errors="replace").strip()
                raise ProviderStartError(
                    f"could not start Lane {lane.id}'s guestd: {reason[-1000:]}; its Remote "
                    f"Desktop client said: {client_of_desktop.said() or 'nothing'}"
                )
            client = await _connect(guest, token, lane)
            clients.append(client)
            if targets:
                tunnel = GatewayTunnel(
                    GuestdEndpoint("127.0.0.1", guest, token, bind=lane.address),
                    listeners=[(SANDBOX_GATEWAY_PORT, 0)],
                    targets=targets,
                )
                await tunnel.start()
            await await_drawn(client)
            desktop = await require_resolution(client, request.desktop_resolution)
            home = str(started.get("home") or lane.home)
            _, _, free = await client.disk_usage(home)
            file_client = await _connect(guest, token, lane)
            clients.append(file_client)
        except BaseException:
            for each in clients:
                await asyncio.shield(each.close())
            if tunnel is not None:
                await asyncio.shield(tunnel.close())
            for close in reversed(sessions):
                await asyncio.shield(close())
            raise
        return Opened(
            client=client,
            file_client=file_client,
            tunnel=tunnel,
            watcher=None,
            desktop=desktop,
            free_mb=free >> 20,
            home=home,
            # guestd runs as SYSTEM, and its commands as the Lane get the Lane's own
            # environment: the Task's variables and the Gateway reach them with each command.
            variables={
                **request.env,
                **({"ORBIT_GATEWAY_URL": local_gateway} if local_gateway else {}),
            },
            sessions=sessions,
        )


async def _deliver(machine: Machine, files: dict[str, Path], scratch: Path) -> None:
    """Put Host files, by name, in the administrator's home there: as one tar stream on an SSH
    session's input, which Windows' own ``tar.exe`` unpacks, since a Windows SSH server need
    not serve SFTP."""
    bundle = scratch / "files.tar"
    with tarfile.open(bundle, "w") as stream:
        for name, path in files.items():
            stream.add(path, arcname=name)
    code, stdout, stderr = await machine.run("tar.exe -xf - -C .", stdin=bundle, timeout_sec=1800)
    if code:
        raise ProviderStartError(
            f"could not copy {', '.join(files)} to {machine.destination}: "
            f"{(stderr or stdout).strip()[-500:] or f'exit {code}'}"
        )


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


async def _listening(
    forward: asyncio.subprocess.Process, port: int, timeout_sec: float = 60
) -> None:
    """Wait until the SSH session forwards ``port``, or say why it ended."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_sec
    while loop.time() < deadline:
        if forward.returncode is not None:
            assert forward.stderr is not None
            said = (await forward.stderr.read()).decode(errors="replace").strip()
            raise ProviderStartError(f"the Lane's SSH session ended: {said[-500:]}")
        with contextlib.suppress(OSError):
            _, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 5)
            writer.close()
            return
        await asyncio.sleep(0.2)
    raise ProviderStartError("the Lane's SSH session did not forward its ports")


class _RemoteDesktop:
    """The Host's Remote Desktop client of a Lane, signed in with its password, which it
    reads on its standard input from a file only the Host's account reads, and keeps the
    session connected; what it says goes to a log of the Host's, removed with it."""

    def __init__(self, lane: Lane) -> None:
        self.name = f"orbit-rdp-{lane.id}-{secrets.token_hex(3)}"
        self._directory = Path(tempfile.mkdtemp(prefix="orbit-rdp-"))
        self._client: asyncio.subprocess.Process | None = None

    async def start(
        self, lane: Lane, domain: str, port: int, password: str, width: int, height: int
    ) -> None:
        secret = self._directory / "password"
        descriptor = os.open(secret, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            handle.write(password + "\n")
        try:
            with secret.open("rb") as given, (self._directory / "client.log").open("wb") as log:
                self._client = await asyncio.create_subprocess_exec(
                    "docker", "run", *HELPER_RUNTIME, "--rm", "-i", "--name", self.name,
                    "--network", "host",
                    RDP_CLIENT, str(port), domain or ".", lane.user, str(width), str(height),
                    stdin=given, stdout=log, stderr=log,
                )  # fmt: skip
        finally:
            secret.unlink()

    def said(self) -> str:
        try:
            return (self._directory / "client.log").read_text(errors="replace").strip()[-800:]
        except OSError:
            return ""

    async def stop(self) -> None:
        remove = await asyncio.create_subprocess_exec(
            "docker", "rm", "-f", self.name,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        await remove.wait()
        if self._client is not None:
            await end(self._client)
        shutil.rmtree(self._directory, ignore_errors=True)


async def _connect(port: int, token: str, lane: Lane) -> GuestClient:
    transport = TcpTransport("127.0.0.1", port, token=token)
    try:
        await transport.start(timeout_sec=120)
    except GuestUnreachableError as error:
        await transport.close()
        raise ProviderStartError(f"guestd did not answer in Lane {lane.id}: {error}") from error
    client = GuestClient(transport)
    try:
        health = await asyncio.wait_for(client.health(), timeout=60)
    except BaseException:
        await client.close()
        raise
    if (health.get("os"), health.get("agent_user")) != ("windows", lane.user):
        await client.close()
        raise ProviderStartError(
            f"guestd in Lane {lane.id} serves {health.get('agent_user')!r} on "
            f"{health.get('os')!r}, not {lane.user} on Windows"
        )
    return client
