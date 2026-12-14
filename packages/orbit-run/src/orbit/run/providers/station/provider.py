r"""Station Provider: Sandboxes in Lanes of a machine the Host reaches over SSH as an
administrator, such as the user's own computer or a VM they started.

Orbit connects, does everything else itself, runs several Sandboxes at once in Lanes, and
with the default retention leaves the machine as it was before the Run:

* **Machine.** Its operating system is read first (``StationProvider.facts``) and that
  system's backend probes the rest; a Task of another system is refused, and so is a machine
  that lacks what Lanes need, by name. A Task's image is not used: the solver runs on the
  machine as it is.
* **Framework.** Installed under a machine-wide lock, the machine recorded at its first
  install; a later Run of the same engine joins it, and each Run holds a token there while
  it runs (``stationctl.py``). It stays installed: what Lanes left outside their accounts is
  swept once none is open, and ``orbit station uninstall`` removes the framework and puts the
  record back (``uninstall``).
* **Lane.** Each Sandbox gets a fresh account, or on macOS one of the Mac's kept Lane
  accounts, put back after each Sandbox, with its own desktop session, guestd and, but on
  macOS, where a screen relay drives its desktop, Cua Driver. Requests wait in the
  machine's own queue, first come first served, for as long as it takes, as a Fleet's queued
  Sandboxes do: a Lane opens once its request is at the head and the machine has room for
  it, fewer Lanes than ``sandbox.station.lanes`` and its system allow, its CPUs beside the
  open Lanes', and its Task's memory and its desktop's beside what the open Lanes hold and
  the machine's own programs use now.
* **Retention.** ``destroy`` tears the Lane down completely; ``keep`` leaves its account,
  session and workspace under a handle that ``orbit sandbox destroy`` tears down later.
* **Refused.** A network other than ``open`` (Lanes share the machine's network), snapshots,
  GPUs, container features, elevation, a verifier of its own, more CPUs or memory than the
  machine has, and more storage than it has free: Lanes share its disk, which nothing holds a
  Lane to. Where Lanes cannot each have the paths the engine names on every Sandbox, a Task
  that shows its agent the stage that validates is refused too: every Lane would share it.
  A Mac's Lanes have one desktop size, so a Run of another fails at preflight.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import uuid
from collections.abc import Sequence
from types import MappingProxyType
from typing import Literal
from urllib.parse import urlsplit

from orbit.core.capability import CapabilityProfile, SandboxNeeds
from orbit.core.config import StationProviderConfig
from orbit.core.errors import ProviderCapabilityError, ProviderStartError
from orbit.core.ids import content_hash
from orbit.core.sandbox import (
    SANDBOX_GATEWAY_PORT,
    SANDBOX_PIDS_LIMIT,
    DesktopResolution,
    ImageKind,
    ImageRef,
    PreparedTaskImage,
    Provider,
    ResolvedImage,
    ResourceAllocation,
    RetainedSandbox,
    Sandbox,
    SandboxCheck,
    SandboxRequest,
    SandboxRole,
    SandboxState,
)
from orbit.core.taskspec import NetworkMode, OperatingSystem
from orbit.run.process import end
from orbit.run.providers.station.linux import LinuxBackend
from orbit.run.providers.station.machine import Backend, Facts, Lane, Machine, Opened, answer_of
from orbit.run.providers.station.macos import MacosBackend
from orbit.run.providers.station.windows import WindowsBackend
from orbit.run.providers.tunnel import TunneledSandbox, tunnel_plan

__all__ = ["HANDLE_PREFIX", "StationProvider", "StationSandbox"]

HANDLE_PREFIX = "station:"
#: Each operating system's backend.
BACKENDS: dict[OperatingSystem, type[Backend]] = {
    OperatingSystem.LINUX: LinuxBackend,
    OperatingSystem.MACOS: MacosBackend,
    OperatingSystem.WINDOWS: WindowsBackend,
}
_HANDLE = re.compile(
    r"station:(?P<user>[^@/]+)@(?P<host>[^/]+):(?P<port>\d+)/(?P<lane>[0-9a-f]{8})"
)
_log = logging.getLogger("orbit.execution")


class StationSandbox(TunneledSandbox):
    """One Lane of a Station, driven through guestd over SSH."""

    def __init__(
        self,
        *,
        provider: StationProvider,
        lane: Lane,
        opened: Opened,
        request: SandboxRequest,
        resolved_image: ResolvedImage,
        allocation: ResourceAllocation,
        local_gateway: str | None,
    ) -> None:
        super().__init__(
            sandbox_id=f"{request.episode_id}-{lane.id}",
            request=request,
            resolved_image=resolved_image,
            allocation=allocation,
            agent_user=lane.user,
            agent_home=opened.home or lane.home,
        )
        self.lane = lane
        self._provider = provider
        self._opened = opened
        self._client = opened.client
        self._file_client = opened.file_client
        self._local_gateway = local_gateway
        self._sealed = False
        self._relay = None
        self._variables = MappingProxyType(dict(opened.variables))
        self.state = SandboxState.READY

    @property
    def handle(self) -> str:
        return self._provider.handle(self.lane.id)

    @property
    def stage_root(self) -> str:
        """The Lane's own where its system's is every Lane's (``Backend.own_paths``)."""
        return self._provider.backend.stage_root(self.lane) or super().stage_root

    def verification_slot(self) -> contextlib.AbstractAsyncContextManager[None]:
        return self._provider.backend.verification_slot(self._provider.machine, self.lane)

    @property
    def git_bash(self) -> str:
        """The framework's own, where the backend brings one."""
        return self._provider.backend.git_bash or super().git_bash

    async def open_egress(self) -> None:
        """A Lane's network is the machine's, open throughout."""

    async def close_egress(self) -> None:
        """Lanes share the machine's network, which nothing seals for one of them."""
        if self.request.network.mode is not NetworkMode.OPEN:
            raise ProviderCapabilityError(
                "a Station's Lanes cannot be sealed; it serves open Tasks"
            )

    async def destroy(self) -> None:
        """Tear the Lane down completely. Idempotent; it runs on failure paths too."""
        if self.state is SandboxState.DESTROYED:
            return
        self.state = SandboxState.DESTROYED
        try:
            await asyncio.shield(self._opened.close())
            await asyncio.shield(self._provider.teardown(self.lane.id))
        finally:
            self.release_resources()

    async def retain(
        self, *, roles: tuple[Literal["solver", "verifier"], ...], reason: str
    ) -> RetainedSandbox:
        """Keep the Lane, its account, session and workspace, for ``orbit sandbox destroy``."""
        await self._provider.keep(self.lane.id)
        await self._opened.close()
        self.state = SandboxState.DESTROYED
        self.release_resources()
        return RetainedSandbox(
            provider=self._provider.name,
            handle=self.handle,
            episode_id=self.request.episode_id,
            roles=roles,
            reason=reason,
            cleanup_command=f"orbit sandbox destroy {self.handle}",
        )


class StationProvider(Provider):
    """Runs Sandboxes in Lanes of the machine ``sandbox.station`` names."""

    name = "station"

    def __init__(
        self,
        config: StationProviderConfig | None,
        *,
        desktop_resolution: DesktopResolution | None = None,
    ) -> None:
        self.config = config
        #: The Run's desktop resolution, which preflight checks against the machine's.
        self._desktop_resolution = desktop_resolution
        self._machine = Machine.of(config) if config is not None else None
        #: This Run's token on the machine, which it holds there while it runs.
        self._token = uuid.uuid4().hex
        self._facts: Facts | None = None
        self._backend: Backend | None = None
        self._joined = False
        #: The session holding the Run's token, and the lock its joining takes, in the event
        #: loop that made them: a process that runs several loops holds it from each.
        self._holder: asyncio.subprocess.Process | None = None
        self._ready: asyncio.Lock | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    # --- the machine ------------------------------------------------------------------

    @property
    def machine(self) -> Machine:
        if self._machine is None:
            raise ProviderCapabilityError("the station Provider needs sandbox.station, its machine")
        return self._machine

    def handle(self, lane_id: str) -> str:
        return f"{HANDLE_PREFIX}{self.machine.destination}/{lane_id}"

    async def facts(self) -> Facts:
        """What the machine has, probed once: which operating system decides its backend."""
        if self._facts is None:
            code, stdout, stderr = await self.machine.run(
                "uname -sm 2>/dev/null || ver", timeout_sec=60
            )
            said = stdout.strip()
            system = (
                OperatingSystem.LINUX
                if said.startswith("Linux")
                else OperatingSystem.MACOS
                if said.startswith("Darwin")
                else OperatingSystem.WINDOWS
                if "Windows" in said
                else None
            )
            if system is None:
                raise ProviderStartError(
                    f"cannot reach {self.machine.destination} over SSH as its administrator: "
                    f"{(stderr or stdout).strip()[-500:] or f'exit {code}'}"
                )
            self._backend = BACKENDS[system]()
            self._facts = await self._backend.probe(self.machine)
        return self._facts

    @property
    def backend(self) -> Backend:
        assert self._backend is not None, "the machine is probed first"
        return self._backend

    async def _join(self) -> None:
        """Install or join the framework once for this Run, and hold the Run's token."""
        loop = asyncio.get_running_loop()
        if self._loop is not loop or self._ready is None:
            self._loop, self._ready, self._holder = loop, asyncio.Lock(), None
        async with self._ready:
            if not self._joined:
                await self._install()
                self._joined = True
            if self._holder is None or self._holder.returncode is not None:
                await self._hold()

    async def _install(self) -> None:
        # Probed again: another Run may have installed or removed the framework since.
        self._facts = None
        facts = await self.facts()
        if facts.missing:
            raise ProviderStartError(
                f"{self.machine.destination} lacks what its Lanes need: "
                f"{', '.join(facts.missing)}; see docs/guides/station.md"
            )
        for line in await self.backend.install(self.machine, facts, self._token):
            _log.info("station %s: %s", self.machine.destination, line)
        capacity = self.backend.capacity(facts)
        if capacity is not None and self.config is not None and self.config.lanes > capacity:
            _log.warning(
                "station %s: its system allows %d sessions at once, so it runs at most %d "
                "Lanes, not sandbox.station.lanes = %d",
                self.machine.destination,
                capacity,
                capacity,
                self.config.lanes,
            )

    async def _hold(self) -> None:
        """The session that holds the Run's token while the Run runs: a Run whose session
        ended, as its process's did, is one whose Lanes a later Run may remove."""
        self._holder = await self.backend.hold(self.machine, self._token)
        assert self._holder.stdout is not None
        try:
            line = await asyncio.wait_for(self._holder.stdout.readline(), 120)
        except TimeoutError:
            line = b""
        if line.strip() != b"held":
            said = line
            if not line and self._holder.stderr is not None:
                with contextlib.suppress(TimeoutError):
                    said = await asyncio.wait_for(self._holder.stderr.read(), 10)
            raise ProviderStartError(
                f"could not hold this Run's place on {self.machine.destination}: "
                f"{said.decode(errors='replace').strip()[-500:]}"
            )

    async def close(self) -> None:
        """End this Run's use of the machine: its Lanes that are not kept go, and what Lanes
        left outside their accounts is swept once no Lane of any Run is open. The framework
        stays for later Runs."""
        if not self._joined:
            return
        self._joined = False
        holder, self._holder = self._holder, None
        if holder is not None and self._loop is asyncio.get_running_loop():
            await end(holder)
        code, answer = await self.backend.control(self.machine, "leave", "--run", self._token)
        for line in answer.get("done", []):
            _log.info("station %s: %s", self.machine.destination, line)
        if code:
            raise ProviderStartError(
                f"could not end this Run on {self.machine.destination}: {answer}"
            )

    async def uninstall(self) -> list[str]:
        """Remove Orbit from the machine, every engine's framework, and put back what its
        record says; refused while a Run uses the machine or a Lane, kept ones included, is
        on it."""
        if not await self._installed():
            return ["no framework installed"]
        code, answer = await self.backend.control(self.machine, "uninstall", timeout_sec=1800)
        if code:
            raise ProviderStartError(
                f"could not uninstall Orbit from {self.machine.destination}: "
                f"{answer.get('refused', answer)}"
            )
        await self.backend.uninstalled(self.machine)
        self._facts = None
        return [str(line) for line in answer.get("done", [])]

    @property
    def lanes(self) -> int:
        """The most Lanes open at once: the Run's, or fewer where the system allows fewer."""
        assert self.config is not None
        limit = self.backend.capacity(self._facts) if self._facts is not None else None
        return min(self.config.lanes, limit) if limit is not None else self.config.lanes

    # --- what it serves -----------------------------------------------------------------

    async def profiles(self) -> tuple[CapabilityProfile, ...]:
        facts = await self.facts()
        return tuple(
            CapabilityProfile(
                provider=self.id,
                kind=kind,
                os=facts.os,
                arch=facts.arch,
                gui=True,
                network_modes=frozenset({NetworkMode.OPEN}),
                max_cpus=facts.cpus,
                max_memory_mb=max(1, facts.memory_mb - self.backend.desktop_cost(facts)),
            )
            # A Task's image is not used, whichever kind it is.
            for kind in ImageKind
        )

    def refusals(self, needs: SandboxNeeds, *, user: str, role: SandboxRole) -> tuple[str, ...]:
        problems: list[str] = []
        if role is SandboxRole.VERIFIER:
            problems.append(
                "a Station runs a Task's solver, not a verifier of its own: verification runs "
                "in the solver or on another Provider"
            )
        if needs.resources.sudo:
            problems.append("a Lane's agent never elevates, and the Task asks for [agent].sudo")
        if needs.shown and self._backend is not None and not self._backend.own_paths:
            problems.append(
                "the Task shows its agent the stage that validates at the system's one path, "
                "which every Lane of this Station would share"
            )
        if self._facts is not None and needs.resources.storage_mb > self._facts.free_mb:
            problems.append(
                f"storage_mb={needs.resources.storage_mb} is more than the {self._facts.free_mb} "
                "MiB the machine has free, which its Lanes share and nothing holds them to"
            )
        return tuple(problems)

    async def preflight(self, needs: Sequence[SandboxNeeds] = ()) -> SandboxCheck | None:
        """The machine answers as its administrator, has what Lanes need, can show the Run's
        desktop resolution, and runs this engine's framework, installed now if it does not."""
        await self.facts()
        if self._desktop_resolution is not None:
            self._refuse_resolution(self._desktop_resolution)
        await self._join()
        return None

    def _refuse_resolution(self, requested: DesktopResolution) -> None:
        fixed = self.backend.resolution
        if fixed is not None and requested != fixed:
            raise ProviderCapabilityError(
                f"{self.machine.destination}'s Lanes have desktops of {fixed} alone, the one size "
                f"its system gives them, not the Run's {requested}: set "
                f'desktop_resolution = "{fixed}" for a Run on this Station'
            )

    async def prepare_image(self, image: ImageRef | PreparedTaskImage) -> PreparedTaskImage:
        """The machine as it is, whatever image the Task names, which it does not use."""
        if isinstance(image, PreparedTaskImage):
            if image.resolved_reference == f"station:{self.machine.host}":
                return image  # prepared here already
            return self.station_image(image.kind, image.runtime_ref)
        return self.station_image(image.kind, image.reference)

    def station_image(self, kind: ImageKind, declared: str) -> PreparedTaskImage:
        """What a Sandbox of a Task whose image is ``declared`` runs: the machine."""
        machine = f"station:{self.machine.host}"
        return PreparedTaskImage(
            kind=kind,
            source="external-ref",
            input_identity=content_hash({"station": self.machine.host, "declared": declared}),
            runtime_ref=machine,
            prepared_identity=content_hash({"station": self.machine.host}),
            resolved_reference=machine,
        )

    # --- Lanes --------------------------------------------------------------------------

    async def create(self, request: SandboxRequest) -> Sandbox:
        await self.accepts(request)
        await self.facts()
        self._refuse_resolution(request.desktop_resolution)
        await self._join()
        lane = await self._admit(request)
        try:
            sandbox = await self._open(lane, request, start_desktop=True)
        except BaseException:
            await asyncio.shield(self._teardown_quietly(lane.id))
            raise
        # Its desktop is up and its agent has not started: what the Lane takes now is what
        # a desktop costs on this machine.
        try:
            code, measured = await self.backend.control(self.machine, "measure", "--id", lane.id)
        except ProviderStartError as error:
            code, measured = 1, {"error": str(error)}
        if code:
            _log.warning("could not measure Lane %s: %s", lane.id, measured)
        elif measured.get("desktop_mb") is not None:
            _log.info(
                "station %s: Lane %s's desktop takes %s MiB (the most measured there: %s)",
                self.machine.destination,
                lane.id,
                measured["desktop_mb"],
                measured.get("largest"),
            )
        return sandbox

    async def _admit(self, request: SandboxRequest) -> Lane:
        """A new Lane, once its request is at the head of the machine's queue and the machine
        has room for it, however long that takes: ``stationctl create`` waits on the machine
        for as long as this session holds it, and says why it waits whenever that changes."""
        resources = request.resources
        lane_id = uuid.uuid4().hex[:8]
        command = self.backend.stationctl(
            "create",
            "--id", lane_id,
            "--run", self._token,
            "--episode", request.episode_id,
            "--cpus", str(resources.cpus),
            "--memory-mb", str(resources.memory_mb),
            "--desktop-mb", str(self.backend.desktop_mb),
            "--lanes", str(self.lanes),
            "--tasks-max", str(SANDBOX_PIDS_LIMIT),
        )  # fmt: skip
        process = await self.machine.session(command, root=self.backend.sudo)
        assert process.stdout is not None and process.stderr is not None
        said = asyncio.ensure_future(process.stderr.read())
        answer: dict[str, object] | None = None
        try:
            while line := await process.stdout.readline():
                answer = answer_of(line.decode(errors="replace"))
                if answer is not None and "waiting" in answer:
                    _log.info(
                        "station %s: the Sandbox of episode %s waits for a Lane: %s",
                        self.machine.destination,
                        request.episode_id,
                        answer["waiting"],
                    )
                    answer = None
            await process.wait()
        finally:
            await asyncio.shield(end(process))
            if not said.done():
                said.cancel()
        if process.returncode == 0 and answer is not None:
            return Lane.read(answer)
        reason = (answer or {}).get("refused") or (await said).decode(errors="replace").strip()
        raise ProviderStartError(
            f"could not open a Lane on {self.machine.destination}: {str(reason)[-1000:]}"
        )

    async def _open(
        self,
        lane: Lane,
        request: SandboxRequest,
        *,
        start_desktop: bool,
        allocation: ResourceAllocation | None = None,
        image: ResolvedImage | None = None,
    ) -> StationSandbox:
        facts = await self.facts()
        local_gateway, _, targets = tunnel_plan(request)
        if local_gateway is not None:
            # At the Lane's own address: the machine's loopback is every Lane's.
            local_gateway = (
                urlsplit(local_gateway)
                ._replace(netloc=f"{lane.address}:{SANDBOX_GATEWAY_PORT}")
                .geturl()
            )
        opened = await self.backend.open(
            self.machine,
            lane,
            request,
            local_gateway=local_gateway,
            targets=targets,
            start_desktop=start_desktop,
        )
        if allocation is None:
            allocation = ResourceAllocation(
                cpus=request.resources.cpus,
                memory_mb=request.resources.memory_mb,
                storage_mb=opened.free_mb,
                sudo=False,
                network_mode=request.network.mode,
                provider=self.id,
                leaf=self.id,
                node=self.machine.host,
                desktop_resolution=opened.desktop,
            )
        if image is None:
            identity, _ = await asyncio.to_thread(self.backend.framework, facts)
            image = ResolvedImage(
                kind=request.prepared_image.kind,
                prepared_identity=request.prepared_image.prepared_identity,
                observed_identity=content_hash(
                    {"station": self.machine.host, "system": facts.details, "framework": identity}
                ),
                observed_ref=f"station:{self.machine.host}/{lane.id}",
            )
        return StationSandbox(
            provider=self,
            lane=lane,
            opened=opened,
            request=request,
            resolved_image=image,
            allocation=allocation,
            local_gateway=local_gateway,
        )

    async def teardown(self, lane_id: str) -> None:
        code, answer = await self.backend.control(self.machine, "teardown", "--id", lane_id)
        for line in answer.get("done", []):
            if line.startswith(("LEFT", "PROCESSES REMAIN")):
                _log.warning("station %s: %s", self.machine.destination, line)
        if code:
            raise ProviderStartError(f"could not tear down Lane {lane_id}: {answer}")

    async def _teardown_quietly(self, lane_id: str) -> None:
        try:
            await self.teardown(lane_id)
        except Exception as error:
            _log.warning("could not tear down Lane %s: %s", lane_id, error)

    async def keep(self, lane_id: str) -> None:
        code, answer = await self.backend.control(self.machine, "keep", "--id", lane_id)
        if code:
            raise ProviderStartError(f"could not keep Lane {lane_id}: {answer}")

    # --- handles ------------------------------------------------------------------------

    def _by_handle(self, handle: str) -> str:
        """The Lane a handle names, on this Provider's machine; one of another machine is
        reached with this Provider's machine settings but its own address."""
        found = _HANDLE.fullmatch(handle)
        if found is None:
            raise ProviderCapabilityError(f"{handle!r} is not a station handle")
        named = Machine(
            host=found["host"],
            user=found["user"],
            port=int(found["port"]),
            identity_file=self._machine.identity_file if self._machine else None,
            sudo_password_file=self._machine.sudo_password_file if self._machine else None,
        )
        if self._machine is None or self._machine.destination != named.destination:
            if self._joined:
                raise ProviderCapabilityError(
                    f"{handle!r} names another machine than this Run's {self.machine.destination}"
                )
            self._machine, self._facts, self._backend = named, None, None
        return found["lane"]

    async def _installed(self) -> bool:
        """Whether Orbit's framework is on the machine: this Run's, or, probed again now,
        another's."""
        if self._joined:
            return True
        self._facts = None
        return bool((await self.facts()).framework)

    async def _recorded(self, lane_id: str) -> Lane | None:
        if not await self._installed():
            return None
        code, answer = await self.backend.control(self.machine, "lane", "--id", lane_id)
        if code:
            raise ProviderStartError(f"could not read Lane {lane_id}: {answer}")
        return None if answer.get("value", answer) is None else Lane.read(answer)

    async def list_retained(self) -> list[dict[str, object]]:
        if self._machine is None or not await self._installed():
            return []  # no Station configured here, or nothing of Orbit's on it
        code, answer = await self.backend.control(self.machine, "status")
        if code:
            raise ProviderStartError(f"could not list the Lanes of {self.machine.destination}")
        records: list[dict[str, object]] = []
        for record in answer.get("lanes", []):
            if record.get("kept"):
                handle = self.handle(str(record["id"]))
                records.append(
                    {
                        "provider": self.name,
                        "handle": handle,
                        "episode": str(record.get("episode") or ""),
                        "role": "solver",
                        "image": f"station:{self.machine.host}",
                        "gpus": (),
                        "running": True,
                        "cleanup_command": f"orbit sandbox destroy {handle}",
                    }
                )
        return records

    async def destroy_retained(self, handle: str) -> None:
        lane_id = self._by_handle(handle)
        lane = await self._recorded(lane_id)
        if lane is None:
            raise ProviderStartError(f"{handle!r} does not exist")
        if not lane.kept:
            raise ProviderCapabilityError(f"{handle!r} is not a kept Lane")
        await self._discard(lane_id)

    async def discard(self, handle: str) -> None:
        lane_id = self._by_handle(handle)
        if await self._installed():
            await self._discard(lane_id)

    async def _discard(self, lane_id: str) -> None:
        code, answer = await self.backend.control(self.machine, "discard", "--id", lane_id)
        for line in answer.get("done", []):
            _log.info("station %s: %s", self.machine.destination, line)
        if code:
            raise ProviderStartError(f"could not tear down Lane {lane_id}: {answer}")

    async def attach_retained(
        self,
        handle: str,
        request: SandboxRequest,
        allocation: ResourceAllocation,
        image: ResolvedImage,
    ) -> Sandbox:
        """Connect to a kept Lane again, with a later Run's Gateway at the same address."""
        lane = await self._lane_of(handle)
        if not lane.kept:
            raise ProviderCapabilityError(f"{handle!r} is not a kept Lane")
        return await self._open(
            lane, request, start_desktop=False, allocation=allocation, image=image
        )

    async def reattach(
        self,
        handle: str,
        request: SandboxRequest,
        allocation: ResourceAllocation,
        image: ResolvedImage,
    ) -> Sandbox:
        lane = await self._lane_of(handle)
        return await self._open(
            lane, request, start_desktop=False, allocation=allocation, image=image
        )

    async def _lane_of(self, handle: str) -> Lane:
        lane_id = self._by_handle(handle)
        lane = await self._recorded(lane_id)
        if lane is None:
            raise ProviderStartError(f"{handle!r} does not exist")
        return lane
