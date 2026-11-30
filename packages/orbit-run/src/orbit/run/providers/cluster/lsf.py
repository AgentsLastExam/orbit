"""Spectrum LSF's jobs: ``bsub`` submits them, ``bjobs`` watches them and finds one by its
name, and ``bkill`` ends it (:mod:`delegated` holds what LSF shares with PBS)."""

from __future__ import annotations

import asyncio
import contextlib
import getpass
import json
import os
import re
import shutil
import socket
import sys
from collections import Counter
from pathlib import Path

from orbit.core.config import ClusterPartition, LSFProviderConfig, LSFQueue
from orbit.core.errors import ProviderStartError
from orbit.run.providers.cluster.delegated import (
    DelegatedAllocation,
    DelegatedJob,
    Status,
    command,
    granted,
)
from orbit.run.providers.cluster.delegated_worker import local_node
from orbit.run.providers.cluster.job import (
    CLOSE_TIMEOUT_SEC,
    READY_TIMEOUT_SEC,
    CurrentAllocation,
    cache,
    read,
    tail,
    unset_credentials,
    without_credentials,
    write,
)

#: What bjobs and bkill say of a job they no longer know.
MISSING = re.compile(r"job <[^>]+> is (?:not found|already finished)", re.I)
NO_JOBS = re.compile(r"no (?:unfinished |matching |unfinished and finished )?job(?:s)? found", re.I)


def status(job: str, listing: str) -> Status:
    """Job ``job``'s status in what ``bjobs -json`` listed of it."""
    try:
        (record,) = json.loads(listing)["RECORDS"]
        if MISSING.search(str(record.get("ERROR", ""))):
            return Status()
        if str(record["JOBID"]) != job:
            raise ValueError
        state = record["STAT"]
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ProviderStartError(f"bjobs returned no valid record for job {job}") from exc
    if state in {"DONE", "EXIT"}:
        reason = str(record.get("EXIT_REASON", ""))
        for word, outcome in (
            ("TERM_RUNLIMIT", "TIMEOUT"),
            ("TERM_PREEMPT", "PREEMPTED"),
            ("TERM_MEMLIMIT", "OUT_OF_MEMORY"),
            ("TERM_OWNER", "CANCELLED"),
            ("TERM_ADMIN", "CANCELLED"),
        ):
            if word in reason:
                return Status(ended=outcome)
        return Status(ended="COMPLETED" if state == "DONE" else "FAILED")
    active = {
        "PEND": "PENDING",
        "PSUSP": "PENDING",
        "WAIT": "PENDING",
        "PROV": "CONFIGURING",
        "RUN": "RUNNING",
        "USUSP": "RUNNING",
        "SSUSP": "RUNNING",
    }.get(state)
    if not active:
        raise ProviderStartError(f"bjobs returned state {state!r} for job {job}")
    return Status(active, reason=str(record.get("PEND_REASON") or state))


class LSFJob(DelegatedJob):
    spans_nodes = True
    partition: LSFQueue
    COMMANDS = ("bsub", "bjobs", "bqueues", "bkill")
    JOB_VARIABLE = "LSB_JOBID"

    @staticmethod
    def queue_command(queue: str) -> tuple[str, ...]:
        return ("bqueues", "-w", queue)

    def submission(
        self, *, cpus: int, memory_mb: int, gpus: int, minutes: int, log: str, nodes: int = 1
    ) -> list[str]:
        # LSF otherwise sends the entire Host environment.
        span = "hosts=1" if nodes == 1 else f"ptile={cpus}"
        argv = [
            "bsub",
            "-env",
            "none",
            "-rn",
            "-q",
            self.partition.name,
            "-J",
            self.name,
            "-o",
            log,
            "-n",
            str(cpus * nodes),
            "-W",
            f"{minutes // 60}:{minutes % 60:02d}",
            "-M",
            f"{memory_mb}M",
            "-R",
            f"span[{span}] rusage[mem={memory_mb}MB/host]",
        ]
        if gpus:
            unit = "/host" if nodes > 1 else ""
            argv.extend(("-gpu", f"num={gpus}{unit}:mode=shared:j_exclusive=yes"))
        if self.config.account:
            argv.extend(("-P", self.config.account))
        return argv

    def submitted(self, out: str) -> str | None:
        match = re.search(r"^Job <([0-9]+)>", out, re.M)
        return match[1] if match else None

    async def find(self) -> str:
        out = await command(
            "bjobs",
            "-u",
            getpass.getuser(),
            "-J",
            self.name,
            "-noheader",
            "-o",
            "jobid",
            absent=NO_JOBS,
        )
        if out and not re.fullmatch(r"[0-9]+", out):
            raise ProviderStartError(f"cannot recover a unique job ID for {self.name}: {out!r}")
        return out

    async def status(self, *, history: bool) -> Status:
        listing = await command(
            "bjobs",
            "-a",
            "-o",
            "jobid stat exit_reason pend_reason",
            "-json",
            self.id,
            absent=MISSING,
        )
        return status(self.id, listing) if listing else Status()

    async def cancel(self) -> None:
        await command("bkill", self.id, absent=MISSING)


def host_slots() -> dict[str, int]:
    """Hosts in execution order and their slots, as sbatchd reports them to the job."""
    name = "LSB_MCPU_HOSTS"
    if name in os.environ:
        words = os.environ[name].split()
        if not words or len(words) % 2:
            raise ProviderStartError(f"invalid {name}: expected pairs of hosts and slot counts")
        slots = {}
        for host, count in zip(words[::2], words[1::2], strict=True):
            if host in slots or not count.isascii() or not count.isdecimal() or int(count) < 1:
                raise ProviderStartError(f"invalid {name} entry: {host!r} {count!r}")
            slots[host] = int(count)
    elif "LSB_HOSTS" in os.environ:
        name = "LSB_HOSTS"
        slots = dict(Counter(os.environ[name].split()))
        if not slots:
            raise ProviderStartError("empty LSB_HOSTS in this LSF job")
    else:
        return {}
    seen = set()
    for host in slots:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", host) or host.lower() in seen:
            raise ProviderStartError(f"invalid or duplicate host {host!r} in {name}")
        seen.add(host.lower())
    return slots


class LSFAllocation(DelegatedAllocation):
    JOB_VARIABLE = "LSB_JOBID"
    QUEUE_VARIABLE = "LSB_QUEUE"

    def __init__(self, config: LSFProviderConfig, current: CurrentAllocation) -> None:
        super().__init__(config, current)
        self._peers: asyncio.Task[int] | None = None
        self._peer_failure = ""
        self._peer_cleanup_failure = ""
        if len(self.nodes) > 1:
            if path := os.environ.get("ORBIT_BATCH_JOB_DIRECTORY"):
                parent = Path(path)
                if parent.parent != cache(config) or not parent.name.startswith("orbit-"):
                    raise ProviderStartError(f"invalid LSF episode job directory {parent}")
                self.directory = parent / self.name
            self.helpers = (*self.helpers, "bridge.py")

    @classmethod
    def held(
        cls, partition: ClusterPartition, job: str, *, cpus: int, memory_mb: int, gpus: int
    ) -> tuple[tuple[str, ...], int, int, int]:
        slots = host_slots()
        if not slots:
            if partition.max_nodes > 1:
                raise ProviderStartError(f"LSF job {job} has neither LSB_MCPU_HOSTS nor LSB_HOSTS")
            return super().held(partition, job, cpus=cpus, memory_mb=memory_mb, gpus=gpus)
        nodes = tuple(slots)
        if len(nodes) > partition.max_nodes or min(slots.values()) < cpus:
            raise ProviderStartError(
                f"LSF job {job} has slots {slots}, expected at least {cpus} per host "
                f"on up to {partition.max_nodes} hosts"
            )
        try:
            first = local_node(nodes, socket.gethostname())
        except ValueError as exc:
            raise ProviderStartError(f"LSF job {job}: {exc}") from exc
        if first != nodes[0]:
            raise ProviderStartError(
                f"LSF job {job} runs on {first}, not its first host {nodes[0]}"
            )
        # A one-host worker has always identified itself by its local hostname.
        if len(nodes) == 1:
            nodes = (socket.gethostname(),)
        return (nodes, *granted(partition, cpus=cpus, memory_mb=memory_mb, gpus=gpus))

    async def _start_worker(self) -> None:
        await super()._start_worker()
        if len(self.nodes) == 1:
            return
        env = without_credentials()
        # The first node's GPU mask says nothing about the devices granted on a peer.
        env.pop("CUDA_VISIBLE_DEVICES", None)
        blaunch = shutil.which("blaunch")
        if blaunch is None and (bindir := os.environ.get("LSF_BINDIR")):
            blaunch = shutil.which("blaunch", path=bindir)
        if blaunch is None:
            raise ProviderStartError("multi-node LSF jobs need blaunch on the first execution host")
        if "LSB_MCPU_HOSTS" not in env:
            # blaunch checks the compressed host list even at sites that only set LSB_HOSTS.
            env["LSB_MCPU_HOSTS"] = " ".join(f"{h} {slots}" for h, slots in host_slots().items())
        # LSF does not support concurrent background blaunch commands. One launch starts
        # exactly one supervisor per named execution host, independently of its slot count.
        with (self.directory / "peers.log").open("ab") as log:
            launch = asyncio.create_task(asyncio.create_subprocess_exec(
                blaunch, "-n", "-z", " ".join(self.nodes[1:]), "-no-shell", sys.executable,
                "-I", "-m", "orbit.run.providers.cluster.lsf_peer", str(self.directory),
                stdin=asyncio.subprocess.DEVNULL, stdout=log, stderr=asyncio.subprocess.STDOUT,
                env=env, start_new_session=True,
            ))  # fmt: skip
            try:
                proc = await asyncio.shield(launch)
            except asyncio.CancelledError:
                self._peers = asyncio.create_task(self._watch_peers(await launch))
                raise
            self._peers = asyncio.create_task(self._watch_peers(proc))

    async def _watch_peers(self, process: asyncio.subprocess.Process) -> int:
        # One host may go away while blaunch waits for all the others. Compare changes
        # to each heartbeat using this host's clock; compute-node clocks may differ.
        clock = asyncio.get_running_loop().time
        states = {host: ("", clock() + READY_TIMEOUT_SEC) for host in self.nodes[1:]}
        while not read(self.directory / "stop"):
            if process.returncode is not None:
                self._peer_failure = f"blaunch exited {process.returncode}"
                break
            for host, (previous, deadline) in states.items():
                beat = read(self.directory / f"heartbeat-{host}")
                if beat.startswith("ended"):
                    self._peer_failure = f"{host}: {beat}"
                elif beat != previous and beat:
                    states[host] = (beat, clock() + 90)
                elif clock() >= deadline:
                    self._peer_failure = f"no heartbeat from LSF host {host}"
                if self._peer_failure:
                    break
            if self._peer_failure:
                break
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), 1)
        if self._peer_failure:
            write(self.directory / "stop", self._peer_failure.encode())
        return await process.wait()

    def ensure_running(self) -> None:
        if self._peer_failure:
            raise ProviderStartError(
                f"LSF job {self.id} lost a worker: {self._peer_failure}\n"
                + tail(self.directory / "peers.log")
            )
        super().ensure_running()

    def _cleanup_failure(self) -> str:
        primary = super()._cleanup_failure()
        if primary and len(self.nodes) > 1:
            primary = f"{self.nodes[0]}: {primary}"
        return "\n".join(filter(None, [primary, self._peer_cleanup_failure]))

    async def close(self) -> None:
        if self._peers is not None:
            # The primary may already have died. Keep its directory until blaunch
            # has finished waiting for all the workers it started.
            write(self.directory / "stop", b"stop")
            try:
                async with asyncio.timeout(CLOSE_TIMEOUT_SEC):
                    code = await asyncio.shield(self._peers)
            except TimeoutError as exc:
                raise ProviderStartError(
                    f"LSF job {self.id} did not release its peers. "
                    f"Control files remain in {self.directory}"
                ) from exc
            self._peers = None
            failures = []
            for host in self.nodes[1:]:
                report = read(self.directory / f"closed-{host}")
                if not report:
                    failures.append(f"{host} did not confirm cleanup")
                elif error := json.loads(report):
                    failures.append(f"{host}: {error}")
            if code:
                failures.append(f"blaunch exited {code}")
            if failures:
                # The primary still owns cleanup-error until its worker exits. Combine
                # its final report with the peers' in _cleanup_failure after the wait.
                self._peer_cleanup_failure = "\n".join(
                    filter(None, [*failures, tail(self.directory / "peers.log")])
                )
        await super().close()

    def remote_step(self, *args: str, node: str) -> list[str]:
        if node not in self.nodes[1:]:
            raise ProviderStartError(f"LSF job {self.id} has no peer host {node!r}")
        return [
            "env", *unset_credentials(), sys.executable, "-I", str(self.directory / "bridge.py"),
            "connect", str(self.directory / "workers" / node), *args,
        ]  # fmt: skip
