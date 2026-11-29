"""What QEMU and Firecracker share: each boots its guest in a runner container.

The runner publishes guestd's port on the Host's loopback, behind a token the Provider
issues and keeps beside the guest's disk for whoever reattaches. The guest reaches the
Host at ``HOST_IP``, the runner's address on the guest's network, where the runner
forwards the Gateway and the proxy. The runner's log is the guest's serial console, where
a Linux guest's kernel writes each process its OOM killer ends. A cloud VM's Provider
connects to guestd the same way through a port it forwards itself, and reads its console
from the cloud.
"""

from __future__ import annotations

import os
import re
import secrets
import socket
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import urlsplit

from orbit.core.errors import (
    GuestUnreachableError,
    MemoryExhaustedError,
    ProviderCapabilityError,
    ProviderStartError,
)
from orbit.run import guestd
from orbit.run.process import run
from orbit.run.transport import GuestClient, TcpTransport

__all__ = [
    "GUEST_TOKEN_FILE",
    "HOST_IP",
    "Console",
    "connect_guest",
    "free_port",
    "issue_guest_token",
    "read_guest_token",
    "url_port",
]

#: The Host's address on the guest's network, which the runner owns.
HOST_IP = guestd.HOST_ADDRESS
#: The sandbox's guest-service token, kept beside its disk for reattachment.
GUEST_TOKEN_FILE = "guestd-token"


def issue_guest_token(storage: Path) -> str:
    """A fresh token the booted guest's first connection claims; readable only by this account."""
    token = secrets.token_urlsafe(32)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(storage / GUEST_TOKEN_FILE, flags, 0o600), "w") as handle:
        handle.write(token)
    return token


def read_guest_token(storage: Path) -> str:
    try:
        return (storage / GUEST_TOKEN_FILE).read_text().strip()
    except FileNotFoundError as exc:
        raise ProviderCapabilityError(
            f"retained sandbox {storage} has no guest service token"
        ) from exc


#: What a Linux kernel writes to its console when its OOM killer ends a process, for the
#: machine's memory, which in a VM is the Task's, or for a cgroup's limit in it, and when it
#: has none left to end.
_OOM_KILL = re.compile(
    r"(?:Memory cgroup o|O)ut of memory[^:]*: Killed process \d+ \([^)]*\)"
    r"|System is deadlocked on memory"
)


class Console:
    """A Linux guest's serial console since it booted, as ``read`` gives it: a runner's log
    (:meth:`of_runner`), or what a cloud keeps of the VM's serial port. ``read`` gives None
    when the console cannot be read."""

    def __init__(self, read: Callable[[], Awaitable[str | None]], memory_mb: int) -> None:
        self._read = read
        #: The memory its Task declares.
        self.memory_mb = memory_mb

    @classmethod
    def of_runner(cls, container: str, memory_mb: int) -> Console:
        """The log of the runner ``container``, which is its guest's serial console."""

        async def read() -> str | None:
            code, stdout, stderr = await run("docker", "logs", container, timeout=60)
            return stdout + stderr if code == 0 else None

        return cls(read, memory_mb)

    async def oom_killed(self) -> str | None:
        """What the guest's kernel said of the OOM kills it made, or None."""
        text = await self._read()
        if text is None:
            return None
        found = [match.group(0) for line in text.splitlines() if (match := _OOM_KILL.search(line))]
        if not found:
            return None
        return (
            f"its console shows {len(found)} messages of its kernel's OOM killer, the last "
            f"{found[-1]!r}"
        )


class _RunnerTransport(TcpTransport):
    """guestd through the runner's port, whose loss the guest's console may explain."""

    def __init__(self, port: int, token: str, console: Console | None) -> None:
        super().__init__("127.0.0.1", port, token=token)
        self._console = console
        self._answered = False
        self._closing = False
        #: What the end of its connection was found to mean, which a later call raises too.
        self._explained: GuestUnreachableError | None = None

    async def recv(self) -> str:
        line = await super().recv()
        self._answered = True
        return line

    async def close(self) -> None:
        # Orbit closes a connection before it destroys, keeps or snapshots the Sandbox; one
        # that never answered is still connecting.
        self._closing = self._answered
        await super().close()

    async def explain(self, error: GuestUnreachableError) -> GuestUnreachableError:
        if self._console is None or self._closing or not self._answered:
            return error
        if self._explained is None:
            self._explained = error
            try:
                evidence = await self._console.oom_killed()
            except ProviderStartError:
                evidence = None  # the runner's log did not answer either
            if evidence is not None:
                self._explained = MemoryExhaustedError(
                    f"guestd in the VM was lost after an OOM kill in it (its Task declares "
                    f"{self._console.memory_mb} MiB): {evidence} ({error})"
                )
                self._explained.__cause__ = error
        return self._explained


async def connect_guest(
    port: int,
    token: str,
    *,
    timeout_sec: float,
    interval_sec: float = 1.0,
    console: Console | None = None,
) -> GuestClient:
    """guestd at the runner's published ``port``, once the guest has booted and answers; a
    lost connection is explained by ``console``, if any."""
    transport = _RunnerTransport(port, token, console)
    client = GuestClient(transport)
    try:
        await transport.start(timeout_sec=timeout_sec, interval_sec=interval_sec)
    except BaseException:
        await client.close()
        raise
    return client


def free_port() -> int:
    """Ask the OS for a port, then hand it to the runner.

    There is a race between closing this socket and the runner binding it, which is why
    the port is ephemeral per episode rather than fixed: a collision costs one retry of
    one episode instead of making concurrent runs impossible.
    """
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def url_port(url: str | None) -> str:
    """The port a URL names, or empty when a run has no such service."""
    port = urlsplit(url).port if url else None
    return str(port) if port else ""
