"""The station Provider's view of one machine: SSH access as its administrator, what a probe
found on it, a Lane's record, and the seams each operating system fills (``Backend``).

Everything that differs between operating systems is a ``Backend`` method: how the framework
is installed before Python exists there, how guestd is reached in a Lane (over its SSH
session's standard streams, or a forwarded loopback port with a token), how the Gateway
reaches a Lane, and how its desktop is opened. ``stationctl.py`` holds the machine's own
half, run there as root, or on Windows as the elevated administrator.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import shlex
import shutil
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from orbit.core.capability import Arch
from orbit.core.config import StationProviderConfig
from orbit.core.errors import GuestUnreachableError, MemoryExhaustedError, ProviderStartError
from orbit.core.sandbox import DesktopResolution, SandboxRequest
from orbit.core.taskspec import OperatingSystem
from orbit.run.process import end
from orbit.run.providers.memory import GuestEvents
from orbit.run.providers.tunnel import GatewayTunnel
from orbit.run.transport import GuestClient, StdioTransport

__all__ = [
    "Backend",
    "Channel",
    "Facts",
    "Lane",
    "LaneMemory",
    "LaneSession",
    "Machine",
    "Opened",
    "answer_of",
]

_NO_ANSWER = object()
#: How long a lost guestd session waits for the memory watcher's session to end too.
_SETTLE_SEC = 10.0

#: Every SSH session is one of its own, which asks nothing and forwards nothing, so that one
#: dropped connection takes one operation with it.
_SSH_SETTINGS = (
    "BatchMode=yes",
    "ControlPath=none",
    "ForwardAgent=no",
    "StrictHostKeyChecking=accept-new",
    "ServerAliveInterval=15",
    "ServerAliveCountMax=4",
    "ConnectTimeout=30",
    "LogLevel=ERROR",
)


def _options(*settings: str) -> list[str]:
    return [argument for setting in (*_SSH_SETTINGS, *settings) for argument in ("-o", setting)]


@dataclass(frozen=True)
class Machine:
    """SSH access to a Station as its administrator, with the user's own SSH configuration,
    known hosts and agent, and the key file the Run names."""

    host: str
    user: str
    port: int = 22
    identity_file: str | None = None
    sudo_password_file: str | None = None

    @classmethod
    def of(cls, config: StationProviderConfig) -> Machine:
        return cls(
            host=config.host,
            user=config.user,
            port=config.port,
            identity_file=config.identity_file,
            sudo_password_file=config.sudo_password_file,
        )

    @property
    def destination(self) -> str:
        """How handles name it: ``user@host:port``."""
        return f"{self.user}@{self.host}:{self.port}"

    def argv(self, remote: str) -> list[str]:
        """The command that runs ``remote`` there in a session of its own."""
        options = _options("ClearAllForwardings=yes", "ForwardX11=no")
        return ["ssh", "-T", *options, *self._key(), "-p", str(self.port), "-l", self.user,
                self.host, remote]  # fmt: skip

    def forward_argv(self, forwards: list[tuple[int, str, int]]) -> list[str]:
        """A session that runs nothing and forwards each Host loopback port of ``forwards`` to
        an address and port there, failing at once when it cannot."""
        listen = [
            argument
            for port, address, target in forwards
            for argument in ("-L", f"127.0.0.1:{port}:{address}:{target}")
        ]
        options = _options("ExitOnForwardFailure=yes", "ForwardX11=no")
        return ["ssh", "-T", "-N", *options, *self._key(), *listen, "-p", str(self.port),
                "-l", self.user, self.host]  # fmt: skip

    def _key(self) -> list[str]:
        return ["-i", self.identity_file, "-o", "IdentitiesOnly=yes"] if self.identity_file else []

    def as_root(self, command: str) -> str:
        """``command``, a shell command, as root: as it is for root, with ``sudo`` otherwise,
        which must not ask for a password unless the Run gives one."""
        if self.user == "root":
            return command
        prompt = "-S -p ''" if self.sudo_password_file else "-n"
        return f"sudo {prompt} -- sh -c {shlex.quote(command)}"

    def password_line(self) -> bytes:
        """What a session that runs as root reads first: the line ``sudo -S`` takes as the
        password, where the Run gives one; nothing where ``sudo`` asks none. sudo reads it a
        byte at a time, so the session's own input follows it untouched."""
        if not self.sudo_password_file:
            return b""
        return Path(self.sudo_password_file).read_bytes().splitlines()[0] + b"\n"

    async def session(self, remote: str, *, root: bool = False) -> asyncio.subprocess.Process:
        """A session running ``remote`` there, as root with ``root``, whose input stays open
        for as long as the caller holds it: sudo's password, where the Run gives one, is the
        first thing written to it."""
        process = await asyncio.create_subprocess_exec(
            *self.argv(self.as_root(remote) if root else remote),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        if root and (password := self.password_line()):
            assert process.stdin is not None
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                process.stdin.write(password)
                await process.stdin.drain()
        return process

    async def run(
        self,
        remote: str,
        *,
        root: bool = False,
        stdin: bytes | Path | None = None,
        timeout_sec: float = 300,
    ) -> tuple[int, str, str]:
        """Run ``remote`` there, as root with ``root``, with ``stdin`` (bytes or a file) as its
        input; its exit status and output."""
        if shutil.which("ssh") is None:
            raise ProviderStartError(
                "ssh is not installed; the station Provider reaches its machine with it"
            )
        command = self.as_root(remote) if root else remote
        password = self.password_line() if root else b""
        process = await asyncio.create_subprocess_exec(
            *self.argv(command),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert process.stdin is not None

        async def feed() -> None:
            assert process.stdin is not None
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                process.stdin.write(password)
                if isinstance(stdin, Path):
                    with stdin.open("rb") as source:
                        while block := source.read(1 << 20):
                            process.stdin.write(block)
                            await process.stdin.drain()
                elif stdin:
                    process.stdin.write(stdin)
                await process.stdin.drain()
                process.stdin.close()

        assert process.stdout is not None and process.stderr is not None
        # Read while it is fed: communicate() would close its input at once.
        reading = asyncio.gather(process.stdout.read(), process.stderr.read(), feed())
        try:
            stdout, stderr, _ = await asyncio.wait_for(reading, timeout_sec)
            await process.wait()
        except TimeoutError:
            raise ProviderStartError(
                f"{self.destination} did not finish {remote.split()[0]!r} within {timeout_sec:g}s"
            ) from None
        finally:
            if process.returncode is None:
                # Reaped even when cancelled, so no process outlives its event loop.
                await asyncio.shield(end(process))
        return (
            process.returncode if process.returncode is not None else -1,
            stdout.decode("utf-8", "replace"),
            stderr.decode("utf-8", "replace"),
        )


@dataclass(frozen=True)
class Facts:
    """What a probe found on the machine."""

    os: OperatingSystem
    arch: Arch
    cpus: int
    memory_mb: int
    free_mb: int
    """Free space where the Lanes' homes are."""
    missing: tuple[str, ...]
    """What the machine lacks that its Lanes need."""
    framework: str
    """The framework installed there, empty when none is: its identity, or on Linux the
    directories of its versions."""
    details: str = ""
    """What the machine says it runs, which the RunLock's observed image includes."""
    lanes: int | None = None
    """The most Lanes its system allows at once, where it limits them."""
    desktop_mb: int | None = None
    """What a Lane's desktop takes on this machine, as the most measured there; None until a
    Lane was measured."""
    name: str = ""
    """The name the machine gives itself, which its accounts are qualified by, on Windows."""


@dataclass(frozen=True)
class Lane:
    """One Lane as ``stationctl`` recorded it."""

    id: str
    user: str
    uid: int
    home: str
    display: int
    """Its X display, on Linux."""
    slice: str
    """Its cgroup slice, on Linux."""
    address: str
    """Its own loopback address, where its Gateway is."""
    kept: bool
    sid: str = ""
    """Its account's SID, on Windows."""
    port: int = 0
    """Where its guestd listens at ``address``, on Windows."""
    desktop_mb: int = 0
    """The desktop's cost admission held for it, which a system that limits no account's
    memory (macOS) holds the Lane to beside its Task's."""

    @classmethod
    def read(cls, record: dict[str, Any]) -> Lane:
        try:
            return cls(
                id=str(record["id"]),
                user=str(record["user"]),
                uid=int(record["uid"]),
                home=str(record["home"]),
                display=int(record.get("display", 0)),
                slice=str(record.get("slice", "")),
                address=str(record["address"]),
                kept=bool(record.get("kept")),
                sid=str(record.get("sid") or ""),
                port=int(record.get("port") or 0),
                desktop_mb=int(record.get("desktop_mb") or 0),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ProviderStartError(f"stationctl recorded a Lane without {error}") from error


@dataclass
class Opened:
    """What the Host holds of an open Lane: guestd's connections, the Gateway's tunnel and
    whatever watches the Lane, each closed with it."""

    client: GuestClient
    file_client: GuestClient
    tunnel: GatewayTunnel | None
    watcher: GuestEvents | None
    desktop: DesktopResolution | None
    free_mb: int
    home: str = ""
    """The agent's home, where the Lane's record could not know it yet."""
    variables: dict[str, str] = field(default_factory=dict)
    """What every command in the Lane gets beside guestd's own environment: the Lane's own
    facts where its guestd does not hold them."""
    sessions: list[Callable[[], Awaitable[None]]] = field(default_factory=list)
    """What else the Host holds open for the Lane, as its desktop's client, closed last."""

    async def close(self) -> None:
        for client in (self.client, self.file_client):
            with contextlib.suppress(Exception):
                await client.close()
        if self.tunnel is not None:
            with contextlib.suppress(Exception):
                await self.tunnel.close()
        if self.watcher is not None:
            with contextlib.suppress(Exception):
                await self.watcher.close()
        for close in reversed(self.sessions):
            with contextlib.suppress(Exception):
                await close()


class Backend(ABC):
    """What a Station of one operating system does its own way."""

    os: OperatingSystem
    root: str
    """Orbit's directory on the machine: the framework, its state and its Lanes'."""
    desktop_mb: int
    """What a Lane's desktop takes beside its Task's memory, as measured idle, which admission
    and the Lane's limit add to its Task's memory until a Lane was measured on the machine."""
    sudo: ClassVar[bool] = True
    """Whether its administrator runs root's commands through ``sudo``; an administrator of
    a system without it runs them as it is."""
    resolution: ClassVar[DesktopResolution | None] = None
    """The one desktop resolution its Lanes have, where the system gives them no other."""
    own_paths: ClassVar[bool] = False
    """Whether each Lane has the paths the engine names on every Sandbox of the system as its
    own, as a mount namespace gives them. Without, a Lane has a stage root of its own
    (``stage_root``), its verifications take turns in the machine's verifier directory
    (``verification_slot``), and a Task that shows its agent the stage that validates, at
    the system's one path, is refused."""

    @property
    @abstractmethod
    def home(self) -> str:
        """The directory of this engine's framework version below ``root``, which
        ``stationctl`` and guestd run from."""

    @property
    def git_bash(self) -> str | None:
        """The Git Bash its Lanes' CLIs launch through, where the framework brings its own."""
        return None

    def capacity(self, facts: Facts) -> int | None:
        """The most Lanes the machine's system allows at once, None where it sets no limit:
        the Lanes a Run opens at once are the fewer of this and ``sandbox.station.lanes``."""
        return facts.lanes

    def desktop_cost(self, facts: Facts) -> int:
        """What a Lane's desktop takes on the machine: as measured there, or the system's
        default until a Lane was."""
        return facts.desktop_mb or self.desktop_mb

    def stage_root(self, lane: Lane) -> str | None:
        """The Lane's own stage root, which only the framework may enter; None where the
        system's own is the Lane's (``own_paths``)."""
        return None

    @contextlib.asynccontextmanager
    async def verification_slot(self, machine: Machine, lane: Lane) -> AsyncIterator[None]:
        """The machine's one verification slot, held by an SSH session of its own while a
        verification of ``lane`` reads or writes the verifier directory, which the Lanes of a
        system without ``own_paths`` share; nothing where each has its own."""
        if self.own_paths:
            yield
            return
        process = await machine.session(self.stationctl("slot"), root=self.sudo)
        try:
            assert process.stdout is not None and process.stderr is not None
            # As long as the Lanes before it verify: the verification's own limit bounds it.
            line = await process.stdout.readline()
            if line.strip() != b"held":
                said = (await process.stderr.read()).decode(errors="replace").strip()
                raise ProviderStartError(
                    f"could not take the verification slot of {machine.destination} for Lane "
                    f"{lane.id}: {(line.decode(errors='replace') + said).strip()[-500:]}"
                )
            yield
        finally:
            await asyncio.shield(end(process))

    @abstractmethod
    async def probe(self, machine: Machine) -> Facts:
        """What the machine has, and lacks, for Lanes, as its administrator finds it."""

    @abstractmethod
    def framework(self, facts: Facts) -> tuple[str, Path]:
        """The framework's identity and the archive that installs it."""

    @abstractmethod
    async def install(self, machine: Machine, facts: Facts, token: str) -> list[str]:
        """Begin the Run ``token`` on this engine's framework, under the machine's lock:
        unpacked and set up first where the machine lacks it, the machine recorded at its
        first install. What beginning it did on the machine, such as Lanes of ended Runs
        removed."""

    def stationctl(self, *args: str) -> str:
        """The command that runs ``stationctl`` there with ``args``, to run as root, or as the
        administrator where the system has no ``sudo``."""
        python = f"{self.home}/python/bin/python3"
        return shlex.join([python, "-I", f"{self.home}/stationctl.py", *args])

    async def control(
        self, machine: Machine, *args: str, timeout_sec: float = 600
    ) -> tuple[int, dict[str, Any]]:
        """``stationctl`` there as root: its exit status and its answer."""
        code, stdout, stderr = await machine.run(
            self.stationctl(*args), root=self.sudo, timeout_sec=timeout_sec
        )
        parsed = answer_of(stdout)
        if parsed is None:
            raise ProviderStartError(
                f"stationctl {args[0]} on {machine.destination} did not answer "
                f"(exit {code}): {(stderr or stdout).strip()[-1000:]}"
            )
        return code, parsed

    async def hold(self, machine: Machine, token: str) -> asyncio.subprocess.Process:
        """The session that holds the Run's token on the machine for as long as it runs."""
        return await machine.session(self.stationctl("hold", "--run", token), root=self.sudo)

    async def uninstalled(self, machine: Machine) -> None:  # noqa: B027 - most have none
        """What is left of the framework once ``stationctl`` uninstalled it and ended, which a
        system that cannot remove a running program's own files leaves to the Host."""

    @abstractmethod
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
        """Connect to a Lane: guestd as its framework, the Gateway at the Lane's own address,
        and, with ``start_desktop``, the Lane's desktop opened at the request's resolution
        and drawn; without it, the desktop it already shows."""


def answer_of(stdout: str) -> dict[str, Any] | None:
    """What ``stationctl`` answered: the JSON of its output's last line."""
    lines = stdout.strip().splitlines()
    try:
        parsed = json.loads(lines[-1]) if lines else _NO_ANSWER
    except ValueError:
        parsed = _NO_ANSWER
    if parsed is _NO_ANSWER:
        return None
    return parsed if isinstance(parsed, dict) else {"value": parsed}


class Channel:
    """SSH sessions into the machine, for the Gateway's tunnel."""

    def __init__(self, machine: Machine) -> None:
        self._machine = machine

    async def argv(self, remote_command: str) -> list[str]:
        return self._machine.argv(f"cd / && exec {remote_command}")


class LaneMemory:
    """What a Lane's memory watcher counted, which guestd's sessions consult when their
    stream ends unasked: a process that ended for the Lane's memory may have been guestd."""

    def __init__(self, memory_mb: int) -> None:
        self.memory_mb = memory_mb
        self.watcher: GuestEvents | None = None

    async def close(self) -> None:
        if self.watcher is not None:
            await self.watcher.close()


class LaneSession(StdioTransport):
    """guestd over SSH as root: given the sudo password first, where the Run gives one, and
    whose stream ending unasked, once guestd has answered, says whether the Lane's memory
    ended a process first."""

    def __init__(self, argv: list[str], memory: LaneMemory, preamble: bytes = b"") -> None:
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
                f"the Lane was lost after its memory ended a process (its Task declares "
                f"{self._memory.memory_mb} MiB): {evidence} ({error})"
            )
            explained.__cause__ = error
        self._explained = explained
        return explained
