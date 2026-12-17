"""Guest sessions and a host-initiated gateway tunnel for remote sandboxes, and the probe of
whether such a sandbox's network reaches the internet (``handshakes``), which a Provider that
seals it outside the sandbox waits on."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Protocol
from urllib.parse import SplitResult, urlsplit

from orbit.core.errors import ProviderCapabilityError, ProviderStartError
from orbit.core.sandbox import (
    SANDBOX_GATEWAY_PORT,
    ExecOutputSink,
    ExecResult,
    Identity,
    Sandbox,
    SandboxFile,
    SandboxRequest,
)
from orbit.core.taskspec import OperatingSystem
from orbit.run import guestd
from orbit.run.guestd.tunnel import Mux
from orbit.run.process import end
from orbit.run.providers import relay
from orbit.run.transport import GuestClient, TcpTransport

PROXY_PORT = SANDBOX_GATEWAY_PORT + 1
#: How long a tunnel's guestd connection may take to answer, its first request included.
_GUESTD_TIMEOUT_SEC = 30
#: A public TLS endpoint that tells an open network from a closed one, as (address, name):
#: an address, so that telling needs no name resolution, and a name it serves.
EGRESS_PROBE = ("1.1.1.1:443", "one.one.one.one")

#: How many of a number of TLS handshakes with ``host:port``, naming ``name``, made at once
#: from the sandbox, complete. A bare TCP connect cannot tell: under Daytona's
#: ``networkBlockAll`` the platform accepts connections to ports 80 and 443 and passes
#: nothing on. Several at once, each a connection of its own, tell a network that lets some
#: connections through and not others, as GCE's does while an opening takes effect.
_HANDSHAKE = r"""
import concurrent.futures, socket, ssl, sys
host, _, port = sys.argv[1].rpartition(":")
name, timeout, attempts = sys.argv[2], float(sys.argv[3]), int(sys.argv[4])
context = ssl.create_default_context()
context.check_hostname = False
context.verify_mode = ssl.CERT_NONE


def once(_):
    try:
        with socket.create_connection((host, int(port)), timeout=timeout) as raw:
            with context.wrap_socket(raw, server_hostname=name):
                return True
    except OSError:
        return False


with concurrent.futures.ThreadPoolExecutor(attempts) as pool:
    print(sum(pool.map(once, range(attempts))))
"""


class CommandChannel(Protocol):
    """Runs a command in the sandbox as a session whose input and output the Host holds,
    such as an SSH session."""

    async def argv(self, remote_command: str) -> list[str]: ...


@dataclass(frozen=True)
class GuestdEndpoint:
    """Where the Host reaches a sandbox's guestd over TCP, such as a forwarded port, and the
    sandbox's framework token every connection there presents; ``bind`` is the loopback
    address the tunnel listens on there, a Sandbox's own where several share a machine."""

    host: str
    port: int
    token: str
    bind: str | None = None


@dataclass
class _Pipe:
    """One connection that carries the tunnel into the sandbox: an SSH session's ``process``
    running ``tunnel.py``, or, without one, a guestd connection given to the tunnel."""

    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    process: asyncio.subprocess.Process | None = None

    async def end(self) -> None:
        """Close the Host's side; the sandbox's end exits once it reads that."""
        if self.process is not None:
            await end(self.process)
            return
        self.writer.close()
        with contextlib.suppress(OSError):
            await self.writer.wait_closed()

    async def said(self) -> str:
        """What the sandbox's end wrote of itself once it ended: an SSH session's stderr."""
        if self.process is None or self.process.stderr is None:
            return ""
        return (await self.process.stderr.read()).decode("utf-8", "replace").strip()


class GatewayTunnel:
    """The Host end of the stream tunnel. Its pipe into the sandbox is an SSH session that
    runs ``tunnel.py`` (a ``CommandChannel``), by the command ``relay`` makes of the ports to
    listen on, or a guestd connection of its own (a ``GuestdEndpoint``); it opens a new one
    when the pipe drops."""

    def __init__(
        self,
        channel: CommandChannel | GuestdEndpoint,
        *,
        listeners: list[tuple[int, int]],
        targets: list[tuple[str, int]],
        relay: Callable[[list[tuple[int, int]]], str] | None = None,
        preamble: bytes = b"",
    ) -> None:
        self._channel = channel
        #: What a pipe's session reads first, such as the password ``sudo`` asks for.
        self._preamble = preamble
        self._listeners = listeners
        self._targets = targets
        self._relay = relay or _relay_command
        self._closing = False
        self._first: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._pipe: _Pipe | None = None
        self._task: asyncio.Task[None] | None = None

    async def start(self, timeout_sec: float = 120) -> None:
        self._task = asyncio.ensure_future(self._supervise())
        try:
            await asyncio.wait_for(asyncio.shield(self._first), timeout_sec)
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        self._closing = True
        if self._first.done() and not self._first.cancelled():
            self._first.exception()  # mark retrieved
        try:
            if self._pipe is not None:
                await self._pipe.end()
        finally:
            if self._task is not None:
                self._task.cancel()
                await asyncio.gather(self._task, return_exceptions=True)

    async def _dial(self, index: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        host, port = self._targets[index]
        return await asyncio.open_connection(host, port)

    async def _open(self) -> _Pipe:
        """A new pipe whose sandbox end listens for the tunnel's ports."""
        if isinstance(self._channel, GuestdEndpoint):
            return await _guestd_pipe(self._channel, self._listeners)
        process = await asyncio.create_subprocess_exec(
            *await self._channel.argv(self._relay(self._listeners)),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert process.stdin is not None and process.stdout is not None
        if self._preamble:
            process.stdin.write(self._preamble)
        return _Pipe(process.stdout, process.stdin, process)

    async def _supervise(self) -> None:
        failures = 0
        detail = ""
        while not self._closing:
            ready = False
            try:
                pipe = self._pipe = await self._open()
                mux = Mux(pipe.reader, pipe.writer, dial=self._dial)
                running = asyncio.ensure_future(mux.run())
                try:
                    waiting = asyncio.ensure_future(mux.ready.wait())
                    await asyncio.wait(
                        {waiting, running}, timeout=60, return_when=asyncio.FIRST_COMPLETED
                    )
                    waiting.cancel()
                    ready = mux.ready.is_set()
                    if ready:
                        failures = 0
                        if not self._first.done():
                            self._first.set_result(None)
                        await running
                finally:
                    running.cancel()
                    await pipe.end()
                    detail = await pipe.said()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                detail = f"{type(exc).__name__}: {exc}"
            if self._closing:
                return
            if not ready:
                failures += 1
                if failures >= 3:
                    if not self._first.done():
                        self._first.set_exception(
                            ProviderStartError(f"the sandbox tunnel did not start: {detail[-500:]}")
                        )
                    return
            await asyncio.sleep(min(2**failures, 15))


def _relay_command(listeners: list[tuple[int, int]]) -> str:
    """How an SSH session runs the sandbox's end of the tunnel in a Linux sandbox."""
    return "cd / && exec {} -I {} {}".format(
        guestd.PYTHON["linux"],
        "/opt/orbit/guestd/tunnel.py",
        " ".join(f"--listen {port}:{target}" for port, target in listeners),
    )


async def _guestd_pipe(endpoint: GuestdEndpoint, listeners: list[tuple[int, int]]) -> _Pipe:
    """A guestd connection of the tunnel's own, which its ``tunnel`` operation has made the
    sandbox's end of the pipe; it answers once it listens on every port."""
    transport = TcpTransport(endpoint.host, endpoint.port, token=endpoint.token)
    try:
        await transport.start(timeout_sec=_GUESTD_TIMEOUT_SEC)
        await GuestClient(transport).call(
            "tunnel",
            {
                "listen": [[port, target] for port, target in listeners],
                **({"bind": endpoint.bind} if endpoint.bind else {}),
            },
            timeout_sec=_GUESTD_TIMEOUT_SEC,
        )
        reader, writer = transport.detach()
    except BaseException:
        await transport.close()
        raise
    return _Pipe(reader, writer)


def tunnel_plan(
    request: SandboxRequest,
) -> tuple[str | None, list[tuple[int, int]], list[tuple[str, int]]]:
    """What the tunnel carries onto the sandbox's loopback: the Gateway at its fixed port and,
    under a proxied policy, the Host's egress proxy at ``PROXY_PORT``.

    Returns the Gateway's URL there, the ports to listen on with the index of the Host
    address behind each, and those addresses.
    """
    listeners: list[tuple[int, int]] = []
    targets: list[tuple[str, int]] = []
    local_gateway = None
    if request.gateway_url:
        parts = _tunneled(request.gateway_url)
        local_gateway = parts._replace(netloc=f"127.0.0.1:{SANDBOX_GATEWAY_PORT}").geturl()
        listeners.append((SANDBOX_GATEWAY_PORT, len(targets)))
        targets.append((_host_end(parts), parts.port or 0))
    if request.network.proxied and request.proxy_url:
        parts = _tunneled(request.proxy_url)
        listeners.append((PROXY_PORT, len(targets)))
        targets.append((_host_end(parts), parts.port or 0))
    return local_gateway, listeners, targets


def _tunneled(url: str) -> SplitResult:
    parts = urlsplit(url)
    if parts.port is None:
        raise ProviderCapabilityError(f"{url!r} has no explicit port to tunnel")
    return parts


def _host_end(parts: SplitResult) -> str:
    """Where the Host dials a service that listens on every interface."""
    host = parts.hostname or "127.0.0.1"
    return "127.0.0.1" if host in {"0.0.0.0", "::"} else host


class TunneledSandbox(Sandbox):
    """Guestd serves commands and files on independent connections."""

    _client: GuestClient
    _file_client: GuestClient
    _local_gateway: str | None
    _sealed: bool
    _relay: str | None
    #: The other nodes of a Sandbox that spans several, which no proxy stands between.
    _peers: tuple[str, ...] = ()
    #: What every command gets, below the proxy's variables and the caller's: a Sandbox's
    #: own facts that no snapshot of it may keep, as a commit keeps the container's.
    _variables: Mapping[str, str] = MappingProxyType({})

    def _as(self, identity: Identity) -> str | None:
        return self.agent_user if identity is Identity.AGENT else None

    @property
    def gateway_url(self) -> str | None:
        """The Gateway on the sandbox's own loopback, where the tunnel delivers it."""
        return self._local_gateway

    async def exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: float | None = None,
        identity: Identity = Identity.FRAMEWORK,
        output_sink: ExecOutputSink | None = None,
    ) -> ExecResult:
        if self._variables or (self._sealed and self._relay):
            proxied = (
                relay.variables(self._relay, "127.0.0.1", self._peers)
                if (self._sealed and self._relay)
                else {}
            )
            env = {**self._variables, **proxied, **(env or {})}
        loop = asyncio.get_running_loop()
        started = loop.time()
        exit_code, stdout, stderr, timed_out = await self._client.exec(
            argv,
            cwd=cwd,
            env=env,
            timeout_sec=timeout_sec,
            run_as=self._as(identity),
            output_sink=output_sink,
        )
        return ExecResult(
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            duration_ms=int((loop.time() - started) * 1000),
            timed_out=timed_out,
        )

    async def write_file(
        self, path: PurePosixPath | str, data: bytes, *, identity: Identity = Identity.FRAMEWORK
    ) -> None:
        await self._client.write_file(str(path), data, run_as=self._as(identity))

    async def upload_file(
        self, source: str, target: PurePosixPath | str, *, identity: Identity = Identity.FRAMEWORK
    ) -> None:
        await self._client.upload_file(source, str(target), run_as=self._as(identity))

    # File reads have their own guestd session, so they proceed while a command runs.

    async def read_file(
        self, path: PurePosixPath | str, *, offset: int = 0, length: int | None = None
    ) -> bytes:
        return await self._file_client.read_file(str(path), offset=offset, length=length)

    async def list_files(self, path: str) -> tuple[SandboxFile, ...]:
        return await self._file_client.list_files(path)

    async def file_digest(self, path: str, *, length: int) -> str:
        return await self._file_client.file_digest(path, length=length)

    async def upload_dir(
        self, source: str, target: PurePosixPath | str, *, identity: Identity = Identity.FRAMEWORK
    ) -> None:
        await self._client.upload_dir(source, str(target), run_as=self._as(identity))

    async def screenshot(self) -> bytes:
        return await self._client.screenshot()

    async def inject_input(self, actions: Sequence[object]) -> int:
        # Accept either raw dicts or DesktopAction models, so callers need no adapter.
        payload = [
            action if isinstance(action, dict) else action.model_dump(mode="json")  # type: ignore[union-attr]
            for action in actions
        ]
        return await self._client.inject_input(payload)


async def handshakes(
    client: GuestClient,
    operating_system: OperatingSystem = OperatingSystem.LINUX,
    *,
    attempts: int = 1,
) -> int:
    """How many of ``attempts`` TLS handshakes with a public host, made at once on the
    framework's Python, complete: how open the sandbox's network is to the internet."""
    address, name = EGRESS_PROBE
    _, stdout, _, _ = await client.exec(
        [
            guestd.PYTHON[operating_system.value],
            "-I",
            "-c",
            _HANDSHAKE,
            address,
            name,
            "3",
            str(attempts),
        ],
        timeout_sec=30,
    )
    try:
        return int(stdout.strip())
    except ValueError:
        return 0
