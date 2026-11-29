"""Running a Host program to completion from asyncio, and ending one that holds a session."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Mapping
from pathlib import Path

from orbit.core.errors import ProviderStartError

__all__ = ["end", "run", "tail"]

#: How long a session's program has to exit once its input ends, before it is killed.
END_TIMEOUT_SEC = 5

#: How many of a logged program's last lines, blank ones aside, its result or timeout quotes.
LOG_TAIL_LINES = 20


async def run(
    *argv: str,
    timeout: float,
    stdin: bytes | None = None,
    env: Mapping[str, str] | None = None,
    log: Path | None = None,
) -> tuple[int, str, str]:
    """Run ``argv``; its exit code, and its stdout and stderr decoded as UTF-8.

    A program still running when ``timeout`` expires, or when the caller is cancelled, is
    killed and reaped, so neither leaves it behind. A timeout raises
    :class:`ProviderStartError`: a Host command that hangs is the environment's failure,
    which an episode must not record as its phase timing out.

    With ``log``, the program writes its stdout and stderr to that file as it runs, so what
    one that fails or times out printed is kept; the stdout returned is then empty, and the
    stderr returned, or the timeout's error, names the file and ends with its last lines.
    """
    with open(log, "wb") if log is not None else contextlib.nullcontext() as output:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL if stdin is None else asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE if output is None else output,
            stderr=asyncio.subprocess.PIPE if output is None else asyncio.subprocess.STDOUT,
            env=None if env is None else dict(env),
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(stdin), timeout)
        except (TimeoutError, asyncio.CancelledError) as error:
            if process.returncode is None:
                process.kill()
            await process.wait()
            if isinstance(error, TimeoutError):
                raise ProviderStartError(
                    f"{' '.join(argv[:3])} timed out after {timeout:g}s"
                    + (f"; {tail(log)}" if log is not None else "")
                ) from None
            raise
    if log is not None:
        return process.returncode or 0, "", tail(log)
    return (
        process.returncode or 0,
        stdout.decode("utf-8", "replace"),
        stderr.decode("utf-8", "replace"),
    )


def tail(log: Path) -> str:
    """Where a program's output is, and its last lines, as an error that names it quotes."""
    printed = log.read_bytes().decode("utf-8", "replace").splitlines()
    lines = [line for line in printed if line.strip()][-LOG_TAIL_LINES:]
    if not lines:
        return f"it printed nothing to {log}"
    return "\n".join([f"its output is in {log} and ends:", *lines])


async def end(process: asyncio.subprocess.Process) -> None:
    """End the session ``process`` holds into a Sandbox as a command ends: close its input,
    which ends the guest's end of it once that reads it, and kill the process only if it is
    still running ``END_TIMEOUT_SEC`` later, or once the caller is cancelled.

    A session killed first may leave its far end unaware it ended: on Slurm the step takes
    Podman's monitor of its ``podman exec`` with it, and Podman, never told the session
    ended, then fails to stop the container for a save (the cluster Provider's AGENTS.md).
    Nothing waits for a killed process: one whose output nobody reads any more would keep
    that wait from ever returning.
    """
    if process.returncode is not None:
        return
    if process.stdin is not None:
        with contextlib.suppress(OSError):
            process.stdin.close()
    try:
        await asyncio.wait_for(process.wait(), END_TIMEOUT_SEC)
    except TimeoutError:
        _kill(process)
    except BaseException:
        _kill(process)
        raise


def _kill(process: asyncio.subprocess.Process) -> None:
    # It may have exited while its output, which nobody reads, held the wait.
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
