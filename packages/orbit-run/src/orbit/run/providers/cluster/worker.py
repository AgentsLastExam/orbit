"""A job's Sandboxes, or the job that prepares an image for them. Copied to the cluster,
standard library only.

Orbit runs each episode in a job of its own, and this worker's ``supervise`` as its child on
the job's first node, where it holds Podman's private namespace and store; a step of its own
on every other node holds that node's. Each loads the image that node was seeded with. Each
Sandbox Orbit asks for runs as a job step of its own over the first nodes it spans, one task
on each, which Slurm holds to that Sandbox's CPUs, memory and GPUs on each; Orbit's control
commands run on its own node, and as steps that overlap it on the others. A Sandbox saved as
a snapshot is committed to the store of each of its nodes, where the next one boots from it.

Each node of a Sandbox has a disk of its own, of the size it may write there: a quota
passthrough FUSE (ptq, shipped with Orbit's runsc) of a directory of the store, which the
Sandbox's step runs in Podman's namespace. gVisor overlays its root and every volume but a
container engine's storage, with their file store on that disk, so ``df`` shows the disk on
each and a write past it fails with ENOSPC; a volume's lower is on the node's own
filesystem: what its image holds at its path, or a snapshot's layers in the store over that.
An engine's storage is a directory of the disk. No command of Podman's sees what gVisor's
overlays hold, so a save has gVisor write each upper layer out (``runsc tar``): the root's is
applied to a container of the same image that never runs, which is committed, and each
volume's is kept as a new layer of the store.

The nodes of a Sandbox that spans several share a network of their own: on each node a
router namespace, which only this worker enters, holds a WireGuard device to the other
nodes' routers and forwards between it and the Sandbox's own namespace only the group's
traffic, so nothing the Sandbox does to its own network reaches anything else. Each node
gets the node's InfiniBand HCAs, which gVisor's RDMA proxy drives, and the Sandbox's shared
directory, a directory of the shared file system at ``/shared``.

A preparation job pulls a Task's image, or builds it from its context, adds the framework
layer and saves the result to the shared cache, from which every job loads it.

The same operations serve a machine's own store outside any job, the rootless Podman
Provider's (``providers/podman``): Orbit runs its modes there itself, and nothing of this
file's holds a Sandbox it starts.
"""

from __future__ import annotations

import contextlib
import csv
import errno
import fcntl
import hashlib
import ipaddress
import json
import mmap
import os
import platform
import runpy
import select
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import IO, cast

# Where the workload manager delegates the job's cgroup rather than starting steps, as PBS,
# LSF and a Kubernetes Job's Pod do, the job stages its helper beside this script, which
# holds each Sandbox in a cgroup of its own there. Isolated Python does not import sibling
# modules, and guest-controlled directories never go on sys.path.
delegated = None

SANDBOXES = Path("sandboxes")
#: Below the job's directory: each node's store and runtime, by the node's Slurm name.
STORES = Path("stores")
#: Below a Sandbox's directory: one directory for each of its nodes, by its number there,
#: and what each node's router offers the others.
NODES, PEERS = "nodes", "peers"
#: The network of a Sandbox's nodes: node ``k`` is ``GROUP + str(k + 1)``. The interface
#: that carries it in the Sandbox, the router's end of it, and the router's tunnel.
GROUP, GROUP_INTERFACE, ROUTER_INTERFACE, TUNNEL = "10.214.0.", "peers", "peers-router", "wg0"
#: The nodes' network's MTU: with WireGuard's 80 bytes, a jumbo frame of 9000, well within
#: pasta's 65520; measured through pasta, 0.28 GB/s against 0.12 at the default 1420.
GROUP_MTU = 8920
#: Where every node of a Sandbox that spans several mounts its shared directory.
SHARED = "/shared"
#: How many files of the shared file system a copy, a removal or a measurement handles at
#: once: each waits for the server.
FILES_AT_ONCE = 32
#: How long a node waits for the others: their routers' keys, or their stores.
GROUP_TIMEOUT_SEC = 600
SNAPSHOT_REPOSITORY = "localhost/orbit-snapshot"
#: Measured: a chain of 200 commits, each booted from the one before, over a one-layer image.
#: A snapshot whose image stacks more is flattened to one.
MAX_LAYERS = 200
LOADED_REPOSITORY = "localhost/orbit-image"
#: Each allocation's Podman store on its node, below its configured directory.
STORE_PREFIX = "orbit-slurm-"
#: In each store, the ID of the job it belongs to.
OWNER = "job"
#: Where each store's runtime state has the short name Podman is given (``runroot``).
RUNROOT_LINKS = "/tmp"
#: Below each store: the volume layers its snapshots keep, and each Sandbox node's disk, a
#: quota passthrough FUSE (ptq) of a directory there, with its views' mount points.
LAYERS, DISKS = "v", "q"
#: Below each store: the network of each Sandbox that has no pasta's, by its ID
#: (:func:`lay_link`): its two namespaces, each kept by a mount, and the link's PID files.
LINKS = "n"
#: Such a Sandbox's link: its end and the other end, their MTU, pasta's own, the Sandbox's
#: address and its gateway's, and the address it asks for names, which passt forwards to
#: the machine's resolver, as Podman has pasta do.
LINK, LINK_OUTER, LINK_MTU = "eth0", "tap0", 65520
LINK_ADDRESS, LINK_GATEWAY, LINK_RESOLVER = "10.0.2.100", "10.0.2.2", "169.254.1.1"
#: How the bridge reads its end of the link (``packet(7)``): a ring of this many frames the
#: kernel fills, as the account cannot raise a socket's buffer past three frames of the MTU.
SOL_PACKET, PACKET_RX_RING, PACKET_VERSION, PACKET_IGNORE_OUTGOING = 263, 5, 10, 23
RING_FRAME, RING_FRAMES = 1 << 17, 256
#: What the bridge holds for passt, which takes frames slower than a Sandbox sends them.
BRIDGE_QUEUE = 16 << 20
#: What a socket of an interface that went down, or is gone, reports.
LINK_DOWN = (errno.ENETDOWN, errno.ENODEV, errno.ENXIO)
#: Copies a layer as a whole, its root's owner and mode included: reflinked where the
#: filesystem can.
COPY = (
    'cp -a --reflink=auto "$1"/. "$2"/ '
    '&& chown --reference="$1" "$2" && chmod --reference="$1" "$2"'
)
#: How each Sandbox node's ptq runs: in the foreground, a child of the step that lays the
#: disk, which keeps its pid and log; its mount keeps setuid bits and devices, as a disk does.
PTQ = ["--foreground", "-o", "allow_other,suid,dev"]
#: How ``runsc tar`` writes out the upper layer of gVisor's overlay of a mount, by its path;
#: and the annotation of Orbit's runsc that names, separated by colons, the mounts gVisor
#: overlays, the root's aside: a container engine's storage and ``/shared`` stay plain.
MOUNT_UPPER = ["rootfs-upper", "--mount"]
OVERLAID = "dev.gvisor.overlay2.mounts"
#: How tar keeps a layer's owners, its engine's whiteouts and its extended attributes.
TAR = ["tar", "--xattrs", "--xattrs-include=user.*", "--numeric-owner"]
#: How an archive of gVisor's names an extended attribute (a PAX record of its header), and
#: the ones that mark a directory of an overlay's upper layer opaque, hiding what the layers
#: below hold there.
XATTR = "SCHILY.xattr."
OPAQUE = ("trusted.overlay.opaque", "user.overlay.opaque")
#: How much of a file is read at once as an archive is applied: a run of zeros this long is
#: left a hole.
CHUNK = 1 << 20
_ZEROS = bytes(CHUNK)
#: The proxies Podman gives a build's ``RUN`` steps from its own environment, in either case
#: (``config.ProxyEnv`` of containers/common, less ``no_proxy``, which names no proxy).
PROXIES = ("http_proxy", "https_proxy", "ftp_proxy")


def output(*argv: str) -> str:
    return subprocess.check_output(argv, text=True).strip()


def job_nodes() -> list[str]:
    """The job's nodes, in the order Slurm lists them: a Sandbox of ``n`` spans the first."""
    if delegated is not None:
        return [delegated.node]
    return output("scontrol", "show", "hostnames", os.environ["SLURM_JOB_NODELIST"]).split()


def this_node() -> str:
    return delegated.node if delegated is not None else os.environ["SLURMD_NODENAME"]


def node_store() -> dict[str, str]:
    """This node's store and runtime, which the step that holds them recorded."""
    return json.loads(Path(STORES / f"{this_node()}.json").read_text())


def appeared(path: Path) -> bool:
    """Whether ``path``, which another node may have just made, exists: as an NFS client
    trusts a cached listing of a directory, its directory is listed first."""
    try:
        os.listdir(path.parent)
    except OSError:
        return False
    return path.exists()


def node_address() -> str:
    """The address Slurm reaches this node at, which the other nodes reach it at too."""
    shown = output("scontrol", "show", "node", "-o", this_node())
    fields = dict(part.partition("=")[::2] for part in shown.split() if "=" in part)
    return socket.gethostbyname(fields.get("NodeAddr") or this_node())


def infiniband(root: Path = Path("/sys/class/infiniband")) -> list[str]:
    """The node's verbs devices of HCAs with an active InfiniBand port: never an Ethernet
    one, whose RoCE traffic would leave by the node's own network."""
    found = []
    for hca in sorted(root.glob("*")):
        if any(
            read(port / "link_layer") == "InfiniBand" and read(port / "state").endswith("ACTIVE")
            for port in (hca / "ports").glob("*")
        ):
            found.extend(
                "/dev/infiniband/" + verbs.name
                for verbs in sorted((hca / "device" / "infiniband_verbs").glob("uverbs*"))
            )
    return found


def write(path: Path | str, value: object) -> None:
    path = Path(path)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value))
    temporary.replace(path)


def read(path: Path | str) -> str:
    try:
        return Path(path).read_text().strip()
    except FileNotFoundError:
        return ""


def devices() -> list[dict[str, object]]:
    rows = output(
        "nvidia-smi",
        "--query-gpu=uuid,name,driver_version,memory.total",
        "--format=csv,noheader,nounits",
    )
    return [
        dict(id=uuid, model=name, driver_version=driver, memory_total_mb=int(memory))
        for uuid, name, driver, memory in csv.reader(rows.splitlines(), skipinitialspace=True)
    ]


def podman_program() -> str:
    """The job's Podman (use_podman), or a machine's own store's."""
    return os.environ.get("ORBIT_PODMAN", "podman")


def podman(directory: str) -> list[str]:
    # All steps in this job share its pause process. Concurrent jobs on the same node
    # must never use the submitting UID's common pause PID, lock or mount namespace.
    xdg = Path(directory) / "xdg"
    xdg.mkdir(mode=0o700, exist_ok=True)
    os.environ["XDG_RUNTIME_DIR"] = str(xdg)
    os.environ["TMPDIR"] = directory
    # Leave USER alone for srun: another node may expand $USER in its store path.
    command = [podman_program(), *store_options(directory)]
    overrides = []
    if home := os.environ.get("ORBIT_PODMAN_HOME"):
        # Podman 5 reads ~/.config/containers/policy.json even with XDG_CONFIG_HOME set.
        overrides.append(f"HOME={home}")
        if "DOCKER_CONFIG" not in os.environ:
            overrides.append(f"DOCKER_CONFIG={Path.home() / '.docker'}")
    uid = str(os.getuid())
    if os.environ.get("USER") != uid and numeric_subids(os.environ.get("USER", ""), uid):
        overrides.append(f"USER={uid}")
    return ["env", *overrides, *command] if overrides else command


def numeric_subids(name: str, uid: str) -> bool:
    """Static Podman cannot look up an SSSD account in /etc/passwd. Give it the UID
    as USER only where that names both ranges and the account's name does not."""
    owners = {name, uid}
    try:
        for table in ("/etc/subuid", "/etc/subgid"):
            with Path(table).open(errors="replace") as rows:
                owners.intersection_update(row.partition(":")[0] for row in rows if ":" in row)
            if uid not in owners:
                return False
    except OSError:
        return False
    return name not in owners


def use_podman(given: dict[str, object]) -> None:
    """Run the Podman a job's ``podman.json`` gives, with Orbit's configuration of it: its
    ``program`` and the ``environment`` that names the configuration's files, first on
    ``PATH`` the directory of its helpers. A site's own override of Podman's configuration,
    which the job's environment may name, is dropped, as what it sets, such as the scheduler's
    variables, would reach every Sandbox."""
    program = str(given["program"])
    os.environ.pop("CONTAINERS_CONF_OVERRIDE", None)
    os.environ.update(dict(given["environment"]))  # type: ignore[call-overload]
    os.environ["ORBIT_PODMAN"] = program
    path = os.environ.get("PATH", "")
    os.environ["PATH"] = os.pathsep.join([str(Path(program).parent), *path.split(os.pathsep)])


def store_options(directory: str) -> list[str]:
    """Podman's options that keep its store, its runtime state and its temporary files in
    ``directory``, whatever its configuration says; its runtime state by a short name."""
    return [
        "--root",
        directory + "/root",
        "--runroot",
        runroot(directory),
        "--tmpdir",
        directory + "/libpod",
        "--volumepath",
        directory + "/volumes",
        # Else Podman binds its overlay directory over itself, privately, and a disk laid over
        # a container's layer below it vanishes from what the runtime sees.
        "--storage-opt",
        "overlay.skip_mount_home=true",
    ]


def runroot(directory: str) -> str:
    """The store ``directory``'s runtime state, its ``run``, by the short name Podman is
    given: a symbolic link in /tmp named by a hash of the store's path, made again wherever
    it is gone. Podman 4 refuses a runroot longer than 50 characters, and its database,
    which records the runroot, compares it through links, so a store an earlier Orbit made,
    whose database names its ``run``, keeps it."""
    target = os.path.join(os.path.abspath(directory), "run")
    link = runroot_link(directory)
    os.makedirs(target, mode=0o700, exist_ok=True)
    try:
        found = os.lstat(link)
    except FileNotFoundError:
        found = None
    if found is not None:
        # In Podman's namespace the account is root, and its own files are root's.
        if found.st_uid != os.getuid():
            raise RuntimeError(
                f"{link}, the short name of the Podman store {directory}'s runtime state, "
                "belongs to another account"
            )
        if stat.S_ISLNK(found.st_mode) and os.readlink(link) == target:
            return link
        if stat.S_ISDIR(found.st_mode):
            # One a Podman command made while the link was gone, as /tmp's cleaning removes.
            shutil.rmtree(link, ignore_errors=True)
    partial = f"{link}.{os.getpid()}"
    with contextlib.suppress(FileNotFoundError):
        os.unlink(partial)
    os.symlink(target, partial)
    os.replace(partial, link)
    return link


def runroot_link(directory: str) -> str:
    digest = hashlib.sha256(os.path.abspath(directory).encode()).hexdigest()
    return os.path.join(RUNROOT_LINKS, "orbit-run-" + digest[:16])


def forget_runroot(directory: str) -> None:
    """Remove what is at the name of the store ``directory``'s runtime state, if it is this
    account's: once the store is gone."""
    link = runroot_link(directory)
    with contextlib.suppress(FileNotFoundError):
        found = os.lstat(link)
        if found.st_uid == os.getuid():
            if stat.S_ISDIR(found.st_mode):
                shutil.rmtree(link, ignore_errors=True)
            else:
                os.unlink(link)


def container(index: str) -> str:
    return "sandbox-" + index


def layer_id(index: str, number: int) -> str:
    """A layer's name, unique beyond its allocation, whose snapshot another may load."""
    return f"{Path.cwd().name.removeprefix('orbit-')[:6]}.{index}.{number}"


def lay_disk(directory: str, request: dict[str, object]) -> dict[str, object]:
    """In Podman's namespace: make a Sandbox node's disk, a quota passthrough FUSE (ptq) of a
    directory of the store, which this process's step runs, so that the page cache it writes
    is charged to the Sandbox, and the source of each of its volumes. gVisor overlays every
    volume but a container engine's storage, with its file store on the disk, over a lower on
    the Host's own filesystem, never the disk: for a fresh volume, what the image holds at its
    path, or nothing; from a snapshot's ``stacks``, its layers in the store over what the image
    ``fill`` held there, a read-only overlay of them where there are several. An engine's
    storage, which an inner engine needs plain, is a directory of the disk, filled from the
    image or copied from its snapshot's layer. The disk is sized once, for its room and what it
    copies on (``storage.disk_mb``). Its volumes, each with its source on the Host, and ptq's
    pid."""
    store = Path(directory)
    disk = store / DISKS / str(request["id"])
    command = podman(directory)
    image = str(request["image"])
    fill = str(request.get("fill") or image)
    declared = json.loads(
        output(*command, "image", "inspect", "-f", "{{json .Config.Volumes}}", image) or "null"
    )
    engines = list(request["engines"])  # type: ignore[call-overload]
    if engines and request.get("deviceless"):
        raise RuntimeError("nested container storage requires the ptq disk")
    stacks: dict[str, dict[str, object]] | None = request["stacks"]  # type: ignore[assignment]
    if request.get("single_overlay"):
        # runsc caps each overlay independently. Keep candidates and image VOLUMEs
        # in the single root overlay. Separate verifiers receive copied artifacts.
        if stacks:
            raise RuntimeError("cannot import independent volume overlays on this Worker")
        declared = {}
        stacks = {}
    roots = {
        each: output(*command, "image", "mount", each) for each in dict.fromkeys([image, fill])
    }
    root = roots[image]
    try:
        plan: list[dict[str, object]] = []
        for path, stack in (stacks or {}).items():
            layers = list(stack["layers"])  # type: ignore[call-overload]
            if stack["kind"] != "engine":
                below = [from_layers(store, roots[fill]) + path] if stack["fill"] else []
                plan.append(dict(stack, path=path, image=fill, lowers=[*layers, *below]))
            elif path in engines:
                plan.append(dict(path=path, kind="engine", source=str(store / LAYERS / layers[0])))
        if stacks is None:
            for path in directories_in(root, list(request["volumes"])):  # type: ignore[call-overload]
                plan.append(
                    dict(path=path, kind="candidate", layers=[], fill=True, image=image,
                         lowers=[root + path])
                )  # fmt: skip
        mounted = {each["path"] for each in plan}
        for path in sorted(declared or {}):
            if path not in mounted and path not in engines:
                filled = bool(directories_in(root, [path]))
                lowers = [root + path] if filled else []
                plan.append(
                    dict(
                        path=path, kind="volume", layers=[], fill=filled, image=image, lowers=lowers
                    )
                )
        for path in engines:
            if path not in mounted:
                source = root + path if directories_in(root, [path]) else ""
                plan.append(dict(path=path, kind="engine", source=source))
        extra = sum(
            int(output("du", "-s", "-B1M", str(each["source"])).split()[0])
            for each in plan
            if each.get("source")
        )
        free = shutil.disk_usage(directory).free >> 20
        if free < int(request["reserve_mb"]):  # type: ignore[call-overload]
            raise RuntimeError(str(request["full"]).format(path=directory, free_mb=free))
        (disk / "src").mkdir(parents=True)
        (disk / "mnt").mkdir()
        if request.get("deviceless"):
            # No /dev/fuse for ptq: the disk is the directory itself, bound where ptq would
            # serve it, and gVisor's overlay holds what is written there to its size
            # (:func:`creating`).
            subprocess.run(["mount", "--bind", f"{disk}/src", f"{disk}/mnt"], check=True)
            server_pid = 0
        else:
            quota = int(request["disk_mb"]) + extra + extra // int(request["share"])  # type: ignore[call-overload]
            with (disk / "ptq.log").open("wb") as log:
                server = subprocess.Popen(
                    [str(request["ptq"]), *PTQ, "--quota-mb", str(quota), f"{disk}/src",
                     f"{disk}/mnt"],
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    start_new_session=True,
                )  # fmt: skip
            deadline = time.monotonic() + 30
            while not os.path.ismount(disk / "mnt"):
                if server.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError(
                        "the Sandbox's disk did not mount: " + read(disk / "ptq.log")
                    )
                time.sleep(0.05)
            server_pid = server.pid
        for part in ("store", "volumes"):
            (disk / "mnt" / part).mkdir()
        mounts = []
        for number, each in enumerate(plan):
            lowers = list(each.pop("lowers", []))  # type: ignore[call-overload]
            if each["kind"] == "engine":
                source = disk / "mnt" / "volumes" / str(number)
                source.mkdir()
                if copied := each.pop("source"):
                    subprocess.run(["sh", "-c", COPY, "sh", str(copied), str(source)], check=True)
            else:
                source = disk / str(number)
                source.mkdir()
                if len(lowers) == 1:
                    # A layer, by its name in the store, or what the image holds.
                    lower = os.path.join(store / LAYERS, lowers[0])
                    subprocess.run(["mount", "--bind", lower, str(source)], check=True)
                elif lowers:
                    # Each by its path from the layers' directory (``from_layers``).
                    subprocess.run(
                        ["mount", "-t", "overlay", "overlay", "-o",
                         f"ro,userxattr,lowerdir={':'.join(lowers)}", str(source)],
                        cwd=store / LAYERS, check=True,
                    )  # fmt: skip
            mounts.append(dict(each, source=str(source), number=number))
        return dict(mounts=mounts, server=server_pid)
    finally:
        for each in roots:
            subprocess.run(
                [*command, "image", "unmount", each], check=False, stdout=subprocess.DEVNULL
            )


def from_layers(store: Path, directory: str) -> str:
    """``directory`` of the store, as an image's mount, by its path from the store's layers,
    from where an overlay of them is mounted: where mount uses the kernel's new mount API, an
    overlay's ``lowerdir`` holds 255 bytes, which the store's own path is not to take."""
    return os.path.relpath(os.path.realpath(directory), os.path.realpath(store / LAYERS))


def hand_over(directory: str, request: dict[str, object]) -> dict[str, dict[str, object]]:
    """In Podman's namespace, once a Sandbox node's container is gone: each of its volumes' new
    layer, which its snapshot keeps over the layers below it: an overlaid volume's upper layer,
    which gVisor wrote out into the store as it was saved (``keep``), or, where its stack would
    reach ``max_layers``, the whole of what it held copied into one; an engine's storage, its
    directory of the disk, moved into the store uncopied. Each volume's stack, by path."""
    store = Path(directory)
    disk = store / DISKS / str(request["id"])
    (store / LAYERS).mkdir(exist_ok=True)
    stacks = {}
    for each in request["mounts"]:  # type: ignore[attr-defined]
        number, layers = each["number"], list(each.get("layers") or [])
        layer = layer_id(str(request["id"]), number)
        if each["kind"] == "engine":
            os.rename(disk / "src" / "volumes" / str(number), store / LAYERS / layer)
        elif (layers or each["fill"]) and len(layers) + 1 + each["fill"] > int(
            request["max_layers"]  # type: ignore[call-overload]
        ):
            # What the Sandbox saw at the volume: the layers below and over them its own.
            seen = disk / f"{number}.seen"
            seen.mkdir()
            os.rename(store / LAYERS / layer, store / LAYERS / f"{layer}.top")
            lowers = [f"{layer}.top", *layers]
            command = podman(directory)
            if each["fill"]:
                root = output(*command, "image", "mount", each["image"])
                lowers.append(from_layers(store, root) + each["path"])
            subprocess.run(
                ["mount", "-t", "overlay", "overlay", "-o",
                 f"ro,userxattr,lowerdir={':'.join(lowers)}", str(seen)],
                cwd=store / LAYERS, check=True,
            )  # fmt: skip
            (store / LAYERS / layer).mkdir()
            subprocess.run(
                ["sh", "-c", COPY, "sh", str(seen), f"{store}/{LAYERS}/{layer}"], check=True
            )
            subprocess.run(["umount", str(seen)], check=True)
            if each["fill"]:
                subprocess.run(
                    [*command, "image", "unmount", each["image"]],
                    check=False, stdout=subprocess.DEVNULL,
                )  # fmt: skip
            subprocess.run(
                ["rm", "-rf", "--one-file-system", f"{store}/{LAYERS}/{layer}.top"], check=True
            )
            stacks[each["path"]] = dict(kind=each["kind"], layers=[layer], fill=False)
            continue
        stacks[each["path"]] = dict(
            kind=each["kind"], layers=[layer, *layers], fill=each.get("fill", False)
        )
    return stacks


def unmount_below(directory: str | Path) -> None:
    """Detach every mount below ``directory``, the deepest first. findmnt decodes paths,
    including mountinfo escapes."""
    root = Path(directory).resolve()
    table = json.loads(output("findmnt", "--json", "--list", "--output", "TARGET"))
    mounts = (Path(entry["target"]) for entry in table["filesystems"])
    for path in sorted((p for p in mounts if p.is_relative_to(root)), reverse=True):
        subprocess.run(["umount", "-l", "--", str(path)], check=True)


def unlay(directory: str, name: str) -> None:
    """In Podman's namespace: unmount a Sandbox node's views and its disk, which ends its ptq,
    and remove what the disk held, less what its snapshot took."""
    disk = Path(directory) / DISKS / name
    if disk.is_dir():
        unmount_below(disk)
        subprocess.run(["rm", "-rf", "--one-file-system", "--", str(disk)], check=True)


def load_layers(command: list[str], directory: str, archives: dict[str, str]) -> None:
    """Unpack a written-out snapshot's volume layers, below the cache, into the store, but
    those it holds: snapshots of one Sandbox share the layers of the one it booted from. Each
    is unpacked beside its place and renamed there, so a layer the store holds is whole."""
    root = Path(directory) / LAYERS
    if archives:
        root.mkdir(parents=True, exist_ok=True)
    for layer, archive in archives.items():
        if (root / layer).exists():
            continue
        unpacked = tempfile.mkdtemp(dir=root, prefix=".")
        try:
            subprocess.run(
                [*command, "unshare", *TAR, "-xf", str(Path.cwd().parent / archive),
                 "-C", unpacked],
                check=True,
            )  # fmt: skip
            # Not where another process of the store unpacked it meanwhile.
            with contextlib.suppress(OSError):
                os.rename(unpacked, root / layer)
        finally:
            if os.path.lexists(unpacked):
                subprocess.run([*command, "unshare", "rm", "-rf", "--", unpacked], check=False)
        if not (root / layer).is_dir():
            raise RuntimeError(f"could not unpack the volume layer {layer}")


def in_namespace(command: list[str], mode: str, *args: str) -> str:
    """Run this file's ``mode`` in Podman's namespace, where its mounts and owners are; its
    output."""
    return output(*command, "unshare", sys.executable, "-I", __file__, mode, *args)


def directories_in(root: str, paths: list[str]) -> list[str]:
    """Which of the absolute ``paths`` are directories below ``root``, with no link on their
    way."""
    found = []
    for path in paths:
        current = root
        for part in Path(path).parts[1:]:
            current = os.path.join(current, part)
            try:
                if not stat.S_ISDIR(os.lstat(current).st_mode):
                    break
            except OSError:
                break
        else:
            found.append(path)
    return found


def account(directory: str, image: str, user: str) -> str:
    """In Podman's namespace: ``user``'s uid and gid in ``image``, read from its own
    ``/etc/passwd``."""
    command = podman(directory)
    root = output(*command, "image", "mount", image)
    try:
        passwd = Path(root, "etc", "passwd")
        if not directories_in(root, ["/etc"]) or passwd.is_symlink():
            raise RuntimeError("the image's /etc/passwd is no file of its own")
        for line in passwd.read_text().splitlines():
            fields = line.split(":")
            if len(fields) > 3 and fields[0] == user:
                return f"{fields[2]}:{fields[3]}"
    finally:
        subprocess.run(
            [*command, "image", "unmount", image], check=False, stdout=subprocess.DEVNULL
        )
    raise RuntimeError(f"the image has no account {user}")


def listing(
    root: Path, pool: ThreadPoolExecutor, *, restore: bool = True
) -> list[tuple[Path, os.stat_result]]:
    """Every entry below ``root`` and its own status, breadth-first, many directories listed
    at once, on ``root``'s file system alone: no link is followed, and an entry that goes
    meanwhile is left out. A directory its owner may not list or search is opened for the
    walk and, with ``restore``, given its mode back after it."""
    device = os.lstat(root).st_dev
    opened: list[tuple[Path, int]] = []

    def entries(directory: Path) -> list[tuple[Path, os.stat_result]]:
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            found = []
            for entry in os.scandir(descriptor):
                with contextlib.suppress(FileNotFoundError):
                    found.append((directory / entry.name, entry.stat(follow_symlinks=False)))
            return found
        finally:
            os.close(descriptor)

    def scan(directory: Path) -> list[tuple[Path, os.stat_result]]:
        try:
            return entries(directory)
        except PermissionError:
            # A directory, as no link opens without O_NOFOLLOW failing otherwise.
            mode = os.lstat(directory).st_mode
            os.chmod(directory, mode | stat.S_IRWXU)
            opened.append((directory, stat.S_IMODE(mode)))
            return entries(directory)
        except (FileNotFoundError, NotADirectoryError):
            return []

    found: list[tuple[Path, os.stat_result]] = []
    pending = [pool.submit(scan, root)]
    try:
        while pending:
            level, pending = pending, []
            for future in level:
                for path, status in future.result():
                    found.append((path, status))
                    if stat.S_ISDIR(status.st_mode) and status.st_dev == device:
                        pending.append(pool.submit(scan, path))
    finally:
        for directory, mode in reversed(opened) if restore else ():
            with contextlib.suppress(FileNotFoundError):
                os.chmod(directory, mode)
    return found


def copy_tree(source: str, destination: str) -> None:
    """Copy a Sandbox's shared directory, on the shared file system, whole: modes, times,
    links and hard links, as the account that owns every file there. On a network file
    system each file waits for the server, so many go at once."""
    src, dst = Path(source), Path(destination)
    with ThreadPoolExecutor(FILES_AT_ONCE) as pool:
        entries = listing(src, pool)
        dst.mkdir(mode=0o700)
        directories = [(path, status) for path, status in entries if stat.S_ISDIR(status.st_mode)]
        depth = {path: len(path.relative_to(src).parts) for path, _ in directories}
        for level in sorted(set(depth.values())):
            list(pool.map(lambda path: (dst / path.relative_to(src)).mkdir(),
                          [path for path in depth if depth[path] == level]))  # fmt: skip
        first: dict[tuple[int, int], Path] = {}
        linked: list[tuple[Path, Path]] = []
        placed: list[tuple[Path, os.stat_result]] = []
        for path, status in entries:
            if stat.S_ISREG(status.st_mode) and status.st_nlink > 1:
                key = (status.st_dev, status.st_ino)
                if key in first:
                    linked.append((first[key], path))
                    continue
                first[key] = path
            if not stat.S_ISDIR(status.st_mode):
                placed.append((path, status))

        def place(item: tuple[Path, os.stat_result]) -> None:
            path, status = item
            target = dst / path.relative_to(src)
            if stat.S_ISREG(status.st_mode):
                try:
                    shutil.copyfile(path, target)
                except PermissionError:
                    os.chmod(path, status.st_mode | stat.S_IRUSR)
                    shutil.copyfile(path, target)
                    os.chmod(path, status.st_mode)
                os.chmod(target, stat.S_IMODE(status.st_mode))
            elif stat.S_ISLNK(status.st_mode):
                os.symlink(os.readlink(path), target)
            elif stat.S_ISFIFO(status.st_mode):
                os.mkfifo(target, stat.S_IMODE(status.st_mode))
            else:
                return  # A socket or device, which only lives with its process or node.
            os.utime(target, ns=(status.st_atime_ns, status.st_mtime_ns), follow_symlinks=False)

        list(pool.map(place, placed))
        for existing, path in linked:
            os.link(dst / existing.relative_to(src), dst / path.relative_to(src))
        for path, status in sorted(directories, key=lambda item: -depth[item[0]]):
            target = dst / path.relative_to(src)
            os.chmod(target, stat.S_IMODE(status.st_mode))
            os.utime(target, ns=(status.st_atime_ns, status.st_mtime_ns))
        root = os.stat(src)
        os.chmod(dst, stat.S_IMODE(root.st_mode))


def remove_tree(path: str) -> None:
    """Remove a directory of the shared file system whole, many files at once."""
    root = Path(path)
    if not root.exists():
        return

    def gone(remove: Callable[[Path], object], each: Path) -> None:
        with contextlib.suppress(FileNotFoundError):
            remove(each)

    with ThreadPoolExecutor(FILES_AT_ONCE) as pool:
        entries = listing(root, pool, restore=False)
        # Each directory's entries go only where its owner may change it.
        locked = [
            (path, status.st_mode)
            for path, status in [(root, root.stat()), *entries]
            if stat.S_ISDIR(status.st_mode) and status.st_mode & stat.S_IRWXU != stat.S_IRWXU
        ]
        list(pool.map(lambda item: os.chmod(item[0], item[1] | stat.S_IRWXU), locked))
        files = [path for path, status in entries if not stat.S_ISDIR(status.st_mode)]
        list(pool.map(lambda each: gone(Path.unlink, each), files))
        depth: dict[int, list[Path]] = {}
        for each, status in entries:
            if stat.S_ISDIR(status.st_mode):
                depth.setdefault(len(each.relative_to(root).parts), []).append(each)
        for level in sorted(depth, reverse=True):
            list(pool.map(lambda each: gone(os.rmdir, each), depth[level]))
    gone(os.rmdir, root)


def _remove(path: str) -> None:
    """Remove what ``path`` names, a directory with all it holds, without following a link."""
    try:
        status = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(status.st_mode):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def _write_sparse(source: IO[bytes], path: str, size: int) -> None:
    """Write a file of ``size`` bytes from ``source``, leaving every run of zeros of a
    :data:`CHUNK` a hole, as an archive writes a sparse file whole."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        while chunk := source.read(CHUNK):
            if chunk == _ZEROS[: len(chunk)]:
                os.lseek(fd, len(chunk), os.SEEK_CUR)
                continue
            view = memoryview(chunk)
            while view:
                view = view[os.write(fd, view) :]
        os.ftruncate(fd, size)
    finally:
        os.close(fd)


def apply_upper(stream: IO[bytes], root: str, *, layer: bool = False) -> None:
    """Apply an archive of an overlay's upper layer, as gVisor writes one, to ``root``, the
    mount of a container's root, whose overlay records each change itself: a whiteout, a
    device of number 0, 0, removes what the layers below hold at its path, and an opaque
    directory replaces theirs whole. gVisor's tmpfs makes every whiteout a link of one
    device, so its archive names each after the first a hard link to that one. Owners, modes,
    extended attributes other than ``trusted.``'s, times, links and holes are kept; a device
    or socket, which only lives with its machine, is not. Each entry must lie in a directory
    the archive named before it, so that nothing reaches past ``root`` through a link. As a
    ``layer``, ``root`` an empty directory that a read-only overlay stacks, the archive is
    kept as an overlay's upper layer: a whiteout a device 0, 0 of its own, and an opaque
    directory marked so (``user.overlay.opaque``)."""
    directories, whiteouts, made = {"."}, set(), set()
    times: list[tuple[str, float]] = []
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for member in archive:
            name = os.path.normpath(member.name)
            if os.path.isabs(name) or ".." in name.split("/"):
                raise ValueError(f"the archive names {member.name!r}")
            if name == ".":
                if layer:  # The volume's root, which a layer on top of a stack gives the view.
                    os.lchown(root, member.uid, member.gid)
                    os.chmod(root, member.mode)
                continue  # A container's root keeps the image's.
            if (os.path.dirname(name) or ".") not in directories:
                raise ValueError(f"{member.name!r} lies in no directory the archive names")
            if name in directories or name in made or name in whiteouts:
                # A directory named again as a link would lead what follows out of ``root``.
                raise ValueError(f"the archive names {member.name!r} twice")
            path = os.path.join(root, name)
            linked = os.path.normpath(member.linkname) if member.islnk() else None
            if (member.ischr() and member.devmajor == member.devminor == 0) or linked in whiteouts:
                whiteouts.add(name)
                _remove(path)
                if layer:
                    os.mknod(path, stat.S_IFCHR, os.makedev(0, 0))
                continue
            xattrs = {
                key.removeprefix(XATTR): value.encode("utf-8", "surrogateescape")
                for key, value in member.pax_headers.items()
                if key.startswith(XATTR)
            }
            if member.isdir():
                try:
                    found: os.stat_result | None = os.lstat(path)
                except FileNotFoundError:
                    found = None
                opaque = any(xattrs.get(key) == b"y" for key in OPAQUE)
                if opaque or found is None or not stat.S_ISDIR(found.st_mode):
                    _remove(path)
                    os.mkdir(path, 0o700)
                directories.add(name)
                times.append((path, member.mtime))
            else:
                _remove(path)
                if member.isreg():
                    _write_sparse(archive.extractfile(member), path, member.size)  # type: ignore[arg-type]
                elif member.issym():
                    os.symlink(member.linkname, path)
                elif member.islnk() and linked in made:
                    os.link(os.path.join(root, linked), path, follow_symlinks=False)
                    made.add(name)
                    continue
                elif member.isfifo():
                    os.mkfifo(path, 0o600)
                else:
                    continue
                made.add(name)
            os.lchown(path, member.uid, member.gid)
            if not member.issym():
                os.chmod(path, member.mode)
            for key, value in xattrs.items():
                if not key.startswith("trusted."):
                    with contextlib.suppress(OSError):
                        os.setxattr(path, key, value, follow_symlinks=False)
            if layer and member.isdir() and any(xattrs.get(key) == b"y" for key in OPAQUE):
                os.setxattr(path, OPAQUE[1], b"y")
            if not member.isdir():
                os.utime(path, ns=(int(member.mtime * 1e9),) * 2, follow_symlinks=False)
        # What may follow the archive's end, which gVisor writes until it is read.
        while stream.read(CHUNK):
            pass
    for path, mtime in reversed(times):
        os.utime(path, ns=(int(mtime * 1e9),) * 2)


def state_root(sentry: int) -> str:
    """Where runsc keeps the state of the Sandbox whose Sentry is the process ``sentry``, which
    Podman's runtime named it as it started the Sandbox."""
    arguments = Path(f"/proc/{sentry}/cmdline").read_bytes().split(b"\0")
    for number, argument in enumerate(arguments):
        if argument.startswith(b"--root="):
            return os.fsdecode(argument.removeprefix(b"--root="))
        if argument == b"--root" and number + 1 < len(arguments):
            return os.fsdecode(arguments[number + 1])
    raise RuntimeError(f"the Sentry {sentry} names no state directory")


def _written_out(argv: list[str], apply: Callable[[IO[bytes]], None]) -> None:
    """Run ``argv``, a ``runsc tar`` of what a paused Sandbox holds, with ``--file`` a pipe that
    ``apply`` reads as it streams."""
    reading, writing = os.pipe()
    with tempfile.TemporaryFile() as said:
        # runsc prints what it does on its output, so the archive goes to a pipe of its own.
        writer = subprocess.Popen(
            [*argv[:-1], "--file", f"/dev/fd/{writing}", argv[-1]],
            pass_fds=(writing,), stdin=subprocess.DEVNULL, stdout=said, stderr=said,
        )  # fmt: skip
        os.close(writing)
        failed: Exception | None = None
        try:
            with os.fdopen(reading, "rb") as stream:
                apply(stream)
        except Exception as error:
            # Its reader gone, gVisor's writing fails too.
            failed = error
        try:
            writer.wait(timeout=60)
        except subprocess.TimeoutExpired:
            writer.kill()
            writer.wait()
        if writer.returncode:
            said.seek(0)
            raise RuntimeError(
                "gVisor did not write the Sandbox's disk out: "
                + said.read().decode(errors="replace")[-2000:]
            ) from failed
        if failed is not None:
            raise failed


def keep(
    directory: str, holder: str, runsc: str, root: str, sandbox: str, exports: str = "[]"
) -> None:
    """In Podman's namespace, the Sandbox ``sandbox`` paused: what it holds in its root's
    overlay, as gVisor writes it out, applied as it streams to the root of the container
    ``holder``, of the image it booted from, through its mount; and the upper layer of each
    of its overlaid volumes, by its path in ``exports``, kept as a new layer of the store."""
    command = podman(directory)
    mounted = output(*command, "mount", holder)
    tar = [runsc, "--root", root, "tar"]
    try:
        _written_out([*tar, "rootfs-upper", sandbox], lambda stream: apply_upper(stream, mounted))
        for path, layer in json.loads(exports):
            target = Path(directory) / LAYERS / layer
            target.mkdir(parents=True)
            _written_out(
                [*tar, *MOUNT_UPPER, path, sandbox],
                lambda stream, target=target: apply_upper(stream, str(target), layer=True),
            )
    finally:
        subprocess.run([*command, "umount", holder], check=False, stdout=subprocess.DEVNULL)


def lay_link(directory: str, name: str) -> None:
    """In Podman's namespace: the network of a Sandbox on a machine without ``/dev/net/tun``,
    which pasta cannot make. A network namespace of the store's own, kept by a mount as
    ``ip netns`` keeps one, with a loopback and one end of a link; the other end is in a
    second namespace, which has no other interface and so leads nowhere. That end is down:
    nothing leaves the Sandbox until :func:`open_link` carries its frames out."""
    box = Path(directory) / LINKS / name
    box.mkdir(parents=True)
    inner, outer = str(box / "sandbox"), str(box / "outer")
    for path in (inner, outer):
        Path(path).touch()
        subprocess.run(["unshare", f"--net={path}", "true"], check=True)
    subprocess.run(
        ["nsenter", f"--net={outer}", "ip", "link", "add", LINK_OUTER, "mtu", str(LINK_MTU),
         "type", "veth", "peer", "name", LINK, "mtu", str(LINK_MTU), "netns", inner],
        check=True,
    )  # fmt: skip
    for argv in (
        ["link", "set", "lo", "up"],
        ["link", "set", LINK, "up"],
        ["addr", "add", f"{LINK_ADDRESS}/24", "dev", LINK],
        # On the link whatever its state: its other end is down.
        ["route", "add", "default", "via", LINK_GATEWAY, "dev", LINK, "onlink"],
    ):
        subprocess.run(["nsenter", f"--net={inner}", "ip", *argv], check=True)


def unlay_link(directory: str, name: str) -> None:
    """In Podman's namespace: remove a Sandbox's link and its namespaces."""
    box = Path(directory) / LINKS / name
    if box.is_dir():
        unmount_below(box)
        subprocess.run(["rm", "-rf", "--one-file-system", "--", str(box)], check=True)


def _in_link(command: list[str], box: Path) -> list[str]:
    """How a command runs in the namespace that holds the outer end of a Sandbox's link."""
    return [*command, "unshare", "nsenter", f"--net={box}/outer"]


def link_sealed(command: list[str], directory: str, name: str) -> bool:
    """Whether a Sandbox's link is sealed: its outer end is down."""
    shown = output(
        *_in_link(command, Path(directory) / LINKS / name), "ip", "-j", "link", "show", LINK_OUTER
    )
    return "UP" not in json.loads(shown)[0]["flags"]


def open_link(command: list[str], directory: str, name: str) -> None:
    """Open a Sandbox's link (:func:`lay_link`) to public hosts. passt, as the account and in
    this machine's network namespace, is the user-mode NAT pasta would be, on a socket in
    place of the tap device there is none of; a bridge in the link's outer namespace carries
    frames between the link and that socket, and only those for a public address
    (:func:`bridge`). Neither is the Sandbox's process, and both end as the link is sealed."""
    box = Path(directory) / LINKS / name
    if not link_sealed(command, directory, name) and _runs(read(box / "bridge.pid"), b"bridge"):
        return
    close_link(command, directory, name)  # what a failed opening or an ended bridge left
    # Distribution AppArmor profiles let passt write under /tmp but not necessarily
    # in the store. Keep its socket path short and private until the bridge connects.
    with tempfile.TemporaryDirectory(prefix="orbit-passt-", dir="/tmp") as scratch:
        connect_link(command, box, Path(scratch))


def connect_link(command: list[str], box: Path, scratch: Path) -> None:
    endpoint = str(scratch / "passt.sock")
    pid = scratch / "passt.pid"
    with (box / "passt.out").open("wb") as said:
        started = subprocess.run(
            ["passt", "--ipv4-only", "--one-off", "--socket", endpoint,
             "--pid", str(pid), "--stderr",
             "--mtu", str(LINK_MTU), "--address", LINK_ADDRESS, "--netmask", "255.255.255.0",
             "--gateway", LINK_GATEWAY, "--dns-forward", LINK_RESOLVER,
             # The gateway's address is not this machine's loopback, and nothing is offered.
             "--no-map-gw", "--no-dhcp"],
            cwd=box, stdin=subprocess.DEVNULL, stdout=said, stderr=subprocess.STDOUT,
        )  # fmt: skip
    if started.returncode:
        raise RuntimeError("passt did not start: " + read(box / "passt.out")[-2000:])
    write(box / "passt.pid", int(read(pid)))
    net = _in_link(command, box)
    subprocess.run([*net, "ip", "link", "set", LINK_OUTER, "up"], check=True)
    # This machine's own addresses, which passt would reach as the machine does.
    own = [
        each["local"]
        for interface in json.loads(output("ip", "-j", "-4", "addr", "show"))
        for each in interface.get("addr_info", [])
    ]
    with (box / "bridge.log").open("wb") as log:
        carrier = subprocess.Popen(
            [*net, sys.executable, "-I", __file__, "bridge", LINK_OUTER, endpoint,
             LINK_RESOLVER, *own],
            cwd=box, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            start_new_session=True,
        )  # fmt: skip
    deadline = time.monotonic() + 30
    while not (box / "bridge.pid").exists():
        if carrier.poll() is not None or time.monotonic() > deadline:
            raise RuntimeError("the Sandbox's link did not open: " + read(box / "bridge.log"))
        time.sleep(0.05)


def close_link(command: list[str], directory: str, name: str, *, gone: bool = False) -> None:
    """Seal a Sandbox's link: its outer end down, past which no frame goes whatever becomes
    of the processes. The bridge ends as its interface goes down, and passt as its one
    client leaves; either that stays is ended. A Sandbox that is ``gone`` sends nothing, so
    a link that was never laid whole, with no end to take down, is no failure."""
    box = Path(directory) / LINKS / name
    if not box.is_dir():
        return
    down = [*_in_link(command, box), "ip", "link", "set", LINK_OUTER, "down"]
    subprocess.run(down, check=not gone, stderr=subprocess.DEVNULL if gone else None)
    for record, program in (("bridge.pid", b"bridge"), ("passt.pid", b"passt")):
        pid = read(box / record)
        deadline = time.monotonic() + 5
        while _runs(pid, program):
            if time.monotonic() > deadline:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(int(pid), signal.SIGKILL)
            time.sleep(0.05)
        (box / record).unlink(missing_ok=True)


def _runs(pid: str, program: bytes) -> bool:
    """Whether the process a file names ``pid`` lives and is ``program``: a number outlives
    its process."""
    try:
        return alive(int(pid)) and program in Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except (OSError, ValueError):
        return False


def admitted(frame: bytes, resolver: bytes, verdicts: dict[bytes, bool]) -> bool:
    """Whether the bridge passes an Ethernet ``frame`` of a Sandbox's on to passt, which
    connects to wherever it is addressed from this machine: ARP, which passt answers, and
    IPv4 to a public address. So the machine's own addresses, its private networks, a
    cluster's Services and a cloud's metadata service stay out of the Sandbox's reach, as
    under the egress proxy. The ``resolver``'s address takes DNS alone."""
    kind = frame[12:14]
    if kind == b"\x08\x06":
        return True
    if kind != b"\x08\x00" or len(frame) < 34:
        return False
    target = frame[30:34]
    if target == resolver:
        # Port 53 of TCP or UDP, which a first fragment alone shows.
        header = 14 + (frame[14] & 0x0F) * 4
        return (
            frame[23] in (socket.IPPROTO_TCP, socket.IPPROTO_UDP)
            and not int.from_bytes(frame[20:22], "big") & 0x1FFF
            and frame[header + 2 : header + 4] == b"\x00\x35"
        )
    verdict = verdicts.get(target)
    if verdict is None:
        address = ipaddress.IPv4Address(target)
        verdict = address.is_global and not address.is_multicast
        if len(verdicts) < 1 << 16:
            verdicts[target] = verdict
    return verdict


def bridge(interface: str, path: str, resolver: str, *own: str) -> None:
    """In the outer namespace of a Sandbox's link, until the link goes down or passt ends:
    carry each frame the Sandbox sends on ``interface`` that is :func:`admitted` to passt's
    socket at ``path``, behind its length as QEMU's stream sockets frame it, and each frame
    of passt's to the interface. None goes to the machine's ``own`` addresses, public or
    not."""
    packet = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3))  # ETH_P_ALL
    packet.setsockopt(SOL_PACKET, PACKET_IGNORE_OUTGOING, 1)
    packet.setsockopt(SOL_PACKET, PACKET_VERSION, 1)  # TPACKET_V2
    shape = struct.pack("4I", RING_FRAME, RING_FRAMES, RING_FRAME, RING_FRAMES)
    packet.setsockopt(SOL_PACKET, PACKET_RX_RING, shape)
    ring = mmap.mmap(packet.fileno(), RING_FRAME * RING_FRAMES)
    packet.bind((interface, 0))
    stream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stream.connect(path)
    stream.setblocking(False)
    packet.setblocking(False)
    write("bridge.pid", os.getpid())
    address = ipaddress.IPv4Address(resolver).packed
    verdicts = {ipaddress.IPv4Address(each).packed: False for each in own}
    out, back, slot = bytearray(), b"", 0
    while True:
        readable, writable, _ = select.select([packet, stream], [stream] if out else [], [])
        if packet in readable:
            while True:
                base = slot * RING_FRAME
                # tpacket2_hdr: its status, the frame's length, how much of it is here, where.
                status, length, kept, start = struct.unpack_from("3IH", ring, base)
                if not status & 1:  # TP_STATUS_USER
                    break
                frame = ring[base + start : base + start + kept]
                # Whole, and while passt keeps up: a frame dropped is sent again, as on a wire.
                whole = kept == length and len(out) < BRIDGE_QUEUE
                if whole and admitted(frame, address, verdicts):
                    out += kept.to_bytes(4, "big") + frame
                struct.pack_into("I", ring, base, 0)  # the kernel's again
                slot = (slot + 1) % RING_FRAMES
            if packet.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) in LINK_DOWN:
                return
        if stream in writable:
            with contextlib.suppress(BlockingIOError):
                del out[: stream.send(out)]
        if stream in readable:
            try:
                received = stream.recv(1 << 20)
            except BlockingIOError:
                continue
            if not received:
                return  # passt ended
            back += received
            at = 0
            while len(back) - at >= 4:
                size = int.from_bytes(back[at : at + 4], "big")
                if len(back) - at < 4 + size:
                    break
                try:
                    packet.send(back[at + 4 : at + 4 + size])
                except OSError as error:
                    # A frame the interface does not take is lost, as on a wire.
                    if error.errno in LINK_DOWN:
                        return
                at += 4 + size
            back = back[at:]


def network(command: list[str], name: str, *, sealed: bool) -> None:
    """Seal or open the network namespace of the container ``name``, which holds a Sandbox
    or, for one of several nodes, its pod's: drop or pass every packet of its interface,
    pasta's, outside gVisor. The group's interface, whose router passes only the group's
    traffic, stays as it is."""
    namespace = output(*command, "inspect", "-f", "{{.NetworkSettings.SandboxKey}}", name)
    net = [*command, "unshare", "nsenter", "--net=" + namespace]
    # Its network, pasta's, gives this container one interface. gVisor has taken its routes
    # into netstack.
    interfaces = [
        link["ifname"]
        for link in json.loads(output(*net, "ip", "-j", "link"))
        if link["ifname"] not in ("lo", GROUP_INTERFACE)
    ]
    if len(interfaces) != 1:
        raise RuntimeError(f"expected one private network interface, found {interfaces}")
    interface = interfaces[0]
    tc = [*net, "tc"]
    if sealed:
        subprocess.run([*tc, "qdisc", "replace", "dev", interface, "clsact"], check=True)
        for side in ("egress", "ingress"):
            subprocess.run(
                [
                    *tc,
                    "filter",
                    "replace",
                    "dev",
                    interface,
                    side,
                    "pref",
                    "1",
                    "protocol",
                    "all",
                    "handle",
                    "1",
                    "matchall",
                    "action",
                    "drop",
                ],
                check=True,
            )
    elif any(
        q["kind"] == "clsact"
        for q in json.loads(output(*tc, "-j", "qdisc", "show", "dev", interface))
    ):
        subprocess.run([*tc, "qdisc", "del", "dev", interface, "clsact"], check=True)


#: X25519's prime, for a WireGuard key pair (RFC 7748).
_P = 2**255 - 19


def public_key(private: bytes) -> bytes:
    """The X25519 public key of a private one, as WireGuard derives it."""
    clamped = bytearray(private)
    clamped[0] &= 248
    clamped[31] = (clamped[31] & 127) | 64
    scalar = int.from_bytes(clamped, "little")
    x2, z2, x3, z3, swap = 1, 0, 9, 1, 0
    for bit in (scalar >> t & 1 for t in reversed(range(255))):
        if swap ^ bit:
            x2, x3, z2, z3 = x3, x2, z3, z2
        swap = bit
        a, b, c, d = x2 + z2, x2 - z2, x3 + z3, x3 - z3
        aa, bb, da, cb = a * a, b * b, d * a, c * b
        e = aa - bb
        x3, z3 = (da + cb) ** 2 % _P, 9 * (da - cb) ** 2 % _P
        x2, z2 = aa * bb % _P, e * (aa + 121665 * e) % _P
    if swap:
        x2, z2 = x3, z3
    return (x2 * pow(z2, _P - 2, _P) % _P).to_bytes(32, "little")


def _attribute(kind: int, payload: bytes, *, nested: bool = False) -> bytes:
    data = struct.pack("=HH", 4 + len(payload), kind | (0x8000 if nested else 0)) + payload
    return data + b"\0" * (-len(data) % 4)


def _netlink(
    sock: socket.socket, family: int, command: int, payload: bytes, sequence: int
) -> bytes:
    """One generic netlink request, acknowledged: its reply, if it has one, read up to its
    acknowledgement, so that the next request reads its own; or the error it got."""
    body = struct.pack("=BBH", command, 1, 0) + payload
    # NLM_F_REQUEST | NLM_F_ACK
    sock.send(struct.pack("=IHHII", 16 + len(body), family, 5, sequence, 0) + body)
    answer = b""
    while True:
        data, offset = sock.recv(65536), 0
        while offset + 16 <= len(data):
            length, kind, _, seen = struct.unpack_from("=IHHI", data, offset)
            message = data[offset : offset + length]
            offset += (length + 3) & ~3
            if seen != sequence:
                continue
            if kind != 2:  # NLMSG_ERROR, which is also how the acknowledgement comes
                answer = message
                continue
            (code,) = struct.unpack_from("=i", message, 16)
            if code:
                raise OSError(-code, f"netlink: {os.strerror(-code)}")
            return answer


def wireguard(config: dict[str, object]) -> None:
    """In the router's network namespace: give its WireGuard device its key and port, and the
    other nodes as its peers, each by its router's key and endpoint and the one address it may
    send from. Over generic netlink, as the nodes have no ``wg``."""
    peers = b"".join(
        _attribute(
            number,
            _attribute(1, bytes.fromhex(str(peer["key"])))  # WGPEER_A_PUBLIC_KEY
            + _attribute(
                4,  # WGPEER_A_ENDPOINT, a sockaddr_in
                struct.pack("=H", socket.AF_INET)
                + struct.pack("!H", int(peer["port"]))
                + socket.inet_aton(str(peer["host"]))
                + bytes(8),
            )
            + _attribute(5, struct.pack("=H", 25))  # WGPEER_A_PERSISTENT_KEEPALIVE_INTERVAL
            + _attribute(
                9,  # WGPEER_A_ALLOWEDIPS
                _attribute(
                    0,
                    _attribute(1, struct.pack("=H", socket.AF_INET))
                    + _attribute(2, socket.inet_aton(str(peer["address"])))
                    + _attribute(3, struct.pack("=B", 32)),
                    nested=True,
                ),
                nested=True,
            ),
            nested=True,
        )
        for number, peer in enumerate(config["peers"])  # type: ignore[arg-type]
    )
    payload = (
        _attribute(2, TUNNEL.encode() + b"\0")  # WGDEVICE_A_IFNAME
        + _attribute(3, bytes.fromhex(str(config["private"])))  # WGDEVICE_A_PRIVATE_KEY
        + _attribute(6, struct.pack("=H", int(config["port"])))  # type: ignore[arg-type]
        + _attribute(5, struct.pack("=I", 1))  # WGDEVICE_F_REPLACE_PEERS
        + _attribute(8, peers, nested=True)  # WGDEVICE_A_PEERS
    )
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 16) as sock:  # NETLINK_GENERIC
        sock.bind((0, 0))
        # CTRL_CMD_GETFAMILY of the controller (GENL_ID_CTRL), by CTRL_ATTR_FAMILY_NAME.
        reply = _netlink(sock, 0x10, 3, _attribute(2, b"wireguard\0"), 1)
        offset, family = 20, 0
        while offset < len(reply):
            length, kind = struct.unpack_from("=HH", reply, offset)
            if kind == 1:  # CTRL_ATTR_FAMILY_ID
                (family,) = struct.unpack_from("=H", reply, offset + 4)
            offset += (length + 3) & ~3
        if not family:
            raise RuntimeError("the node's kernel has no WireGuard")
        _netlink(sock, family, 1, payload, 2)  # WG_CMD_SET_DEVICE


def free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("", 0))
        return int(probe.getsockname()[1])


def infra_pid(command: list[str], pod: str) -> int:
    infra = output(*command, "pod", "inspect", "-f", "{{.InfraContainerID}}", pod)
    return int(output(*command, "inspect", "-f", "{{.State.Pid}}", infra))


def group_up(command: list[str], box: Path, index: str, rank: int, count: int, shm_mb: int) -> str:
    """Give node ``rank`` of the Sandbox ``index`` its share of the group's network, once
    every node offers its router's key and endpoint, and return the pod whose network
    namespace the Sandbox joins: one that holds its pasta tap, as a single node's
    Sandbox has, and the group's interface, whose other end is in the router's namespace.
    A container in a pod gets the pod's ``/dev/shm``, whatever its own ``--shm-size``, so
    the pod has the Sandbox's ``shm_mb``."""
    router, pod = f"router-{index}", f"group-{index}"
    for _ in range(5):
        # The router's uplink, which forwards WireGuard's port from the node.
        port = free_udp_port()
        created = subprocess.run(
            [*command, "pod", "create", "--name", router, "--share", "net",
             "--network", "pasta", "--publish", f"{port}:{port}/udp"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, check=False,
        )  # fmt: skip
        if (
            not created.returncode
            and not subprocess.run(
                [*command, "pod", "start", router], stdout=subprocess.DEVNULL, check=False
            ).returncode
        ):
            break
        subprocess.run([*command, "pod", "rm", "-f", router], capture_output=True, check=False)
    else:
        raise RuntimeError(f"could not start the group's router: {created.stderr.strip()}")
    subprocess.run(
        [*command, "pod", "create", "--name", pod, "--share", "net", f"--shm-size={shm_mb}m",
         "--network", "pasta:--no-map-gw",
         *(f"--add-host=node{k}:{GROUP}{k + 1}" for k in range(count))],
        check=True, stdout=subprocess.DEVNULL,
    )  # fmt: skip
    subprocess.run([*command, "pod", "start", pod], check=True, stdout=subprocess.DEVNULL)
    private = os.urandom(32)
    offers = box / PEERS
    offers.mkdir(exist_ok=True)
    write(
        offers / f"{rank}.json", dict(host=node_address(), port=port, key=public_key(private).hex())
    )
    deadline = time.monotonic() + GROUP_TIMEOUT_SEC
    while not all(appeared(offers / f"{k}.json") for k in range(count)):
        if time.monotonic() > deadline:
            raise RuntimeError("the Sandbox's other nodes did not offer their routers")
        time.sleep(0.5)
    config = dict(
        router=infra_pid(command, router),
        sandbox=infra_pid(command, pod),
        rank=rank,
        port=port,
        private=private.hex(),
        peers=[
            dict(json.loads((offers / f"{k}.json").read_text()), address=f"{GROUP}{k + 1}")
            for k in range(count)
            if k != rank
        ],
    )
    # The private key goes by a pipe, never by a command line another account can read.
    subprocess.run(
        [*command, "unshare", "python3", "-I", __file__, "group"],
        input=json.dumps(config).encode(),
        check=True,
    )
    return pod


def group(config: dict[str, object]) -> None:
    """In Podman's namespace: the router's tunnel to the other nodes, the link between the
    router and the Sandbox's namespace, and the router's forwarding, by policy routing
    alone: from the Sandbox only to the group's addresses through the tunnel, from the tunnel
    only to the Sandbox; nothing to the router's uplink."""
    router = ["nsenter", "-t", str(config["router"]), "-n"]
    sandbox = ["nsenter", "-t", str(config["sandbox"]), "-n"]
    own = f"{GROUP}{int(config['rank']) + 1}"  # type: ignore[call-overload]
    mtu = str(GROUP_MTU)

    def run(*argv: str, given: bytes | None = None) -> None:
        subprocess.run(argv, input=given, check=True)

    run(*router, "ip", "link", "add", TUNNEL, "type", "wireguard")
    run(*router, "python3", "-I", __file__, "wireguard", given=json.dumps(config).encode())
    run(*router, "ip", "link", "add", ROUTER_INTERFACE, "type", "veth",
        "peer", "name", GROUP_INTERFACE, "netns", str(config["sandbox"]))  # fmt: skip
    run(*sandbox, "ip", "address", "add", own + "/24", "dev", GROUP_INTERFACE)
    run(*sandbox, "ip", "link", "set", GROUP_INTERFACE, "mtu", mtu, "up")
    for device in (ROUTER_INTERFACE, TUNNEL):
        run(*router, "ip", "link", "set", device, "mtu", mtu, "up")
    # Neither of the router's interfaces has an address its routes reach back through, which
    # a node's strict or loose reverse-path filter, inherited, would take as spoofing.
    run(*router, "sh", "-c", "echo 1 >/proc/sys/net/ipv4/ip_forward && "
        f"echo 1 >/proc/sys/net/ipv4/conf/{ROUTER_INTERFACE}/proxy_arp && "
        "for c in all default " + ROUTER_INTERFACE + " " + TUNNEL + "; do "
        "echo 0 >/proc/sys/net/ipv4/conf/$c/rp_filter; done")  # fmt: skip
    for table, route in (
        ("100", [GROUP + "0/24", "dev", TUNNEL]),
        ("101", [own, "dev", ROUTER_INTERFACE]),
    ):
        run(*router, "ip", "route", "add", *route, "table", table)
        run(*router, "ip", "route", "add", "unreachable", "default", "table", table)
    run(*router, "ip", "rule", "add", "iif", ROUTER_INTERFACE, "lookup", "100", "pref", "100")
    run(*router, "ip", "rule", "add", "iif", TUNNEL, "lookup", "101", "pref", "101")


CGROUP_ROOT = Path("/sys/fs/cgroup")


def memory_group(pid: int | str = "self") -> tuple[Path, bool]:
    """The memory controller can be on v1 even when a hybrid host lists 0::."""
    unified = None
    for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
        number, controllers, relative = line.split(":", 2)
        if "memory" in controllers.split(","):
            return CGROUP_ROOT / "memory" / relative.lstrip("/"), True
        if number == "0":
            unified = CGROUP_ROOT / relative.lstrip("/")
    if unified is None:
        raise RuntimeError(f"no memory cgroup for process {pid}")
    return unified, False


def own_cgroup(pid: int | str = "self") -> Path:
    return memory_group(pid)[0]


def configure_podman(directory: Path) -> None:
    """Choose before the first store operation, including on builders and control steps."""
    legacy = directory / "v1" / ".config" / "podman.json"
    given = directory / "podman.json"
    os.environ.pop("ORBIT_PODMAN_HOME", None)
    if legacy.is_file() and memory_group()[1]:
        given = legacy
        os.environ["ORBIT_PODMAN_HOME"] = str(legacy.parent.parent)
        os.environ["PODMAN_IGNORE_CGROUPSV1_WARNING"] = "1"
    if given.is_file():
        use_podman(json.loads(given.read_text()))


def within(pid: int, limit: Path) -> None:
    """Check that the process ``pid`` is held to a Sandbox's ``limit``, in its cgroup."""
    if not own_cgroup(pid).is_relative_to(limit):
        raise RuntimeError(f"process {pid} left the Sandbox's cgroup {limit}")


def job_cgroup() -> Path:
    path = own_cgroup()
    job = "job_" + os.environ["SLURM_JOB_ID"]
    for parent in (path, *path.parents):
        if parent.name == job:
            return parent
    raise RuntimeError(f"Slurm did not place this process in a {job} memory cgroup: {path}")


def limit_cgroup() -> tuple[Path, bool]:
    """Slurm limits each step separately. A v1 job limit alone cannot isolate a step."""
    path, legacy = memory_group()
    if legacy:
        step = "step_" + os.environ["SLURM_STEP_ID"]
        job = "job_" + os.environ["SLURM_JOB_ID"]
        # Slurm may put the one task per node under the step that owns its limit.
        group = path.parent if path.name.startswith("task_") and path.name[5:].isdecimal() else path
        if group.name != step or group.parent.name != job:
            raise RuntimeError(f"expected a private Slurm memory cgroup {job}/{step}, got {path}")
        return group, True
    for parent in (path, *path.parents):
        limit = parent / "memory.max"
        if limit.is_file() and limit.read_text().strip() != "max":
            return parent, False
    raise RuntimeError("Slurm placed this step in no cgroup that limits its memory")


def legacy_monitor(limit: Path, memory_mb: int, directory: str) -> Path:
    """Give runsc live kernel counters under the names its enclosing-cgroup reader uses."""
    expected = memory_mb << 20
    task = own_cgroup()
    stats = dict(line.split() for line in (task / "memory.stat").read_text().splitlines())
    if (
        int((limit / "memory.limit_in_bytes").read_text()) != expected
        or int(stats.get("hierarchical_memory_limit", "-1")) != expected
        or (task != limit and (limit / "memory.use_hierarchy").read_text().strip() != "1")
    ):
        raise RuntimeError(f"{limit}: Slurm did not enforce the requested {memory_mb} MiB")
    # With swap, resident usage can drop while the step still owns the pages.
    # Feed runsc the same combined charge that the kernel limits.
    counter = "memory"
    if not any(
        line.split() == ["SwapTotal:", "0", "kB"]
        for line in Path("/proc/meminfo").read_text().splitlines()
    ):
        counter = "memory.memsw"
        try:
            combined = int((limit / "memory.memsw.limit_in_bytes").read_text())
            if int((limit / "memory.memsw.usage_in_bytes").read_text()) < 0:
                raise ValueError("negative memory.memsw.usage_in_bytes")
        except (OSError, ValueError) as error:
            raise RuntimeError(
                f"{limit}: cannot verify Slurm RAM + swap accounting: {error}"
            ) from error
        effective = stats.get("hierarchical_memsw_limit")
        if combined != expected or effective != str(expected):
            raise RuntimeError(
                f"{limit}: Slurm must limit RAM + swap to {memory_mb} MiB "
                f"(step {combined}, effective {effective} bytes)"
            )
    monitor = Path(tempfile.mkdtemp(dir=directory, prefix="memory-"))
    (monitor / "memory.max").symlink_to(limit / f"{counter}.limit_in_bytes")
    (monitor / "memory.current").symlink_to(limit / f"{counter}.usage_in_bytes")
    # v1 active_file and inactive_file count only the local reclaimable cache.
    (monitor / "memory.stat").symlink_to(task / "memory.stat")
    return monitor


def memory_events(group: Path) -> str:
    """Both controllers report actual kills as oom_kill. A v1 failcnt is not a kill."""
    name = "memory.oom_control" if (group / "memory.oom_control").is_file() else "memory.events"
    return (group / name).read_text()


def alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]
    except (FileNotFoundError, IndexError):
        return False
    return state not in {"Z", "X"}


def runtime(command: list[str], cache: Path, version: str, build: str) -> Path:
    """Orbit's gVisor build ``build`` of ``version``, copied once from GHCR into ``cache``,
    which every node of a cluster shares: the directory that holds its ``runsc``."""
    name = f"gvisor-{version}.{build}-{platform.machine()}"
    found = cache / name
    with (cache / (name + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not found.is_dir():
            # A later release can replace the version tag while this Run is still queued.
            arch = {"x86_64": "amd64", "aarch64": "arm64"}[platform.machine()]
            image = f"ghcr.io/agentslastexam/orbit-gvisor:{version}-{build}-{arch}"
            subprocess.run([*command, "pull", "-q", image], check=True, stdout=subprocess.DEVNULL)
            published = output(
                *command, "image", "inspect", "-f", '{{index .Labels "orbit.gvisor.build"}}', image
            )
            if published != build:
                raise RuntimeError(
                    f"{image} on GHCR is build {published}, not this engine's {build}"
                )
            source = output(*command, "create", image, "/bin/true")
            try:
                with tempfile.TemporaryDirectory(dir=cache) as temporary:
                    dest = Path(temporary) / "gvisor"
                    subprocess.run([*command, "cp", f"{source}:/gvisor", str(dest)], check=True)
                    dest.rename(found)
            finally:
                subprocess.run([*command, "rm", source], check=False, stdout=subprocess.DEVNULL)
    return found


def launch(
    index: str, request: dict[str, object], nodes: list[str], *, gpus: bool
) -> subprocess.Popen[bytes]:
    """Run one Sandbox as a step of its own over the first of ``nodes`` it spans, one task
    on each, which Slurm holds to its resources there; one task failing ends them all."""
    count = len(request["nodes"])  # type: ignore[arg-type]
    args = [
        "srun",
        "--exact",
        f"--nodes={count}",
        f"--ntasks={count}",
        "--ntasks-per-node=1",
        "--nodelist=" + ",".join(nodes[:count]),
        "--kill-on-bad-exit=1",
        f"--cpus-per-task={request['cpus']}",
        f"--mem={request['memory_mb']}M",
        "--cpu-bind=threads",
    ]
    if gpus:
        # A step that asks for none sees none of the job's GPUs.
        args.append(f"--gres=gpu:{request['gpus']}")
    log = (SANDBOXES / index / "step.log").open("wb")
    try:
        return subprocess.Popen(
            [*args, "python3", "-I", __file__, "start", index],
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    finally:
        log.close()


def load(command: list[str], archive: str, image: str, tag: str | None = None) -> None:
    """Load an image's archive, below the cache, into the store, and tag it, by default as
    an image prepared there: Podman removes an untagged image with the last snapshot
    committed over it, which a Sandbox of the image, a separate verifier's, or of a snapshot
    an earlier job wrote out, may start after."""
    subprocess.run(
        [*command, "load", "-q", "-i", str(Path.cwd().parent / archive)],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    if output(*command, "image", "inspect", "-f", "{{.Id}}", image) != image:
        raise RuntimeError("the staged archive holds a different image")
    subprocess.run([*command, "tag", image, tag or f"{LOADED_REPOSITORY}:{image[:12]}"], check=True)


def stale_stores(node_local_dir: Path) -> list[Path]:
    """The stores on this node of this account's jobs that have ended: one that Slurm
    killed, at its wall time or by preemption, or whose node went down, cleaned up nothing."""
    # A scheduler may reap this job on timeout or preemption. PBS/LSF give each
    # job its own prefix. Never delete their stores using Slurm's job-id namespace.
    stale = []
    if delegated is not None:
        return delegated.abandoned(node_local_dir)
    for store in node_local_dir.glob(STORE_PREFIX + "*"):
        job = read(store / OWNER)
        if (
            not job.isdecimal()
            or job == os.environ["SLURM_JOB_ID"]
            or store.stat().st_uid != os.getuid()
        ):
            continue
        # squeue fails for a job Slurm no longer knows, and lists nothing for one that ended.
        listed = subprocess.run(
            ["squeue", "-h", "-j", job, "-o", "%T"], capture_output=True, text=True, check=False
        )
        if not listed.stdout.strip():
            stale.append(store)
    return stale


def empty_stores(node_local_dir: Path) -> list[Path]:
    """This account's empty store directories some minutes old on this node: one can come
    back after a node's hold step removed its store, naming no job, while a store in use
    names its job as soon as it is made."""
    found = []
    for store in node_local_dir.glob(STORE_PREFIX + "*"):
        with contextlib.suppress(OSError):
            made = store.stat()
            if (
                made.st_uid == os.getuid()
                and time.time() - made.st_mtime > 600
                and not any(store.iterdir())
            ):
                found.append(store)
    return found


def release(command: list[str], directory: str) -> None:
    """Remove a store and every mount Podman made below it."""
    subprocess.run(
        [*command, "unshare", "python3", "-I", __file__, "release", directory], check=True
    )
    # Podman sets up an empty store at its configured path again as it exits.
    subprocess.run(["rm", "-rf", "--one-file-system", "--", directory], check=True)
    forget_runroot(directory)


def terminated(signum: int, frame: object) -> None:
    raise SystemExit(128 + signum)


#: ``FS_IOC_FIEMAP``, and its ``struct fiemap`` header asking for no extents.
FIEMAP, FIEMAP_HEADER = 0xC020660B, struct.pack("=QQIIII", 0, 2**64 - 1, 0, 0, 0, 0)


def check_block_map(path: Path) -> None:
    """Refuse a store on a filesystem without a block map (FIEMAP), as tmpfs has none: each
    Sandbox's ptq tells the blocks gVisor reserved from holes by it, and without it could lose
    them on a full disk. The job's copy of ``storage.check_block_map``, as Orbit's own modules
    are not on a node."""
    try:
        with tempfile.TemporaryFile(dir=path) as probe:
            fcntl.ioctl(probe.fileno(), FIEMAP, bytearray(FIEMAP_HEADER))
    except OSError as error:
        raise RuntimeError(
            f"{path} is on a filesystem without a block map (FIEMAP: {error.strerror}), such "
            "as tmpfs, where a Sandbox's disk could lose what it wrote: move it with "
            "node_local_dir"
        ) from error


def local_disk(spec: dict[str, object]) -> Path:
    named = os.path.expanduser(os.path.expandvars(str(spec.get("node_local_dir") or "")))
    node_local_dir = Path(named or os.getenv("TMPDIR" if delegated else "SLURM_TMPDIR") or "/tmp")
    node_local_dir.mkdir(parents=True, exist_ok=True)
    return node_local_dir


def unpack(bundle: Path, target: Path) -> None:
    """Read the shared archive once. Verify the local copy before extracting any file."""
    digest = hashlib.sha256()
    with tempfile.TemporaryFile(dir=target) as local:
        with (bundle / "runtime.tar.gz").open("rb") as source:
            while chunk := source.read(1024 * 1024):
                digest.update(chunk)
                local.write(chunk)
        if digest.hexdigest() != (bundle / "sha256").read_text().strip():
            raise RuntimeError(f"corrupt cluster runtime at {bundle}")
        local.seek(0)
        subprocess.run(
            ["tar", "--no-same-owner", "-xzpf", "-"], stdin=local, cwd=target, check=True
        )


def launch_engine(launcher: str, *args: str) -> None:
    """Replace the scheduler's process in place. A parent wrapper would keep the
    delegated job cgroup populated when the engine needs to split it."""
    spec = Path("builder.json") if Path("builder.json").exists() else Path("stage.json")
    disk = local_disk(json.loads(spec.read_text()))
    signal.signal(signal.SIGTERM, terminated)
    with tempfile.TemporaryDirectory(prefix="orbit-engine-", dir=disk.resolve()) as directory:
        unpack(Path(launcher).parents[2], Path(directory))
        python = str(Path(directory) / "python/bin/python3")
        os.execv(python, [python, "-I", "worker.py", "run-engine", directory, *args])


def run_engine(directory: str, *args: str) -> None:
    """The extracted interpreter owns its private tree until the job exits."""
    root = Path(directory)
    if (
        not root.name.startswith("orbit-engine-")
        or Path(sys.executable) != root / "python/bin/python3"
    ):
        raise RuntimeError("unexpected cluster engine interpreter")
    signal.signal(signal.SIGTERM, terminated)
    try:
        if args[:2] == ("-I", "-m"):
            sys.argv = list(args[2:])
            runpy.run_module(sys.argv[0], run_name="__main__", alter_sys=True)
        elif args == ("-I", "worker.py", "prepare"):
            sys.argv = list(args[1:])
            main()
        else:
            raise ValueError("unexpected cluster engine command")
    finally:
        shutil.rmtree(directory)


def store(spec: dict[str, object]) -> tuple[str, list[str], Path]:
    """This job's own Podman store on its node, below the directory its configuration names,
    else ``$SLURM_TMPDIR``, else ``/tmp``, and the command that uses it; the stores of this
    account's jobs that ended on the node are removed first."""
    node_local_dir = local_disk(spec)
    check_block_map(node_local_dir)
    prefix = f"orbit-{delegated.workload_manager}-" if delegated is not None else STORE_PREFIX
    directory = tempfile.mkdtemp(prefix=prefix, dir=node_local_dir)
    owner = Path(directory) / OWNER
    if delegated is not None:
        delegated.claim(owner)
    else:
        owner.write_text(os.environ["SLURM_JOB_ID"])
    # Slurm signals the batch step before it kills it, as a job is cancelled or preempted:
    # clean up then too.
    signal.signal(signal.SIGTERM, terminated)
    return directory, podman(directory), node_local_dir


def hold_namespace(command: list[str], node_local_dir: Path) -> None:
    """Keep the private rootless user namespace alive until the batch step finishes cleanup,
    including when Slurm kills every Sandbox's step, check that it maps a subordinate range,
    and remove the stale stores. Under Ubuntu's restriction of unprivileged user namespaces,
    the first command of a Podman without an AppArmor profile of its own, as Orbit's static
    build, fails (``failed to reexec``) and the next makes the namespace."""
    for attempt in range(2):
        made = subprocess.run(
            [*command, "unshare", "true"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
        )
        error = made.stderr.decode(errors="replace").strip()
        if not made.returncode:
            break
        if attempt or "failed to reexec" not in error:
            raise RuntimeError(f"rootless Podman could not make its user namespace: {error}")
    subids(command)
    for stale in stale_stores(node_local_dir):
        subprocess.run(
            [*command, "unshare", "rm", "-rf", "--one-file-system", "--", str(stale)],
            check=False,
        )
        forget_runroot(str(stale))
    for empty in empty_stores(node_local_dir):
        with contextlib.suppress(OSError):
            empty.rmdir()
            forget_runroot(str(empty))


def subids(command: list[str]) -> None:
    """Refuse a node whose Podman maps the account alone: an image's files of other owners
    would fail to unpack, and a build's."""
    for kind in ("uid", "gid"):
        data = subprocess.check_output(
            [*command, "unshare", "cat", f"/proc/self/{kind}_map"], text=True
        )
        if sum(int(row.split()[2]) for row in data.splitlines()) < 2:
            raise RuntimeError(
                f"rootless Podman needs a subordinate {kind.upper()} range on this compute node "
                "to keep an image's owners"
            )


def clean(command: list[str], directory: str) -> None:
    if delegated is not None and not (Path(directory) / "root").exists():
        # Preflight may have rejected the node before Podman created a store.
        shutil.rmtree(directory)
        forget_runroot(directory)
        return
    try:
        # A failed step's removal may have left a bridge outside its cgroup.
        for link in (Path(directory) / LINKS).glob("sandbox-*"):
            close_link(command, directory, link.name, gone=True)
        subprocess.run([*command, "rm", "-a", "-f", "-v", "-t", "1"], check=True)
        release(command, directory)
    except Exception as exc:
        write("cleanup-error", str(exc))
        raise


def build_proxy() -> list[str]:
    """Override containers.conf's disabled proxy forwarding for builds only. Keep every
    proxy out of both builds if one could carry credentials. Podman's pulls still use it."""
    for name in PROXIES:
        for variable in (name, name.upper()):
            # Also catch userinfo in a proxy without a scheme, such as //user:pass@host.
            if "@" in os.environ.get(variable, ""):
                print(
                    f"{variable} holds credentials, so image builds get no proxy; registry "
                    "pulls still use it, and a build that needs the network needs a proxy "
                    "without credentials",
                    file=sys.stderr,
                    flush=True,
                )
                return ["--http-proxy=false"]
    return ["--http-proxy=true"]


def prepare() -> None:
    """Serve this Run's recipes with one warm, node-local Podman store."""
    spec = json.loads(Path("builder.json").read_text())
    directory, command, node_local_dir = store(spec)
    active: dict[Path, tuple[subprocess.Popen, float]] = {}
    try:
        if delegated is not None:
            delegated.runtime_available(podman_program(), sandbox=False)
        hold_namespace(command, node_local_dir)
        while not read("stop"):
            for path, (process, deadline) in list(active.items()):
                status = process.poll()
                if status is None:
                    if time.monotonic() > deadline:
                        write(path / "error", "image preparation timed out")
                        raise RuntimeError("image preparation timed out")
                    continue
                if status and not read(path / "error"):
                    write(path / "error", f"image worker exited with status {status}")
                del active[path]
            for ready in Path.cwd().glob("*.ready"):
                if len(active) >= spec["concurrency"]:
                    break
                path = ready.with_suffix("")
                recipe = json.loads((path / "recipe.json").read_text())
                ready.unlink()
                # Every build has relative paths (including its secrets and iidfiles).
                # Isolate its working directory and process group, retaining the store.
                with (path / "build.log").open("wb") as log:
                    process = subprocess.Popen(
                        [sys.executable, "-I", str(Path(__file__).resolve()), "build", directory],
                        cwd=path,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
                active[path] = (process, time.monotonic() + recipe["budget_sec"])
            time.sleep(0.25)
    finally:
        for process, _ in active.values():
            if process.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()
        clean(command, directory)


def build(directory: str) -> None:
    """Build one recipe, then publish its archive before reporting success."""
    recipe = json.loads(Path("recipe.json").read_text())
    command = podman(directory)
    try:
        prepared = framed(command, recipe, directory=directory)
        try:
            with Path("image.tar.gz").open("wb") as file:
                saver = subprocess.Popen(
                    [*command, "save", str(prepared["image"])], stdout=subprocess.PIPE
                )
                assert saver.stdout is not None
                gzip = subprocess.run(["gzip", "-1"], stdin=saver.stdout, stdout=file, check=False)
                saver.stdout.close()
                if saver.wait() or gzip.returncode:
                    raise RuntimeError(f"could not save the prepared image {prepared['image']}")
        except BaseException:
            write("failed", "save")
            raise
        size = int(output(*command, "image", "inspect", "-f", "{{.Size}}", str(prepared["image"])))
        write("prepared", dict(prepared, size=size))
    except BaseException as exc:
        if not Path("failed").exists():
            write("failed", "pull")
        if isinstance(exc, SystemExit):
            write("error", f"{json.loads(read('failed'))}: the job was ended")
        raise


@contextlib.contextmanager
def build_context(source: str, directory: str | None) -> Iterator[str]:
    """Podman overlays its build contexts. A shared file system such as Lustre cannot
    serve as the lower layer, so a job stages each context on the node for its build.
    The local Podman Provider already builds on the machine's own disk."""
    if directory is None:
        yield source
        return
    with tempfile.TemporaryDirectory(prefix="context-", dir=directory) as target:
        shutil.copytree(source, target, symlinks=True, dirs_exist_ok=True)
        yield target


@contextlib.contextmanager
def build_secrets(recipe: dict[str, object]) -> Iterator[list[str]]:
    """Only the Task build gets the staged files. Remove them before framing or saving
    the image, even if the login node no longer waits for the job."""
    names = recipe.get("build_secrets", [])
    if not isinstance(names, list):
        raise ValueError("invalid build secrets")
    root = Path("build-secrets")
    flags = []
    with contextlib.ExitStack() as cleanup:
        for name in names:
            if not isinstance(name, str) or not name.isascii() or not name.isidentifier():
                raise ValueError("invalid build secret name")
            path = root / name
            if root.is_symlink() or path.is_symlink() or not path.is_file():
                raise ValueError(f"missing or unsafe staged build secret {name}")
            cleanup.callback(path.unlink, missing_ok=True)
            flags.extend(["--secret", f"id={name},src={path}"])
        try:
            yield flags
        except subprocess.CalledProcessError as error:
            if not flags:
                raise
            raise RuntimeError(
                f"Task image build failed (exit {error.returncode}, "
                "output withheld for build secrets). "
                "Check the Dockerfile secret mounts and access to the requested resources."
            ) from None


def framework_inputs(bundle: Path, store: Path) -> Path:
    """Concurrent recipes share one read-only pair of lower directories per builder."""
    target = store / bundle.name
    with (store / (bundle.name + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not target.is_dir():
            with tempfile.TemporaryDirectory(dir=store) as tmp:
                unpack(bundle, Path(tmp))
                Path(tmp).rename(target)
    return target


def framed(
    command: list[str], recipe: dict[str, object], *, directory: str | None = None
) -> dict[str, object]:
    """Pull the image ``recipe`` names, or build its ``context`` beside this process, and add
    the framework layer it describes, in the store ``command`` uses: the framed image, what
    it was framed on and its registry's digests. A failure records its step in
    ``failed``: the Task's own build failing is the Task's."""
    framework = dict(recipe["framework"])  # type: ignore[call-overload]
    proxy = build_proxy()
    step = "pull"
    try:
        if delegated is not None:
            expected = delegated.native(recipe["architecture"])
        reference = recipe.get("reference")
        if reference:
            subprocess.run(
                [*command, "pull", "-q", str(reference)], check=True, stdout=subprocess.DEVNULL
            )
            base = output(*command, "image", "inspect", "-f", "{{.Id}}", str(reference))
            digests = json.loads(
                output(*command, "image", "inspect", "-f", "{{json .RepoDigests}}", str(reference))
            )
        else:
            step = "context"
            # The job already excludes what the image must not hold. Podman still
            # applies the Task's own .dockerignore.
            with build_context("context", directory) as context, build_secrets(recipe) as flags:
                step = "build"
                subprocess.run(
                    [*command, "build", *proxy, *flags, "--layers", "-q", "--iidfile", "built",
                     "--file", f"{context}/Dockerfile", context],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL if flags else None,
                )  # fmt: skip
                step = "context"  # Releasing the copy is the cluster's responsibility.
            base, digests = read("built"), []
        step = "framework"
        base = "sha256:" + base.removeprefix("sha256:")
        if delegated is not None:
            actual = output(*command, "image", "inspect", "-f", "{{.Os}}/{{.Architecture}}", base)
            if actual != expected:
                raise RuntimeError(f"image {base} is {actual}, allocation requires {expected}")
        tag = "localhost/orbit-framework-base:" + base.removeprefix("sha256:")[:12]
        subprocess.run([*command, "tag", base, tag], check=True)
        user = output(*command, "image", "inspect", "-f", "{{.Config.User}}", base)
        lines = [f"FROM {tag}", *framework["body"], *([f"USER {user}"] if user else [])]
        Path("Framework.Dockerfile").write_text("\n".join([*lines, *framework["tail"]]) + "\n")
        if directory is None:
            context, python = framework["context"], framework["python"]
        else:
            inputs = framework_inputs(Path(framework["bundle"]), Path(directory))
            context, python = str(inputs / "context"), str(inputs / "python")
        subprocess.run(
            [*command, "build", *proxy, "--layers", "-q", "--iidfile", "framed",
             "--build-context", "python=" + python,
             "--file", "Framework.Dockerfile", context],
            check=True,
            stdout=subprocess.DEVNULL,
        )  # fmt: skip
        image = "sha256:" + read("framed").removeprefix("sha256:")
    except BaseException:
        write("failed", step)
        raise
    return dict(image=image, base=base, repo_digests=digests)


def set_up(command: list[str], directory: str, spec: dict[str, object], rank: int) -> str:
    """Load node ``rank``'s seed into its store, and record the store and the runtime there
    for the node's steps; the runtime's version."""
    seed = spec["seeds"][rank]  # type: ignore[index]
    load(command, seed["archive"], seed["image"])
    load_layers(command, directory, dict(seed.get("layers") or {}))
    found = runtime(command, Path.cwd().parent, str(spec["version"]), str(spec["build"]))
    runsc = str(found / "runsc")
    version = output(runsc, "--version").splitlines()[0]
    if not version.endswith(f"+orbit.{spec['version']}.{spec['build']}"):
        raise RuntimeError(f"unexpected gVisor build {version} on {this_node()}")
    if spec["gpus"]:
        supported = output(runsc, "nvproxy", "list-supported-drivers").split()
        for driver in {str(device["driver_version"]) for device in devices()}:
            if driver not in supported:
                raise RuntimeError(
                    f"the NVIDIA driver {driver} of {this_node()} is not one gVisor {version} "
                    "supports; its nvproxy lists them with list-supported-drivers"
                )
    STORES.mkdir(exist_ok=True)
    write(
        STORES / f"{this_node()}.json",
        dict(directory=directory, runsc=runsc, ptq=str(found / "ptq")),
    )
    return version


def step_lock(directory: str, index: str) -> Path:
    """A step's foreground commands hold this lock where cleanup can outlive its cgroup."""
    return Path(directory) / f"step-{index}.lock"


def step_command(lock: str, argv: list[str]) -> int:
    """Become the step's foreground Podman command ``argv``, which holds the step's lock, as
    do its processes in Podman's namespace until they end, even when it is killed itself.
    Podman passes it to neither conmon nor pasta, which outlive the command."""
    file = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
    fcntl.flock(file, fcntl.LOCK_SH)
    if os.fstat(file).st_size:
        return 1  # The supervisor has seen the step exit.
    os.set_inheritable(file, True)
    os.execvp(argv[0], argv)


def remove_step(directory: str, index: str) -> None:
    """Wait for a killed step's foreground commands, then tear down what they left."""
    with step_lock(directory, index).open("ab") as file:
        file.write(b"closed")
        file.flush()
        fcntl.flock(file, fcntl.LOCK_EX)
    # Later commands see the marker before they can touch the store.
    command = podman(directory)
    name = container(index)
    remove_container(command, name + "-saved")
    remove(command, directory, name, f"{index}.0", check_lookup=True)


def finish_step(
    directory: str, index: str, code: int, removals: dict[str, subprocess.Popen]
) -> bool:
    if delegated is not None:
        if code and (delegated.sandboxes_in_job_cgroup or step_lock(directory, index).exists()):
            # A killed step can leave a disk helper finishing its mounts, a snapshot holder
            # being created or a link opened by a control process outside the step cgroup.
            # Keep its resources until cleanup has finished.
            if index not in removals:
                with (SANDBOXES / index / "step.log").open("ab") as log:
                    removals[index] = subprocess.Popen(
                        [sys.executable, "-I", __file__, "remove-step", directory, index],
                        stdout=log,
                        stderr=subprocess.STDOUT,
                    )
            status = removals[index].poll()
            if status is None:
                return False
            if status:
                raise RuntimeError(f"could not clean up Sandbox {index} (status {status})")
            del removals[index]
        delegated.allocation.end(index, SANDBOXES / index / NODES / "0" / "memory")
    write(SANDBOXES / index / "done", code)
    return True


def supervise() -> None:
    spec = json.loads(Path("allocation.json").read_text())
    nodes = job_nodes()
    directory, command, node_local_dir = store(spec)
    steps: dict[str, subprocess.Popen[bytes]] = {}
    removals: dict[str, subprocess.Popen] = {}
    holders: subprocess.Popen[bytes] | None = None
    try:
        if delegated is not None:
            if "architecture" in spec:
                delegated.native(spec["architecture"])
            # Set up the delegated hierarchy before Podman starts its namespace keeper.
            delegated.open(devices() if delegated.gpu_count else [])
            delegated.runtime_available(podman_program())
        hold_namespace(command, node_local_dir)
        if len(nodes) > 1:
            # Every other node's store, held by a step there for as long as this one runs,
            # which loads its seed as this node loads its own.
            with open("hold.log", "wb") as log:
                holders = subprocess.Popen(
                    ["srun", "--overlap", f"--nodes={len(nodes) - 1}",
                     f"--ntasks={len(nodes) - 1}", "--ntasks-per-node=1",
                     "--nodelist=" + ",".join(nodes[1:]), "--kill-on-bad-exit=1",
                     "python3", "-I", __file__, "hold"],
                    stdout=log, stderr=subprocess.STDOUT,
                )  # fmt: skip
        version = set_up(command, directory, spec, 0)
        while not all(appeared(STORES / f"{node}.json") for node in nodes[1:]):
            assert holders is not None
            if holders.poll() is not None or read("error"):
                raise RuntimeError(
                    read("error") or "a node's store failed: " + read("hold.log")[-2000:]
                )
            time.sleep(0.5)
        SANDBOXES.mkdir(exist_ok=True)
        write("ready", dict(runtime=version, node=nodes[0], nodes=nodes))
        while not read("stop"):
            for request in sorted(SANDBOXES.glob("*/request.json")):
                index = request.parent.name
                if index not in steps and not (request.parent / "done").exists():
                    data = json.loads(request.read_text())
                    if delegated is None:
                        steps[index] = launch(index, data, nodes, gpus=bool(spec["gpus"]))
                    else:
                        try:
                            with (request.parent / "step.log").open("wb") as log:
                                steps[index] = delegated.allocation.launch(
                                    index, data, __file__, log
                                )
                        except Exception as exc:
                            write(request.parent / "error", str(exc))
                            write(request.parent / "done", 1)
            for index, step in list(steps.items()):
                if (code := step.poll()) is not None and finish_step(
                    directory, index, code, removals
                ):
                    del steps[index]
            if holders is not None and holders.poll() is not None:
                raise RuntimeError("a node's store ended: " + read("hold.log")[-2000:])
            time.sleep(0.5)
    finally:
        # Orbit stops the worker once its Sandboxes are gone; any left now end with their
        # steps, which srun ends on a signal.
        for step in steps.values():
            step.terminate()
        step_error = None
        for index, step in steps.items():
            try:
                step.wait(timeout=60)
            except subprocess.TimeoutExpired:
                step.kill()
                step.wait()
            try:
                while not finish_step(directory, index, step.returncode, removals):
                    time.sleep(0.1)
            except Exception as exc:
                # Reap the other steps and release the whole store, including these mounts.
                step_error = exc
        if holders is not None and not read("stop"):
            # Each removes its node's store once the job is stopped or released: a signal
            # would not let it, as srun turns SIGTERM into SIGKILL for its tasks.
            write("release", "1")
        # The batch step outlives each Sandbox's step, including an OOM that kills every
        # process there. Keep the job's counters before the allocation goes away.
        try:
            if delegated is None:
                Path("memory").write_text(memory_events(job_cgroup()))
            elif delegated.allocation is not None:
                Path("memory").write_text(memory_events(delegated.allocation.group))
        except Exception as exc:
            # A missing accounting file must not leave the job's store or mounts behind.
            step_error = step_error or exc
        try:
            clean(command, directory)
            if step_error is not None:
                raise step_error
        finally:
            if delegated is not None and delegated.allocation is not None:
                delegated.allocation.close()
            if holders is not None:
                try:
                    holders.wait(timeout=540)
                except subprocess.TimeoutExpired:
                    holders.kill()
                    holders.wait()


def hold() -> None:
    """Hold a node's store for as long as the allocation runs, other than the first's, which
    the batch step holds."""
    spec = json.loads(Path("allocation.json").read_text())
    directory, command, node_local_dir = store(spec)
    try:
        hold_namespace(command, node_local_dir)
        set_up(command, directory, spec, job_nodes().index(this_node()))
        # Written on other machines: the directory is listed first (see appeared). The job's
        # stop is there from the start, empty until Orbit stops it.
        while not (appeared(Path("stop")) and read("stop")) and not appeared(Path("release")):
            time.sleep(1)
    finally:
        clean(command, directory)


def creating(
    command: list[str],
    stored: dict[str, str],
    name: str,
    disk: str,
    *,
    environment: list[str],
    shm_mb: int,
    runtime_args: list[str],
    limit: Path | None,
    size_mb: int | None = None,
) -> list[str]:
    """How Podman creates the container ``name`` of a Sandbox's node under Orbit's runsc in
    the store ``stored`` names, its root and volumes overlaid by gVisor with their file store
    on its ``disk`` (:func:`lay_disk`). gVisor keeps it below the memory of the cgroup
    ``limit``, where it has one; its own cgroups it ignores, as the account may create none.
    Where the disk is no ptq's, gVisor holds each overlay to ``size_mb`` itself."""
    overlay = f"--runtime-flag=overlay2=all:dir={stored['directory']}/{DISKS}/{disk}/mnt/store"
    return [
        *command,
        "create",
        "--name",
        name,
        *environment,
        "--runtime",
        stored["runsc"],
        "--runtime-flag=ignore-cgroups",
        *(["--runtime-flag=enclosing-cgroup=" + str(limit)] if limit is not None else []),
        # gVisor's own overlay of the root and the volumes, its file store on the disk.
        overlay + (f",size={size_mb}m" if size_mb else ""),
        f"--shm-size={shm_mb}m",
        *runtime_args,
    ]


def attaching(gpus: Iterable[str]) -> list[str]:
    """What attaches the NVIDIA GPUs ``gpus``, by UUID, to a container under Orbit's runsc:
    gVisor's nvproxy and each one's CDI device, with NVIDIA's own runtime hook kept out."""
    flags = ["--runtime-flag=nvproxy", "-e", "NVIDIA_VISIBLE_DEVICES=void"]
    for gpu in gpus:
        flags.extend(["--device", "nvidia.com/gpu=" + gpu])
    return flags


def asset_volumes(node: dict[str, object]) -> list[str]:
    """Check the shared path on this node before asking Podman to bind it."""
    volumes = []
    for asset in cast(list[dict[str, str]], node.get("asset_mounts", [])):
        source = Path(asset["source"])
        if not source.is_dir() or source.resolve() != source or ":" in str(source):
            raise RuntimeError(
                f"Cannot mount {source} on {socket.gethostname()}. Place the Task on a shared "
                "filesystem at the same absolute path on every node, without colons."
            )
        volumes.append(f"--volume={source}:{asset['target']}:ro")
    return volumes


def run_container(
    command: list[str],
    flags: list[str],
    stored: dict[str, str],
    name: str,
    disk: str,
    node: dict[str, object],
) -> tuple[list[dict[str, object]], list[str], int]:
    """Lay a Sandbox node's ``disk`` and its volumes (:func:`lay_disk`), create its container
    ``name`` over them as ``flags`` say, from ``node``'s image, and start it. Its volumes,
    the runtime flags every later command of Podman's gives it, and the pid of its disk's
    server (zero where gVisor alone limits the disk)."""
    inputs = asset_volumes(node)
    laid = json.loads(
        in_namespace(
            command, "disk", stored["directory"],
            json.dumps(dict(node["disk"], id=disk, image=node["image"], ptq=stored["ptq"])),  # type: ignore[call-overload]
        )
    )  # fmt: skip
    mounts = laid["mounts"]
    volumes = [f"--volume={each['source']}:{each['path']}" for each in mounts]
    overlaid = ":".join(each["path"] for each in mounts if each["kind"] != "engine")
    volumes.append(f"--annotation={OVERLAID}={overlaid}")
    subprocess.run(
        [*flags, *inputs, *volumes, str(node["image"])], check=True, stdout=subprocess.DEVNULL
    )
    if output(*command, "inspect", "--format", "{{.Image}}", name) != node["image"]:
        raise RuntimeError("Podman created a different image")
    runtime_flags = [flag for flag in flags if flag.startswith("--runtime-flag=")]
    subprocess.run([*command, *runtime_flags, "start", name], check=True, stdout=subprocess.DEVNULL)
    return mounts, runtime_flags, int(laid["server"])


def single_network(command: list[str], directory: str, name: str, *, deviceless: bool) -> list[str]:
    """Set up a single-node Sandbox's network and return the flags to attach it."""
    if not deviceless:
        # pasta's network, on which the gateway's address is not the machine's loopback: a
        # Sandbox never reaches a service that listens there alone.
        return ["--network=pasta:--no-map-gw"]
    # No /dev/net/tun for pasta: a namespace of the store's own, whose link is down
    # until the Sandbox is opened, and the resolver passt forwards, with no domain of
    # the machine's to search.
    in_namespace(command, "link", directory, name)
    return [
        f"--network=ns:{directory}/{LINKS}/{name}/sandbox",
        f"--dns={LINK_RESOLVER}",
        "--dns-search=.",
    ]


def set_network(
    command: list[str],
    directory: str,
    name: str,
    *,
    linked: bool,
    sealed: bool,
    initial: bool = False,
) -> None:
    # A new link starts sealed, a new pasta network open.
    if initial and linked == sealed:
        return
    if not linked:
        network(command, name, sealed=sealed)
    elif sealed:
        close_link(command, directory, name)
    else:
        try:
            open_link(command, directory, name)
        except BaseException:
            # A control command can fail after the link came up, with the Sandbox still live.
            close_link(command, directory, name)
            raise


def start(index: str) -> None:
    """Run node ``SLURM_PROCID`` of the Sandbox ``index``: its share of the group's network
    and the shared directory where it has several nodes or that directory, its disk and its
    volumes on it (:func:`lay_disk`), and its container, whose layer the disk is laid over
    between its creation and its start; then hold it until it is saved or destroyed."""
    box = SANDBOXES / index
    rank = 0 if delegated is not None else int(os.environ["SLURM_PROCID"])
    own = box / NODES / str(rank)
    deadline = time.monotonic() + GROUP_TIMEOUT_SEC
    while not appeared(box / "request.json"):
        if time.monotonic() > deadline:
            raise RuntimeError(f"{this_node()} sees no request for Sandbox {index}")
        time.sleep(0.5)
    spec = json.loads((box / "request.json").read_text())
    node, count = spec["nodes"][rank], len(spec["nodes"])
    deviceless = delegated is not None and delegated.deviceless
    if deviceless:
        if count != 1:
            raise RuntimeError("deviceless cluster Sandboxes need a single Kubernetes node")
        tools = ("ip", "nsenter", "unshare", "passt")
        missing = [tool for tool in tools if shutil.which(tool) is None]
        if missing:
            raise RuntimeError(f"deviceless networking needs {', '.join(missing)} on {this_node()}")
        node["disk"]["deviceless"] = True
        node["disk"]["single_overlay"] = True
    own.mkdir(parents=True, exist_ok=True)
    if job_nodes()[rank] != this_node():
        # Every control step finds a node's part of the Sandbox by the node's place in the job.
        raise RuntimeError(f"node {rank} of Sandbox {index} runs on {this_node()}")
    stored = node_store()
    directory = stored["directory"]
    limit, legacy = (delegated.join(), False) if delegated is not None else limit_cgroup()
    job_cgroups = delegated is not None and delegated.sandboxes_in_job_cgroup
    # A delegated job that pins no CPUs holds each Sandbox to its CPU quota alone.
    pinned = delegated is None or bool(os.environ["ORBIT_BATCH_CPUS"])
    if pinned and len(os.sched_getaffinity(0)) != spec["cpus"]:
        raise RuntimeError(f"the Sandbox is not pinned to its {spec['cpus']} CPUs on {this_node()}")
    monitor = limit
    if legacy:
        monitor = legacy_monitor(limit, spec["memory_mb"], directory)
    elif not job_cgroups and (
        int((limit / "memory.max").read_text()) != spec["memory_mb"] << 20
        or (limit / "memory.swap.max").read_text().strip() != "0"
    ):
        raise RuntimeError(
            f"The scheduler did not enforce the requested memory and zero-swap allocation on "
            f"{this_node()}"
        )
    command = base_command = podman(directory)
    if job_cgroups or deviceless:
        lock = step_lock(directory, index)
        lock.touch()
        command = [sys.executable, "-I", __file__, "step-command", str(lock), *command]
    name = container(index)
    gpus = devices() if spec["gpus"] else []
    if gpus and delegated is not None:
        gpus = delegated.devices(gpus)
    if len(gpus) != spec["gpus"]:
        raise RuntimeError(f"{this_node()} gave {len(gpus)} GPUs, requested {spec['gpus']}")
    pods: list[str] = []
    mounts: list[dict[str, object]] = []
    disk = f"{index}.{rank}"
    # What the Sandbox's commands get, which its snapshot keeps: no proxy of the node's.
    environment = ["--http-proxy=false", *(["--env-host=false"] if delegated is not None else [])]
    environment += [f"--env={key}={value}" for key, value in dict(spec["env"]).items()]
    flags = creating(
        command,
        stored,
        name,
        disk,
        environment=environment,
        shm_mb=int(spec["shm_mb"]),
        runtime_args=list(spec["runtime_args"]),
        limit=monitor,
        size_mb=int(node["disk"]["disk_mb"]) if deviceless else None,
    )
    if deviceless:
        flags.append("--image-volume=ignore")
    if delegated is not None:
        # Keep conmon and the runtime in this exact delegated job step.
        flags.append("--cgroups=no-conmon")
    if gpus:
        flags += attaching(str(gpu["id"]) for gpu in gpus)
    try:
        sealing, hcas = name, []
        if count == 1:
            flags += single_network(command, directory, name, deviceless=deviceless)
        else:
            pods = [f"router-{index}", f"group-{index}"]
            pod = group_up(command, box, index, rank, count, spec["shm_mb"])
            sealing = output(*command, "pod", "inspect", "-f", "{{.InfraContainerID}}", pod)
            hcas = infiniband()
            flags += ["--pod", pod, f"--hostname=node{rank}", "--ulimit=memlock=-1:-1"]
            for device in hcas:
                flags.extend(["--device", device])
            if hcas:
                flags.append("--runtime-flag=rdmaproxy")
        if spec.get("shared"):
            # Every file there is the Sandbox's account's, whoever made it; on the host, the
            # job's account owns them all, as the shared file system lets it.
            given = dict(spec["shared"])  # type: ignore[call-overload]
            shared = str(Path.cwd().parent / str(given["path"]))
            owner = in_namespace(
                command, "account", stored["directory"], node["image"], str(given["account"])
            )
            flags += [
                f"--volume={shared}:{SHARED}" + (":ro" if given["readonly"] else ""),
                f"--runtime-flag=shared-mount={SHARED}={owner}",
            ]
        mounts, runtime_flags, server = run_container(command, flags, stored, name, disk, node)
        if not deviceless:
            within(server, limit)
        # A bridge outlives its opener. It must not hold the step lock that removal needs.
        set_network(
            base_command if deviceless else command,
            directory,
            sealing,
            linked=deviceless,
            sealed=spec["sealed"],
            initial=True,
        )
        conmon = int(output(*command, "inspect", "--format", "{{.State.ConmonPid}}", name))
        if legacy or delegated is not None:
            verify = within if legacy else delegated.verify_process
            verify(conmon, limit)
            verify(int(output(*command, "inspect", "--format", "{{.State.Pid}}", name)), limit)
        write(
            own / "ready",
            dict(
                container=name,
                network=sealing,
                deviceless=deviceless,
                runtime_flags=runtime_flags,
                image=node["image"],
                devices=gpus,
                step=index if delegated is not None else os.environ["SLURM_STEP_ID"],
                node=this_node(),
                hcas=hcas,
                volumes=[each["path"] for each in mounts if each["kind"] == "candidate"],
            ),
        )
        while True:
            # Orbit writes it, on another machine but for node 0: the directory is listed
            # first.
            order = read(box / "stop") if appeared(box / "stop") else ""
            if order == "save":
                saved = save(
                    command,
                    stored,
                    name,
                    environment,
                    node["image"],
                    # By the Sandbox's index alone, which its handle names on every node.
                    tag=f"{SNAPSHOT_REPOSITORY}:{index}",
                    max_layers=int(spec["max_layers"]),
                    python=str(spec["python"]),
                    end_processes=str(spec["end_processes"]),
                    runtime_flags=runtime_flags,
                    disk=disk,
                    legacy=legacy,
                    mounts=mounts,
                )
                write(own / "saved", saved)
                return
            if order:
                return
            if not alive(conmon):
                raise RuntimeError(f"the sandbox image command exited on {this_node()}")
            time.sleep(1)
    finally:
        if delegated is None or not delegated.sandboxes_in_job_cgroup:
            # Only a private step cgroup can report a host OOM for this Sandbox.
            (own / "memory").write_text(memory_events(limit))
        if job_cgroups or deviceless:
            remove(command, directory, name, disk, check_lookup=True)
        else:
            subprocess.run(
                [*command, "rm", "-f", "-t", "1", name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if pods:
                subprocess.run(
                    [*command, "pod", "rm", "-f", "-t", "1", *pods],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            # Its disk goes with it, but what its snapshot took.
            in_namespace(command, "unlay", stored["directory"], disk)


def save(
    command: list[str],
    stored: dict[str, str],
    name: str,
    environment: list[str],
    image: str,
    *,
    tag: str,
    max_layers: int,
    python: str,
    end_processes: str,
    legacy: bool = False,
    runtime_flags: list[str] = (),  # type: ignore[assignment]
    disk: str,
    mounts: list[dict[str, object]] = (),  # type: ignore[assignment]
) -> dict[str, object]:
    """Save a node of the Sandbox as an image in the node's store, which a Sandbox booted from
    the snapshot starts from there. Its processes end first, as a machine's do as it shuts
    down (``end_processes``, the engine's script, run by ``python``), but its first, which
    gVisor's Sandbox ends with. What the Sandbox wrote over ``image``, the image it booted
    from, is in its root's overlay, which gVisor alone sees: with the Sandbox paused, gVisor
    writes that overlay's upper layer out, which is applied, as it streams, to a container
    of ``image`` and the Sandbox's ``environment`` that never runs, through its mount, and
    that container is committed. A commit that a Sandbox booted from it would stack past
    ``max_layers`` with its own layer is flattened to one, which ``tag`` names. The snapshot
    keeps the top layer of each of the Sandbox's volume ``mounts``, on its ``disk``, where it
    is (:func:`hand_over`). The saved image's ID, its layers and each volume's stack."""
    directory = stored["directory"]
    holder = name + "-saved"
    subprocess.run(
        [*command, "create", "--name", holder, *environment, "--image-volume=ignore",
         "--network=none", image],
        check=True,
        stdout=subprocess.DEVNULL,
    )  # fmt: skip
    try:
        sandbox = output(*command, "inspect", "--format", "{{.Id}}", name)
        root = state_root(int(output(*command, "inspect", "--format", "{{.State.Pid}}", name)))
        subprocess.run(
            [*command, "kill", "--signal", "STOP", name], check=True, stdout=subprocess.DEVNULL
        )
        subprocess.run(
            [*command, *runtime_flags, "exec", "--user", "0", name, python, "-I", "-c",
             end_processes],
            check=True,
            stdout=subprocess.DEVNULL,
        )  # fmt: skip
        # Paused, so that what it holds is one moment's.
        pause, resume = [*command, "pause", name], [*command, "unpause", name]
        if legacy:
            # Rootless Podman refuses pause on v1. runsc stops the guest itself.
            runtime = [*command, "unshare", stored["runsc"], "--root", root]
            pause, resume = [*runtime, "pause", sandbox], [*runtime, "resume", sandbox]
        subprocess.run(pause, check=True, stdout=subprocess.DEVNULL)
        exports = [
            [each["path"], layer_id(disk, each["number"])]
            for each in mounts
            if each["kind"] != "engine"
        ]
        try:
            in_namespace(
                command, "keep", directory, holder, stored["runsc"], root, sandbox,
                json.dumps(exports),
            )  # fmt: skip
        finally:
            subprocess.run(
                resume,
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        # Its first process, stopped, ends at once: what it held is saved.
        stop = [*command, "stop", "-t", "1", name]
        # A guest session whose process on Orbit's side was killed, an srun step's of another
        # node, ended with its step, and Podman's monitor of it too, before the monitor wrote
        # the session's exit: Podman stops the container, then fails as it waits for that
        # exit, but records the session ended, so a second stop finishes the first (AGENTS.md).
        if subprocess.run(stop, stdout=subprocess.DEVNULL).returncode:
            subprocess.run(stop, check=True, stdout=subprocess.DEVNULL)
        # Its overlay's file goes with it, before the commit takes as much again.
        subprocess.run([*command, "rm", "-f", "-t", "1", name], stdout=subprocess.DEVNULL)
        stacks = json.loads(
            in_namespace(
                command, "handover", directory,
                json.dumps(dict(id=disk, mounts=mounts, max_layers=max_layers)),
            )
        )  # fmt: skip
        snapshot = output(*command, "commit", "-q", holder, tag)
    finally:
        subprocess.run(
            [*command, "rm", "-f", holder], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
    if layers_of(command, snapshot) + 1 > max_layers:
        snapshot = squash(command, directory, snapshot, tag)
    return dict(
        image=snapshot.removeprefix("sha256:"), layers=layers_of(command, snapshot), volumes=stacks
    )


def layers_of(command: list[str], image: str) -> int:
    """How many layers ``image`` stacks."""
    return int(output(*command, "image", "inspect", "--format", "{{len .RootFS.Layers}}", image))


def squash(command: list[str], directory: str, image: str, tag: str) -> str:
    """Rebuild ``image`` as ``tag`` in one layer, with its configuration, and remove it;
    the new image's ID."""
    context = tempfile.mkdtemp(dir=directory)
    try:
        Path(context, "Containerfile").write_text(f"FROM {image}\n")
        squashed = output(
            *command, "build", "--quiet", "--squash-all", "--pull=never", "--tag", tag,
            "--file", f"{context}/Containerfile", context,
        )  # fmt: skip
    finally:
        shutil.rmtree(context, ignore_errors=True)
    subprocess.run([*command, "rmi", image], check=False, stdout=subprocess.DEVNULL)
    return squashed


def export(
    command: list[str], directory: str, image: str, destination: str, layers: list[str]
) -> None:
    """Write a snapshot to the shared file system, from which another allocation loads it:
    its image, and each of its volume ``layers`` beside it, ``<destination stem>.<layer>.tar``.
    Neither is compressed, as one gzip process is the slowest part: see this Provider's
    AGENTS.md."""
    path = Path.cwd().parent / destination
    path.parent.mkdir(mode=0o700, exist_ok=True)
    temporary = path.with_name(path.name + ".part")
    with temporary.open("wb") as file:
        if subprocess.run([*command, "save", image], stdout=file, check=False).returncode:
            temporary.unlink()
            raise RuntimeError(f"could not export {image}")
    for layer in layers:
        archive = path.with_name(layer_archive(path.name, layer))
        part = archive.with_name(archive.name + ".part")
        subprocess.run(
            [*command, "unshare", *TAR, "-cf", str(part), "-C", f"{directory}/{LAYERS}/{layer}/",
             "."],
            check=True,
        )  # fmt: skip
        part.replace(archive)
    temporary.replace(path)


def layer_archive(image_archive: str, layer: str) -> str:
    """The name of a written-out snapshot's layer, beside its image's archive."""
    return f"{image_archive.removesuffix('.tar')}.{layer}.tar"


def memory_scope(memory_mb: int) -> Path:
    """Verify the kernel applied the scope's limits before gVisor reads them."""
    group = own_cgroup()
    if (group / "memory.max").read_text().strip() != str(memory_mb << 20) or (
        group / "memory.swap.max"
    ).read_text().strip() != "0":
        raise RuntimeError(f"systemd did not enforce {memory_mb} MiB and zero swap at {group}")
    return group


def boot(directory: str, spec: dict[str, object]) -> dict[str, object]:
    """Start a Sandbox of a machine's own store ``directory``, outside any job: its container
    ``name`` under Orbit's runsc, over its disk and volumes, on its own network namespace of
    pasta's, or on a link of the store's own where the machine has no ``/dev/net/tun``
    (:func:`lay_link`), sealed where ``spec`` asks, its processes on ``spec``'s CPUs and with
    its ``gpus`` where it names them. Nothing of this process's holds it: it runs until it is
    removed. Its volumes, the runtime flags every later command of Podman's gives it, its
    disk's server's pid and its Sentry's, which the machine's ``nvidia-smi`` lists."""
    command = podman(directory)
    name, disk = str(spec["name"]), str(spec["disk_id"])
    stored = dict(directory=directory, runsc=str(spec["runsc"]), ptq=str(spec["ptq"]))
    limit = memory_scope(int(spec["memory_mb"]))  # type: ignore[call-overload]
    #: Without /dev/fuse and /dev/net/tun (``[sandbox.podman].deviceless``).
    deviceless = bool(spec.get("deviceless"))
    flags = creating(
        command,
        stored,
        name,
        disk,
        environment=list(spec["environment"]),  # type: ignore[call-overload]
        shm_mb=int(spec["shm_mb"]),  # type: ignore[call-overload]
        runtime_args=list(spec["runtime_args"]),  # type: ignore[call-overload]
        limit=limit,
        size_mb=int(spec["disk"]["disk_mb"]) if deviceless else None,  # type: ignore[index]
    )
    flags.append("--cgroups=no-conmon")
    if spec.get("gpus"):
        flags += attaching(str(gpu) for gpu in spec["gpus"])  # type: ignore[attr-defined]
    if spec.get("cpus"):
        # conmon, runsc and the Sentry inherit it, and gVisor counts its CPUs by it.
        os.sched_setaffinity(0, [int(cpu) for cpu in spec["cpus"]])  # type: ignore[attr-defined]
    try:
        flags += single_network(command, directory, name, deviceless=deviceless)
        mounts, runtime_flags, server = run_container(command, flags, stored, name, disk, spec)
        set_network(
            command, directory, name, linked=deviceless, sealed=bool(spec["sealed"]), initial=True
        )
        sentry = int(output(*command, "inspect", "--format", "{{.State.Pid}}", name))
        within(sentry, limit)
    except BaseException:
        with contextlib.suppress(Exception):
            remove(command, directory, name, disk)
        raise
    return dict(mounts=mounts, runtime_flags=runtime_flags, server=server, pid=sentry)


def remove(
    command: list[str], directory: str, name: str, disk: str, *, check_lookup: bool = False
) -> None:
    """Remove a Sandbox's container ``name`` and its ``disk``, but what its snapshot took;
    either may be gone already. A container that is still there keeps its disk, and the
    failure its record, by which a later removal tries again."""
    remove_container(command, name, check_lookup=check_lookup)
    if (Path(directory) / LINKS / name).is_dir():
        close_link(command, directory, name, gone=True)
        in_namespace(command, "unlink", directory, name)
    in_namespace(command, "unlay", directory, disk)


def remove_container(command: list[str], name: str, *, check_lookup: bool = True) -> None:
    removed = subprocess.run([*command, "rm", "-f", "-t", "1", name], stdout=subprocess.DEVNULL)
    if removed.returncode:
        exists = subprocess.run([*command, "container", "exists", name], stdout=subprocess.DEVNULL)
        # Job-mode cleanup must establish that the container is gone before releasing its lease.
        if exists.returncode == 0 or (check_lookup and exists.returncode != 1):
            raise RuntimeError(f"podman could not remove the container {name}")


def sealed(command: list[str], name: str) -> bool:
    """Whether :func:`network` sealed the network namespace of the container ``name``: its
    interface's egress drops every packet."""
    namespace = output(*command, "inspect", "-f", "{{.NetworkSettings.SandboxKey}}", name)
    net = [*command, "unshare", "nsenter", "--net=" + namespace]
    for link in json.loads(output(*net, "ip", "-j", "link")):
        if link["ifname"] not in ("lo", GROUP_INTERFACE):
            shown = output(*net, "tc", "filter", "show", "dev", link["ifname"], "egress")
            return "matchall" in shown and "action drop" in shown
    return False


def frame(directory: str) -> None:
    """Prepare the image ``recipe.json`` describes in a machine's own store ``directory``, as
    a preparation job does in its own (:func:`framed`), and keep it there, tagged, as Podman
    removes an untagged image with the last image committed over it; record it in
    ``prepared``."""
    command = podman(directory)
    prepared = framed(command, json.loads(Path("recipe.json").read_text()))
    image = str(prepared["image"])
    subprocess.run(
        [*command, "tag", image, f"{LOADED_REPOSITORY}:{image.removeprefix('sha256:')[:12]}"],
        check=True,
    )
    write("prepared", prepared)


#: Where the system keeps its administration tools, tc, ip and nsenter among them, which a
#: job's PATH can lack: a PBS job starts from none of its submitter's environment.
SYSTEM_PATH = ("/usr/local/sbin", "/usr/sbin", "/sbin")


def main() -> None:
    path = os.environ.get("PATH", "").split(os.pathsep)
    os.environ["PATH"] = os.pathsep.join([*path, *(d for d in SYSTEM_PATH if d not in path)])
    mode, args = sys.argv[1], sys.argv[2:]
    if mode == "engine":
        launch_engine(*args)
        return
    if mode == "run-engine":
        run_engine(*args)
        return
    if mode == "step-command":
        sys.exit(step_command(args[0], args[1:]))
    if mode == "remove-step":
        # An unmount can stall in the kernel. The supervisor keeps serving other steps.
        signal.signal(signal.SIGALRM, terminated)
        signal.alarm(GROUP_TIMEOUT_SEC)
        remove_step(*args)
        return
    if mode == "supervise":
        try:
            supervise()
        except Exception as exc:
            if not Path("ready").exists():
                write("error", str(exc))
            raise
        return
    if mode == "hold":
        try:
            hold()
        except Exception as exc:
            if not Path("ready").exists():
                write("error", f"{this_node()}: {exc}")
            raise
        return
    if mode in ("prepare", "build"):
        try:
            if mode == "prepare":
                prepare()
            else:
                build(args[0])
        except Exception as exc:
            write("error", str(exc))
            raise
        return
    if mode in ("group", "wireguard"):
        # Their input holds a private key, which goes by a pipe, never by a command line.
        (group if mode == "group" else wireguard)(json.loads(sys.stdin.read()))
        return
    if mode == "keep":
        keep(*args)
        return
    if mode == "layer":
        # Docker's: the upper layer of one of gVisor's overlays that stdin streams, kept in
        # the empty directory ``args[0]``, in its rootless daemon's namespaces.
        apply_upper(sys.stdin.buffer, args[0], layer=True)
        return
    if mode in ("disk", "handover"):
        print(json.dumps((lay_disk if mode == "disk" else hand_over)(args[0], json.loads(args[1]))))
        return
    if mode == "unlay":
        unlay(args[0], args[1])
        return
    if mode in ("link", "unlink"):
        (lay_link if mode == "link" else unlay_link)(*args)
        return
    if mode == "bridge":
        bridge(*args)
        return
    if mode == "account":
        print(account(args[0], args[1], args[2]))
        return
    if mode == "copy":
        # A Sandbox's shared directory, below the cache, from a snapshot's.
        copy_tree(str(Path.cwd().parent / args[0]), str(Path.cwd().parent / args[1]))
        return
    if mode == "release":
        # Detach Podman's private namespace, its overlay mounts and the Sandboxes' disks
        # before removing their backing directories.
        unmount_below(args[0])
        subprocess.run(["rm", "-rf", "--one-file-system", "--", args[0]], check=True)
        return
    if mode == "start":
        try:
            start(args[0])
        except Exception as exc:
            write(SANDBOXES / args[0] / "error", str(exc))
            raise
        return
    # A machine's own store, outside any job, which each of these names first: a Podman
    # Provider's, run by Orbit itself.
    if mode == "scope":
        print(memory_scope(int(args[1])))
        return
    if mode == "boot":
        print(json.dumps(boot(args[0], json.loads(args[1]))))
        return
    if mode == "remove":
        remove(podman(args[0]), *args)
        return
    if mode == "network":
        command = podman(args[0])
        # On a link of the store's own, where the machine gave it no pasta's.
        linked = (Path(args[0]) / LINKS / args[1]).is_dir()
        if args[2] == "state":
            state = link_sealed(command, *args[:2]) if linked else sealed(command, args[1])
            print(json.dumps(state))
        else:
            set_network(command, *args[:2], linked=linked, sealed=args[2] == "block")
        return
    if mode == "save":
        given = json.loads(args[1])
        command = podman(args[0])
        stored = dict(directory=args[0], runsc=given.pop("runsc"))
        name = given.pop("name")
        saved = save(command, stored, name, **given)
        # Stopped, it sends nothing: what carried its link ends, where it had one.
        close_link(command, args[0], name, gone=True)
        print(json.dumps(saved))
        return
    if mode == "runtime":
        found = runtime(podman(args[0]), Path(args[0]), args[1], args[2])
        print(found)
        return
    if mode == "frame":
        frame(args[0])
        return
    if mode == "write-out":
        # A snapshot of the store with its volume layers, or an image prepared there, to a
        # shared file system, from which another machine's store loads it.
        export(podman(args[0]), args[0], args[1], args[2], args[3:])
        return
    if mode == "import":
        # One another machine wrote out, tagged ``args[3]``, and its layers, by layer.
        command = podman(args[0])
        load(command, args[1], args[2], args[3])
        load_layers(command, args[0], {args[i]: args[i + 1] for i in range(4, len(args), 2)})
        return
    stored = node_store()
    command = podman(stored["directory"])
    if mode in ("block", "open", "exec"):
        # This node's part of the Sandbox: a Sandbox spans the job's first nodes.
        rank = job_nodes().index(this_node())
        box = json.loads((SANDBOXES / args[0] / NODES / str(rank) / "ready").read_text())
    if mode in ("block", "open"):
        set_network(
            command,
            stored["directory"],
            box["network"],
            linked=box.get("deviceless", False),
            sealed=mode == "block",
        )
    elif mode == "exec":
        os.execvp(
            command[0],
            [
                *command,
                *box["runtime_flags"],
                "exec",
                "-i",
                "--user",
                "0",
                "--workdir",
                "/",
                box["container"],
                *args[1:],
            ],
        )
    elif mode == "rmi":
        # By its tag: a snapshot that a later one was committed over stays as that one's
        # parent, and removing it only untags it.
        subprocess.run(
            [*command, "rmi", f"{SNAPSHOT_REPOSITORY}:{args[0]}"],
            check=True,
            stdout=subprocess.DEVNULL,
        )
    elif mode == "export":
        export(command, stored["directory"], args[0], args[1], args[2:])
    elif mode == "load":
        # An image, and the layers of a snapshot an earlier job wrote out, by layer.
        load(command, args[0], args[1])
        load_layers(
            command, stored["directory"], {args[i]: args[i + 1] for i in range(2, len(args), 2)}
        )
    elif mode == "drop":
        layers = [f"{stored['directory']}/{LAYERS}/{layer}" for layer in args]
        subprocess.run(
            [*command, "unshare", "rm", "-rf", "--one-file-system", "--", *layers], check=True
        )
    else:
        raise ValueError(mode)


if __name__ == "__main__":
    configure_podman(Path(__file__).parent)
    settings = Path(__file__).with_name("delegated.json")
    if settings.is_file():
        helper = runpy.run_path(str(settings.with_name("delegated_worker.py")))
        delegated = helper["Delegated"](json.loads(settings.read_text()))
    main()
