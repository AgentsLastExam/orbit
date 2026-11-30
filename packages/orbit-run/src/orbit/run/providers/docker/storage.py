"""How a Docker leaf holds a Sandbox to its Task's ``storage_mb``.

Docker gives a container no writable storage of a fixed size under its containerd image
store or under rootless Docker, so a leaf measures what each Sandbox that names
``storage_mb`` has written over its image instead, and ends it once that passes the limit,
as Kubernetes holds a Pod to its ``ephemeral-storage``. What it has written is the disk its
writable layer takes and what it wrote to its volumes, which a helper of its own counts from
outside it: the helper mounts the layer's directory on the Host and each volume read-only.
Docker's own count, ``SizeRw`` of ``docker container inspect --size``, walks every layer of
the image under fuse-overlayfs; it stays the layer's count only on a daemon whose driver
keeps no upper directory. This module finds the layer, measures and decides; the Provider
acts.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Sequence

from orbit.core.errors import ProviderStartError
from orbit.run import HELPER_RUNTIME
from orbit.run.process import run
from orbit.run.providers import storage
from orbit.run.providers.docker import rootless, volumes

__all__ = ["Meter", "Watch", "layer"]

_log = logging.getLogger(__name__)
#: The mount table of a process, by its id.
_MOUNTS = "/proc/{}/mountinfo"


async def layer(container: str) -> str | None:
    """The directory that holds what ``container`` writes over its image, its upper
    directory, as the daemon names it; None on a daemon whose driver keeps none, as zfs,
    btrfs, vfs and the containerd store's native snapshotter do. A classic graph driver
    reports it; under the containerd image store, which reports none, it is the ``upperdir``
    of the overlay mounted as the container's root, in the mount table of the process that
    answers on the daemon's socket. That overlay is there only while the container runs, the
    directory as long as the container is."""
    code, raw, stderr = await run(
        "docker", "container", "inspect", "--format", "{{json .}}", container, timeout=60
    )
    if code != 0:
        raise ProviderStartError(f"could not inspect {container}: {stderr.strip()}")
    record = json.loads(raw)
    identity = str(record["Id"])
    # Docker 29 leaves GraphDriver out under the containerd image store.
    if upper := ((record.get("GraphDriver") or {}).get("Data") or {}).get("UpperDir"):
        return str(upper)
    code, endpoint, stderr = await run(
        "docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}", timeout=30
    )
    if code != 0:
        raise ProviderStartError(f"could not find the Docker daemon: {stderr.strip()}")
    try:
        with open(_MOUNTS.format(rootless.answering(endpoint.strip()))) as table:
            mounts = table.read().splitlines()
    except OSError:
        return None
    for line in mounts:
        mounted, _, filesystem = line.partition(" - ")
        fields, kind = mounted.split(), filesystem.split()
        # A container's id, in hex, needs none of the table's octal escapes.
        if len(fields) > 4 and len(kind) > 2 and identity in fields[4].split("/"):
            for option in kind[2].split(","):
                if option.startswith("upperdir="):
                    return option.removeprefix("upperdir=")
    return None


async def _counted(container: str) -> int:
    """Docker's own count of what ``container`` wrote over its image, ``SizeRw``."""
    code, raw, stderr = await run(
        "docker", "container", "inspect", "--size", "--format", "{{json .SizeRw}}", container,
        timeout=60,
    )  # fmt: skip
    if code != 0:
        raise ProviderStartError(f"could not measure what {container} wrote: {stderr.strip()}")
    return int(json.loads(raw) or 0)


class Meter:
    """Measures what a Sandbox's ``container`` has written, from outside it: a helper of its
    own that mounts its writable ``layer`` and the volume holding each of its volumes' writes
    read-only and counts their blocks with ``du``, as Docker counts a writable layer's under
    the containerd image store. Of the volumes it counts what they gained since it started,
    which it records itself, so that a run that drives the Sandbox again measures alike; of
    the layer, all of it, as the layer holds nothing over the image at first. On a daemon that
    keeps no upper directory, the layer's count is Docker's own."""

    def __init__(self, owner: str, container: str) -> None:
        self.name = f"orbit-meter-{owner}"
        self.container = container

    @classmethod
    async def start(
        cls,
        owner: str,
        container: str,
        layer: str | None,
        mounts: Sequence[volumes.Mount],
        helper: str,
    ) -> Meter:
        meter = cls(owner, container)
        binds = [
            *([f"-v={layer}:/layer:ro"] if layer is not None else []),
            *(f"-v={mount.top}:/m/{index}:ro" for index, mount in enumerate(mounts)),
        ]
        code, _, stderr = await run(
            "docker", "run", "-d", "--rm", "--name", meter.name, *HELPER_RUNTIME,
            "--network", "none", "--label", "orbit.managed=true",
            "--label", f"{volumes.VOLUME_LABEL}={owner}",
            *binds, "--entrypoint", "sh", helper, "-c",
            "mkdir -p /m && du -sB1 /m | cut -f1 > /baseline.tmp && mv /baseline.tmp /baseline "
            "&& exec sleep infinity",
            timeout=120,
        )  # fmt: skip
        if code != 0:
            raise ProviderStartError(f"could not start {meter.name}: {stderr.strip()}")
        try:
            await meter.written()
        except BaseException:
            await meter.stop()
            raise
        return meter

    async def written(self) -> int:
        """The bytes the Sandbox has written over its image and to its volumes since it
        started."""
        code, out, stderr = await run(
            "docker", "exec", self.name, "sh", "-c",
            "until test -f /baseline; do sleep 0.1; done; cat /baseline; du -sB1 /m | cut -f1; "
            "if test -d /layer; then du -sB1 /layer | cut -f1; else echo daemon; fi",
            timeout=600,
        )  # fmt: skip
        if code != 0:
            raise ProviderStartError(f"could not measure with {self.name}: {stderr.strip()}")
        counts = out.split()
        if len(counts) != 3 or not all(count.isdecimal() for count in counts[:2]):
            raise ProviderStartError(f"{self.name} measured nothing: {stderr.strip() or out}")
        baseline, held, written = counts
        layer = await _counted(self.container) if written == "daemon" else int(written)
        return layer + max(0, int(held) - int(baseline))

    async def stop(self) -> None:
        """Remove it, if it still runs."""
        code, _, err = await run("docker", "rm", "-f", self.name, timeout=120)
        if code != 0 and "no such container" not in err.lower():
            raise ProviderStartError(f"could not remove {self.name}: {err.strip()}")


class Watch:
    """Measures what one Sandbox has written, as often as the room it has left asks
    (``providers/storage.py``), until it passes ``limit_mb``, then has it act, once, with
    the bytes measured.

    A task of its own per Sandbox, so that a layer of many files, slow to measure, delays no
    other Sandbox's measurement.
    """

    def __init__(
        self,
        container: str,
        limit_mb: int,
        act: Callable[[int], Awaitable[None]],
        *,
        measure: Callable[[], Awaitable[int]],
        base: int = 0,
    ):
        self.container = container
        #: What the Sandbox may write over its image, its Task's ``storage_mb``, in MiB.
        self.limit_mb = limit_mb
        #: What the snapshot it booted from holds over that image, in bytes, which counts too.
        self.base = base
        #: What it has written, over its image and to its volumes.
        self._measure = measure
        self._act = act
        self._task = asyncio.get_running_loop().create_task(self._poll())

    def stop(self) -> None:
        """Measure no more; an action under way is cancelled too."""
        self._task.cancel()

    async def _poll(self) -> None:
        """Measure until it passes its limit, warning once when measurements start to fail
        and once when they work again."""
        failing = False
        size = 0
        while True:
            await asyncio.sleep(storage.interval((self.limit_mb << 20) - self.base - size))
            try:
                size = await self._measure()
            except ProviderStartError:
                if not failing:
                    _log.warning(
                        "cannot measure what %s wrote; goes on trying",
                        self.container,
                        exc_info=True,
                    )
                failing = True
                continue
            if failing:
                _log.warning("measures what %s wrote again", self.container)
            failing = False
            if size + self.base > self.limit_mb << 20:
                await self._act(size + self.base)
                return
