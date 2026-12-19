"""What a Docker sandbox under gVisor needs that a runc one does not.

gVisor's ``runsc`` runs a container on the Sentry, a kernel in user space, whose network
stack, netstack, takes the container's address and routes at boot and sends and receives
every frame through a packet socket on the container's veth: the namespace's netfilter never
sees them, and netstack never sees a network attached later. So a gVisor sandbox boots on a
bridge network of its own, which is not internal: tc filters on its veth's egress, in its
network namespace outside the sandbox, seal it, and opening egress removes them. Orbit's own
chains in netstack, set by :mod:`orbit.run.iptables`, route its Gateway and make what the
seal drops fail at once. This module builds both, the sandbox's size, and what a sandbox
that runs a container engine is given; the Provider applies them. Under a rootless daemon a
Sandbox's root is gVisor's own overlay, of which Docker sees nothing: this module exports its
upper layer for a snapshot.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import IO, TYPE_CHECKING

from orbit.core.errors import ProviderStartError
from orbit.core.sandbox import SANDBOX_GATEWAY_PORT
from orbit.core.taskspec import ContainerFeature
from orbit.run import guestd, iptables
from orbit.run.providers.docker import tc

if TYPE_CHECKING:
    from orbit.run.transport import GuestClient

__all__ = [
    "ARGUMENTS",
    "BANNER",
    "BUILD",
    "BUILD_ID",
    "DRIVERS",
    "END_PROCESSES",
    "ENGINE_CAPABILITIES",
    "ENGINE_STORAGE",
    "FLAGS",
    "GPU_MEMORY_FLAG",
    "NESTED",
    "NET_RAW",
    "OOM_KILLS",
    "OVERLAID",
    "PIDS_MAX",
    "PTQ",
    "PTQ_FLAGS",
    "RUNTIME",
    "SEAL_PROBE",
    "VERSION",
    "VETH",
    "export_upper",
    "filters",
    "hold_tasks",
    "memory_mb",
    "netstack",
    "overlaid",
    "pids_limit",
    "podman_runtime",
    "seal",
    "set_netstack",
    "state_root",
    "unseal",
]

#: The runtime a gVisor sandbox runs under, the one for a sandbox that needs raw sockets,
#: and the one for a sandbox that runs a container engine, which ``runsc`` gives only to a
#: whole sandbox, from its registration.
RUNTIME = "runsc"
NET_RAW = "runsc-net-raw"
NESTED = "runsc-nested"
#: The ``runtimeArgs`` each is registered with (images/runtimes/gvisor/README.md), no more:
#: ``--overlay2=none`` keeps the sandbox's writes where Docker sees them, as snapshots need,
#: and ``--allow-suid`` honours setuid programs, ``sudo`` among them, as runc does.
#: ``--allow-flag-override`` lets a container's annotations set flags, as a rootless
#: daemon's Sandbox sets its overlay (:func:`overlaid`); whoever creates containers already
#: holds the daemon's rights. ``--oci-seccomp=false`` keeps the engine's seccomp profile,
#: written for runc, out of the Sentry, which implements the calls it denies itself.
#: ``--TESTONLY-nftables`` gives netstack the nf_tables a distribution's iptables and
#: container engines set their rules through; without ``--net-raw``, since a dockerd that
#: can open a packet socket but not write one fails to start a container.
ARGUMENTS = {
    RUNTIME: (
        "--overlay2=none",
        "--allow-suid",
        "--nvproxy-allowed-driver-capabilities=all",
        "--allow-flag-override",
        "--oci-seccomp=false",
    ),
    NET_RAW: (
        "--overlay2=none",
        "--allow-suid",
        "--nvproxy-allowed-driver-capabilities=all",
        "--allow-flag-override",
        "--oci-seccomp=false",
        "--net-raw",
    ),
    NESTED: (
        "--overlay2=none",
        "--allow-suid",
        "--nvproxy-allowed-driver-capabilities=all",
        "--allow-flag-override",
        "--oci-seccomp=false",
        "--TESTONLY-nftables",
    ),
}
#: What root in a sandbox that runs a container engine holds beyond Docker's default
#: capabilities, all of them in the Sentry alone: ``NET_ADMIN`` for the engine's bridges and
#: rules, ``SYS_ADMIN`` for its mounts and namespaces, and ``SYS_RESOURCE`` for an init
#: script that raises its limits, as Debian's ``/etc/init.d/docker`` raises open files.
ENGINE_CAPABILITIES = ("NET_ADMIN", "SYS_ADMIN", "SYS_RESOURCE")
#: Where Docker, containerd and Podman keep their images and containers when run as root.
#: Each gets a Docker volume of its own: the engine's overlay layers mark what they delete
#: with whiteouts, which the Host's overlayfs, the sandbox's root, refuses to create.
ENGINE_STORAGE = ("/var/lib/docker", "/var/lib/containerd", "/var/lib/containers")
#: The version of Orbit's build of runsc this engine runs, ``VERSION`` in
#: images/runtimes/gvisor/build.sh; the id of that build, which ``build.sh --id`` prints and
#: which tells the builds of one version apart; and what ``runsc --version`` reports of it.
VERSION = "0.1.0"
BUILD_ID = "f3416e9ad24f"
BUILD = f"+orbit.{VERSION}.{BUILD_ID}"
#: The ``runsc`` command that lists the NVIDIA driver versions nvproxy supports.
DRIVERS = ("nvproxy", "list-supported-drivers")
#: What the kernel log of every gVisor sandbox starts with.
BANNER = "Starting gVisor"
#: The flag of Orbit's runsc that limits the device memory a sandbox allocates
#: through nvproxy on each of its GPUs, which ``runsc flags`` lists. A sandbox's annotation
#: sets it for that sandbox alone.
GPU_MEMORY_FLAG = "nvproxy-gpu-memory-limit"
#: ``--oom-score-adj``: every runsc process is charged to the container's memory, so an
#: application's process, run in a stub, must be the one the OOM killer takes rather than the
#: Sentry, which holds the whole sandbox; under rootless Docker the default ties them.
#: ``--ipc=shareable``: Docker mounts ``/dev/shm`` as a tmpfs on the Host, which runsc reaches
#: through its gofer, rather than keeping a private namespace's in the Sentry, through which
#: a DataLoader passes about half as much (``docker/AGENTS.md``); semaphores in it work with
#: Orbit's runsc.
FLAGS = ("--oom-score-adj", "500", "--ipc=shareable")
#: Where the Sentry counts, in ``oom_kill``, the processes it ended to keep the sandbox
#: below its cgroup's limit on the Host: the root of the cgroup v1 memory
#: hierarchy a Docker container sees, which the Host's cgroup never learns of.
OOM_KILLS = "/sys/fs/cgroup/memory/memory.oom_control"
#: Where the Sentry holds the sandbox's tasks to a number, refusing a fork or a thread past
#: it with ``EAGAIN`` as Linux's pids controller does: the root of its own cgroup v1 pids
#: hierarchy, which runsc leaves unlimited whatever the container's ``--pids-limit``.
PIDS_MAX = "/sys/fs/cgroup/pids/pids.max"
_WRITE_PIDS_MAX = "import sys; open(sys.argv[1], 'w').write(sys.argv[2])"
#: The container's veth in the sandbox's network namespace. netstack sends every frame
#: through it, so the seal is on its egress: tc's ingress runs after netstack's packet
#: socket has already read a frame.
VETH = "eth0"
_GATEWAY_PREF = 10
_PROXY_PREF = 11
_HOST_PREF = 12
_SEAL_DROP_PREF = 21
SEAL_PROBE = tc.show(VETH, "egress", _SEAL_DROP_PREF)


def podman_features(*, deviceless: bool) -> tuple[frozenset[ContainerFeature], ...]:
    """An inner engine's storage is a plain bind mount. Only ptq can limit it."""
    common = {ContainerFeature.FUSE, ContainerFeature.USER_NAMESPACES, ContainerFeature.MOUNT}
    raw = frozenset(common | {ContainerFeature.RAW_SOCKETS})
    if deviceless:
        return (raw,)
    return raw, frozenset(common | {ContainerFeature.NESTED_CONTAINERS})


def podman_runtime(features: Sequence[ContainerFeature]) -> tuple[str, list[str]]:
    """The runtime Docker would run a Sandbox with ``features`` under, and what gives Podman's
    container of it the same: that runtime's arguments as runtime flags, and its
    capabilities. Podman's Sandboxes run under the one runsc, with the overlay each is given
    rather than the registered ``--overlay2=none``."""
    if ContainerFeature.NESTED_CONTAINERS in features:
        runtime = NESTED
        caps: tuple[str, ...] = (*ENGINE_CAPABILITIES, "MKNOD", "AUDIT_WRITE", "NET_RAW")
    elif ContainerFeature.RAW_SOCKETS in features:
        runtime = NET_RAW
        caps = ("NET_RAW",)
    else:
        runtime = RUNTIME
        caps = ()
    args = [
        "--runtime-flag=" + flag.removeprefix("--")
        for flag in ARGUMENTS[runtime]
        if not flag.startswith("--overlay2=")
    ]
    args.extend("--cap-add=" + cap for cap in caps)
    if ContainerFeature.MOUNT in features and "SYS_ADMIN" not in caps:
        args.append("--cap-add=SYS_ADMIN")
    return runtime, args


def memory_mb(memory_mb: int) -> int:
    """The container memory that leaves a gVisor sandbox's processes what its Task declared.

    The Sentry, the gofer and the stubs are charged to the container, the Sentry keeps 16 MiB
    of it free, and the memory watcher runs beside guestd. Beside the framework's
    processes alone, one process got 24 to 72 MiB less than under runc with 60 MiB and 1 MiB
    per GiB added, at 512 MiB, 2, 4 and 8 GiB alike, as the Sentry's own memory varied from
    run to run: 108 MiB puts runc's share in the middle of that spread.
    """
    return memory_mb + 108 + memory_mb // 1024


def pids_limit(tasks: int) -> int:
    """The container pids limit above which the Sentry's own refuses the sandbox's ``tasks``.

    The Host counts the Sentry's, the gofer's and the stubs' tasks, not the sandbox's: about
    60 at rest, two more for each process the sandbox starts, three while it runs, and none
    for its threads. At the container's limit the Sentry cannot start a thread of its own and
    the whole sandbox exits (status 2), so the Sentry's limit must be reached first.
    """
    return 3 * tasks + 1024


async def hold_tasks(client: GuestClient, tasks: int) -> None:
    """Have the Sentry hold a sandbox that has just started to ``tasks``, through guestd as
    root, before any of its Task's code runs."""
    code, _, stderr, _ = await client.exec(
        [guestd.PYTHON["linux"], "-I", "-c", _WRITE_PIDS_MAX, PIDS_MAX, str(tasks)],
        timeout_sec=30,
    )
    if code != 0:
        raise ProviderStartError(f"could not hold the gVisor sandbox's tasks: {stderr.strip()}")


def filters(peers: tc.Peers, *, gateway_port: str, proxy_port: str, reattached: bool) -> list[str]:
    """The tc commands that confine an isolated gVisor sandbox, from outside it.

    The wire carries the Gateway's own port, since netstack rewrites the fixed one, and only
    a frame from the sandbox's own addresses to the Host's passes. The sandbox reaches no
    other port of the Host's address and starts sealed. A reattaching run replaces only the
    Gateway and proxy filters, so the Host stays confined while it does.
    """
    commands = [f"test -e /sys/class/net/{VETH}", f"tc qdisc replace dev {VETH} clsact"]
    if not reattached:
        drop = f"protocol ip flower dst_ip {peers.host_ip} action drop"
        commands += [*tc.replace([(VETH, "egress", _HOST_PREF, drop)]), *seal(peers)]
    ports = [(_GATEWAY_PREF, gateway_port), (_PROXY_PREF, proxy_port)]
    if reattached:
        commands += tc.delete((VETH, "egress", pref, "") for pref, port in ports if not port)
    return commands + tc.replace(
        (
            VETH,
            "egress",
            pref,
            f"protocol ip flower {peers.to_host} ip_proto tcp dst_port {port} action pass",
        )
        for pref, port in ports
        if port
    )


def _seal_filters(peers: tc.Peers) -> list[tc.Filter]:
    """The filters that let a sealed gVisor sandbox send only to the Host's address: its own
    ARP for that address, and what the filters before them pass."""
    return [
        (VETH, "egress", 20, f"protocol arp flower {peers.arp} action pass"),
        (VETH, "egress", _SEAL_DROP_PREF, tc.DROP_ALL),
    ]


def seal(peers: tc.Peers) -> list[str]:
    """Seal it, or keep it sealed: each filter replaces its like, so sealing a sandbox that
    is sealed never leaves it without its drop."""
    return tc.replace(_seal_filters(peers))


def unseal(peers: tc.Peers) -> list[str]:
    """Remove the seal, then check that its drop filter is gone."""
    return tc.remove(_seal_filters(peers))


def netstack(
    host_ip: str, *, gateway_port: str, ports: list[str], isolated: bool, sealed: bool
) -> dict[str, object]:
    """Orbit's chains in a gVisor sandbox's netstack, as :mod:`orbit.run.iptables` takes them.

    ``ORBIT_GATEWAY`` sends the fixed Gateway port to ``gateway_port``, when there is one.
    An isolated sandbox's ``ORBIT_HOST`` refuses every port of the Host's address but the
    episode's ``ports``, always; while it is sealed, ``ORBIT_SEAL`` refuses everything else
    it sends and ``ORBIT_INPUT`` drops what it did not ask for. Refused, a connection fails
    at once rather than waiting out the drop outside. ``FORWARD`` jumps too, for what a
    sandbox forwards between network namespaces of its own.
    """
    nat: dict[str, object] = {}
    if gateway_port:
        rule = {
            "dst": host_ip,
            "proto": "tcp",
            "dports": [SANDBOX_GATEWAY_PORT],
            "target": {"DNAT": f"{host_ip}:{gateway_port}"},
        }
        nat = {
            "chains": {iptables.GATEWAY_CHAIN: [rule]},
            "jumps": {"OUTPUT": [iptables.GATEWAY_CHAIN]},
        }
    confined: dict[str, object] = {}
    if isolated:
        episode: list[dict[str, object]] = []
        if ports:
            dports = [int(port) for port in ports]
            episode.append({"dst": host_ip, "proto": "tcp", "dports": dports, "target": "ACCEPT"})
        reject: list[dict[str, object]] = [
            {"proto": "tcp", "target": "REJECT_TCP_RESET"},
            {"target": "REJECT"},
        ]
        outward: list[dict[str, object]] = []
        inbound: list[dict[str, object]] = []
        if sealed:
            outward = [{"out": "lo", "target": "ACCEPT"}, *episode, *reject]
            inbound = [
                {"in": "lo", "target": "ACCEPT"},
                {"ctstate": ["ESTABLISHED", "RELATED"], "target": "ACCEPT"},
                {"target": "DROP"},
            ]
        chains = {
            "ORBIT_HOST": [*episode, *({"dst": host_ip} | refusal for refusal in reject)],
            "ORBIT_SEAL": outward,
            "ORBIT_INPUT": inbound,
        }
        outbound = ["ORBIT_HOST", "ORBIT_SEAL"]
        jumps = {"OUTPUT": outbound, "FORWARD": outbound, "INPUT": ["ORBIT_INPUT"]}
        confined = {"chains": chains, "jumps": jumps}
    return {"tables": {"nat": nat, "filter": confined}}


def set_netstack(container: str, state: dict[str, object]) -> list[str]:
    """The ``docker`` command that sets ``state`` in a sandbox's netstack.

    A privileged exec as root holds every capability there, ``CAP_NET_ADMIN`` among them,
    which a sandbox's own processes lack unless it runs a container engine, but
    ``CAP_NET_RAW`` only under ``runsc-net-raw``, which is why the rules are written by the
    engine's own writer rather than an iptables the image may not carry.
    """
    source = Path(iptables.__file__).read_text()
    python = guestd.PYTHON["linux"]
    return [
        "exec",
        "--privileged",
        "-u",
        "0",
        container,
        python,
        "-I",
        "-c",
        source,
        json.dumps(state),
    ]


def overlaid(files: str, mounts: Sequence[str]) -> list[str]:
    """The annotations that give a rootless daemon's Sandbox gVisor's own overlay of its root
    and of the volumes at ``mounts``, their file stores in the directory ``files`` of its disk
    (disk.py), whose size and free space Orbit's runsc reports as theirs."""
    return [f"dev.gvisor.flag.overlay2=all:dir={files}", f"{OVERLAID}={':'.join(mounts)}"]


#: The annotation listing, separated by colons, the mounts ``--overlay2=all`` overlays; the
#: rest, such as a container engine's storage, stay plain binds.
OVERLAID = "dev.gvisor.overlay2.mounts"
#: Orbit's quota passthrough FUSE server, which ships beside runsc and serves a rootless
#: daemon's Sandbox its disk, and how it runs, but the quota in MiB, the directory it serves
#: and its mount: the kernel checks permissions for every account in the Sandbox, setuid
#: programs and device nodes work, and it goes to the background once it is mounted.
PTQ = "ptq"
PTQ_FLAGS = ("-o", "allow_other,suid,dev", "--quota-mb")


#: Upper bound on exporting a Sandbox's upper layer, which writes all its files' data again.
EXPORT_SEC = 3600


#: Run as root on the framework's Python in a Sandbox whose first process is stopped, so
#: that it restarts nothing: ends every other process, as a machine's shutdown does, with
#: SIGTERM and, after 10 s, SIGKILL, so that a snapshot keeps no running state, such as an X
#: server's lock naming a process that a Sandbox booted from it gives another program. The
#: cluster Provider hands it to its worker for the same.
END_PROCESSES = """
import os, signal, time
def running():
    found = []
    for pid in os.listdir("/proc"):
        if pid.isdigit() and int(pid) not in (1, os.getpid()):
            try:
                with open(f"/proc/{pid}/stat") as stat:
                    if stat.read().rpartition(")")[2].split()[0] not in "ZX":
                        found.append(pid)
            except OSError:
                pass
    return found
for sent, seconds in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
    if not running():
        break
    os.kill(-1, sent)
    deadline = time.monotonic() + seconds
    while running() and time.monotonic() < deadline:
        time.sleep(0.05)
"""


def state_root(pid: int) -> str:
    """The directory in which the runsc that runs the sandbox whose process is ``pid`` keeps
    its state, as that process's command line names it (``--root``): the daemon's exec root
    holds it, ``runtime-runc/moby`` in it."""
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError as error:
        raise ProviderStartError(f"could not read gVisor's sandbox process: {error}") from None
    for index, arg in enumerate(argv):
        if arg.startswith(b"--root="):
            return os.fsdecode(arg.removeprefix(b"--root="))
        if arg == b"--root" and index + 1 < len(argv):
            return os.fsdecode(argv[index + 1])
    raise ProviderStartError(f"gVisor's sandbox process {pid} names no state directory (--root)")


async def export_upper[T](
    runsc: str, root: str, container_id: str, consume: Callable[[IO[bytes]], T], mount: str = ""
) -> T:
    """What ``consume`` makes of the upper layer of the root overlay of the sandbox
    ``container_id``, or of the overlay at ``mount``, as a tar (``runsc tar rootfs-upper``,
    ``--mount``, Orbit's): whiteouts as character devices
    0:0, opaque directories by their ``trusted.overlay.opaque`` attribute, hard and symbolic
    links, owners, modes and user attributes, sparse files whole.

    The Sentry writes the tar to the file runsc is given, the page cache of a file on the
    Host's disk charged to the sandbox's memory, so it writes into a pipe instead, which
    ``consume`` reads in a thread of its own: runsc, given the pipe, prints only a line of
    its own on its output. File operations in the sandbox wait while it writes; a sandbox
    paused first stays as it was."""
    read, write = os.pipe()
    try:
        process = await asyncio.create_subprocess_exec(
            runsc, "--root", root, "tar", "rootfs-upper", *(("--mount", mount) if mount else ()),
            "--file", f"/dev/fd/{write}", container_id,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            pass_fds=(write,),
        )  # fmt: skip
    except BaseException:
        os.close(read)
        raise
    finally:
        os.close(write)

    def reading() -> T:
        with open(read, "rb") as source:
            return consume(source)

    # The reader ends once runsc and the Sentry have closed the pipe, whatever runsc does.
    reader = asyncio.ensure_future(asyncio.to_thread(reading))
    try:
        async with asyncio.timeout(EXPORT_SEC):
            _, stderr = await process.communicate()
            done = await asyncio.gather(reader, return_exceptions=True)
    except BaseException:
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise
    failed = stderr.decode("utf-8", "replace").strip()
    read_error = done[0] if isinstance(done[0], BaseException) else None
    overlay = f"{container_id}'s {mount or 'root'}"
    if process.returncode:
        reading_failed = f"; reading it: {read_error}" if read_error else ""
        raise ProviderStartError(
            f"{runsc} could not export the upper layer of {overlay}: {failed}{reading_failed}"
        )
    if read_error is not None:
        raise ProviderStartError(
            f"could not read the upper layer of {overlay}: {read_error}"
        ) from read_error
    return done[0]  # type: ignore[return-value]
