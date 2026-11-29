"""The IAP tunnel through which the Host reaches a port of a GCE sandbox, such as guestd's.

``gcloud compute start-iap-tunnel`` listens on a local port and carries each connection to
it over a WebSocket to Google's Identity-Aware Proxy, which connects to the instance from
35.235.240.0/20, so the instance needs no external address. One gcloud process serves one
sandbox's port, supervised here: started again when it dies while in use, and ended with
its process group.

gcloud runs on Orbit's own interpreter, whose NumPy it masks WebSocket frames with, which
makes uploads several times as fast (``AGENTS.md``, "gcloud's interpreter and NumPy").

gcloud tests the tunnel before it listens, so its port accepting means the instance's port
answered. Right after an instance is created, IAP may not know it yet (close code 4047,
"Failed to lookup instance"), and until the instance's service listens IAP cannot connect
to it (4003); gcloud then exits, and is started again for a bounded time.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import socket
import sys
from collections import deque

from orbit.core.errors import ConfigError, ProviderStartError
from orbit.run.providers.gce.api import GCLOUD, stderr_tail

__all__ = ["IapTunnel", "gcloud_environment"]

#: IAP's WebSocket close codes after which gcloud is started again: the instance is not
#: known to IAP yet, or nothing listens on its port yet.
_RETRIED_CLOSE_CODES = ("4003", "4047")
_PROBE_INTERVAL_SEC = 0.2
#: The first wait before gcloud is started again; each later one doubles, up to 10 s.
_BACKOFF_SEC = 1.0
#: How long a gcloud process asked to end has before it is killed.
_END_GRACE_SEC = 5.0
_STDERR_LINES = 20


def gcloud_environment() -> dict[str, str]:
    """The Host's environment with gcloud on this interpreter, its site packages included,
    so that it finds the NumPy Orbit depends on."""
    return {
        **os.environ,
        "CLOUDSDK_PYTHON": sys.executable,
        "CLOUDSDK_PYTHON_SITEPACKAGES": "1",
    }


class IapTunnel:
    """``port`` of ``instance`` on a free local port of the Host's loopback."""

    def __init__(
        self,
        *,
        project: str,
        zone: str,
        instance: str,
        port: int,
        ready_timeout_sec: float,
    ) -> None:
        self.project = project
        self.zone = zone
        self.instance = instance
        self.port = port
        self.ready_timeout_sec = ready_timeout_sec
        """How long opening it, or starting it again, may try before it fails."""
        self._local_port: int | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._stderr: deque[str] = deque(maxlen=_STDERR_LINES)
        self._reader: asyncio.Task[None] | None = None
        self._supervisor: asyncio.Task[None] | None = None
        self._closing = False

    @property
    def local_port(self) -> int:
        """The Host's port, on 127.0.0.1, that reaches ``port`` of the instance."""
        if self._local_port is None:
            raise ProviderStartError(f"the IAP tunnel to {self._target} is not open")
        return self._local_port

    @property
    def _target(self) -> str:
        return f"{self.instance}:{self.port}"

    async def open(self) -> int:
        """Start gcloud and wait until its local port accepts; returns that port."""
        if self._process is not None:
            return self.local_port
        self._closing = False
        self._local_port = port = _free_port()
        try:
            await self._start()
        except BaseException:
            self._local_port = None
            raise
        self._supervisor = asyncio.create_task(self._supervise())
        return port

    async def close(self) -> None:
        """End gcloud and its process group. Idempotent."""
        self._closing = True
        if self._supervisor is not None:
            self._supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._supervisor
            self._supervisor = None
        if self._process is not None:
            await _end(self._process)
            await self._last_words()
            self._process = None
        self._local_port = None

    async def _start(self) -> None:
        """Start gcloud until its port accepts, again after each exit IAP's close codes say
        came too early, until ``ready_timeout_sec`` has passed."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.ready_timeout_sec
        said = ""
        attempt = 0
        while True:
            process = await self._spawn()
            try:
                accepted = await self._accepting(process, deadline)
            except BaseException:
                await _end(process)
                raise
            if accepted:
                self._process = process
                return
            await _end(process)
            # One ended for the deadline may have said nothing yet; the one before said why.
            said = await self._last_words() or said
            if loop.time() < deadline and not _too_early(said):
                raise self._failure(said)
            await asyncio.sleep(min(_BACKOFF_SEC * 2.0**attempt, 10.0, deadline - loop.time()))
            attempt += 1
            if loop.time() >= deadline:
                raise self._failure(said, f" within {self.ready_timeout_sec:g}s")

    def _failure(self, said: str, within: str = "") -> ProviderStartError:
        return ProviderStartError(
            f"the IAP tunnel to {self._target} in {self.zone} did not open{within}: "
            f"{stderr_tail(said) or 'gcloud said nothing'}"
        )

    async def _spawn(self) -> asyncio.subprocess.Process:
        self._stderr.clear()
        try:
            process = await asyncio.create_subprocess_exec(
                GCLOUD,
                "compute",
                "start-iap-tunnel",
                self.instance,
                str(self.port),
                f"--local-host-port=127.0.0.1:{self._local_port}",
                f"--zone={self.zone}",
                f"--project={self.project}",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                env=gcloud_environment(),
                start_new_session=True,
            )
        except FileNotFoundError:
            raise ConfigError(
                "the GCE Provider reaches its sandboxes through gcloud's IAP tunnels, and "
                "gcloud is not installed; install the Google Cloud CLI"
            ) from None
        assert process.stderr is not None
        self._reader = asyncio.create_task(_read_lines(process.stderr, self._stderr))
        return process

    async def _accepting(self, process: asyncio.subprocess.Process, deadline: float) -> bool:
        """Whether the local port accepted while ``process`` ran, before ``deadline``."""
        loop = asyncio.get_running_loop()
        assert self._local_port is not None
        while process.returncode is None and loop.time() < deadline:
            try:
                _, writer = await asyncio.wait_for(
                    asyncio.open_connection("127.0.0.1", self._local_port), timeout=5
                )
            except (OSError, TimeoutError):
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(process.wait(), _PROBE_INTERVAL_SEC)
                continue
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
            return process.returncode is None
        return False

    async def _last_words(self) -> str:
        """What gcloud wrote to its error output, once it ended that or soon."""
        if self._reader is not None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(self._reader), _END_GRACE_SEC)
        return "\n".join(self._stderr)

    async def _supervise(self) -> None:
        """Start gcloud again whenever it dies while the tunnel is open."""
        logger = logging.getLogger("orbit.execution")
        while not self._closing and self._process is not None:
            await self._process.wait()
            if self._closing:
                return
            logger.warning(
                "the IAP tunnel to %s exited (%s); starting it again: %s",
                self._target,
                self._process.returncode,
                stderr_tail(await self._last_words()) or "gcloud said nothing",
            )
            try:
                await self._start()
            except Exception as error:  # nobody awaits it but close()
                logger.warning("the IAP tunnel to %s stays closed: %s", self._target, error)
                return


def _too_early(said: str) -> bool:
    """Whether gcloud gave up on a close code IAP answers while the instance is not ready."""
    return any(f"[{code}" in said for code in _RETRIED_CLOSE_CODES)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


async def _read_lines(stream: asyncio.StreamReader, lines: deque[str]) -> None:
    while line := await stream.readline():
        lines.append(line.decode("utf-8", "replace").rstrip())


async def _end(process: asyncio.subprocess.Process) -> None:
    """Ask gcloud's process group to end, what is left of it once gcloud itself exited
    included, and kill the group if gcloud has not ended within ``_END_GRACE_SEC``."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(process.wait(), _END_GRACE_SEC)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()
