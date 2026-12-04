"""The part of Podman's command line the cluster worker uses, for compute nodes with no Podman.
Staged beside the worker and run by its Python.

- The store is in a user namespace of the account's subordinate IDs, held by a pause process
  as rootless Podman holds its own; every command joins it.
- An image is a stack of directory layers; a container's root is a kernel overlay of them.
- A container is ``runsc run`` under a monitor process, as under conmon, on a network
  namespace pasta connects. A build's ``RUN`` steps run under crun.

Anything else fails with Podman's exit status 125, naming what is not supported.
"""

from __future__ import annotations

import contextlib
import ctypes
import dataclasses
import fcntl
import fnmatch
import hashlib
import json
import os
import platform
import pwd
import re
import resource
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import NoReturn

CLONE_NEWUSER, CLONE_NEWNS, CLONE_NEWNET = 0x10000000, 0x00020000, 0x40000000
LIBC = ctypes.CDLL(None, use_errno=True)
#: Rootless Podman's default capabilities.
CAPABILITIES = [
    "CAP_CHOWN", "CAP_DAC_OVERRIDE", "CAP_FOWNER", "CAP_FSETID", "CAP_KILL",
    "CAP_NET_BIND_SERVICE", "CAP_SETFCAP", "CAP_SETGID", "CAP_SETPCAP", "CAP_SETUID",
    "CAP_SYS_CHROOT",
]  # fmt: skip
DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
NOFILE = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
if NOFILE == resource.RLIM_INFINITY:
    NOFILE = 1048576
#: The proxies a build's RUN steps get from this process's environment, either case.
PROXIES = ("http_proxy", "https_proxy", "ftp_proxy", "no_proxy")
#: How tar keeps a layer: owners by number, overlay whiteouts and opaque directories.
TAR = ["tar", "--xattrs", "--xattrs-include=user.*", "--numeric-owner"]
CDI_DIRS = ("/etc/cdi", "/var/run/cdi")
MASKED = [
    "/proc/acpi", "/proc/kcore", "/proc/keys", "/proc/latency_stats", "/proc/timer_list",
    "/proc/timer_stats", "/proc/sched_debug", "/proc/scsi", "/sys/firmware",
]  # fmt: skip
READONLY = [
    "/proc/asound",
    "/proc/bus",
    "/proc/fs",
    "/proc/irq",
    "/proc/sys",
    "/proc/sysrq-trigger",
]


class Failure(Exception):
    """What Podman reports as ``Error: ...`` with exit status 125."""


def fail(message: str) -> NoReturn:
    raise Failure(message)


def run(*argv: str, check: bool = True, **kwargs) -> subprocess.CompletedProcess:
    done = subprocess.run(list(argv), **kwargs)
    if check and done.returncode:
        detail = done.stderr.decode(errors="replace").strip() if done.stderr else ""
        fail(f"{shlex.join(argv)} exited {done.returncode}" + (f": {detail}" if detail else ""))
    return done


def output(*argv: str) -> str:
    return run(*argv, capture_output=True).stdout.decode().strip()


@dataclasses.dataclass
class Options:
    """The global options the worker gives: the store's directories, and the runtime flags it
    names before a subcommand."""

    root: str = ""
    runroot: str = ""
    tmpdir: str = ""
    runtime_flags: list[str] = dataclasses.field(default_factory=list)


def take(argv: list[str], i: int) -> tuple[str, str, int]:
    """Option ``argv[i]`` and its value, given as ``--name=value`` or ``--name value``."""
    name, eq, value = argv[i].partition("=")
    if eq:
        return name, value, i + 1
    if i + 1 >= len(argv):
        fail(f"option {name} needs a value")
    return name, argv[i + 1], i + 2


#: The global options the worker gives, each with a value; ``--volumepath`` and
#: ``--storage-opt`` are accepted and ignored.
GLOBAL = {"--root", "--runroot", "--tmpdir", "--volumepath", "--storage-opt", "--runtime-flag"}


def parse_global(argv: list[str]) -> tuple[Options, list[str]]:
    options = Options()
    i = 0
    while i < len(argv) and argv[i].startswith("--"):
        name = argv[i].partition("=")[0]
        if name not in GLOBAL:
            fail(f"unsupported global option {argv[i]}")
        name, value, i = take(argv, i)
        if name == "--runtime-flag":
            options.runtime_flags.append(value)
        elif name in ("--root", "--runroot", "--tmpdir"):
            setattr(options, name[2:], os.path.abspath(value))
    if not options.root or not options.runroot:
        fail("--root and --runroot are required")
    options.tmpdir = options.tmpdir or os.path.join(options.root, "tmp")
    return options, argv[i:]


def parse(
    argv: list[str], flags: set[str], values: set[str]
) -> tuple[dict[str, list[str]], list[str]]:
    """A subcommand's options, each a list of its values ('' for a flag), and the
    positional arguments from the first one on."""
    found: dict[str, list[str]] = {}
    i = 0
    while i < len(argv) and argv[i].startswith("-") and argv[i] != "-":
        if argv[i] == "--":
            i += 1
            break
        name = argv[i].partition("=")[0]
        if name in flags:
            value = argv[i].partition("=")[2] if "=" in argv[i] else ""
            found.setdefault(name, []).append(value)
            i += 1
        elif name in values:
            name, value, i = take(argv, i)
            found.setdefault(name, []).append(value)
        else:
            fail(f"unsupported option {argv[i]}")
    return found, argv[i:]


def subrange(path: str) -> tuple[str, str]:
    user, uid = pwd.getpwuid(os.getuid()).pw_name, str(os.getuid())
    with open(path) as file:
        for line in file:
            fields = line.strip().split(":")
            if len(fields) == 3 and fields[0] in (user, uid):
                return fields[1], fields[2]
    fail(f"no range for {user} in {path}")


def ns_of(pid: str) -> int:
    return os.stat(f"/proc/{pid}/ns/user").st_ino


def pause_pid(runroot: Path) -> str | None:
    with contextlib.suppress(OSError, ValueError):
        pid = (runroot / "pause.pid").read_text().strip()
        if int(pid) > 0 and alive(int(pid)):
            ns_of(pid)
            return pid
    return None


def start_pause(runroot: Path) -> str:
    """A process in a new user and mount namespace that maps the account to root and its
    subordinate range above it, which lives as long as ``runroot`` does."""
    (su, sc), (sg, gc) = subrange("/etc/subuid"), subrange("/etc/subgid")
    ready_r, ready_w = os.pipe()
    go_r, go_w = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.setsid()
            for fd in range(3, 1024):
                if fd not in (ready_w, go_r):
                    with contextlib.suppress(OSError):
                        os.close(fd)
            if LIBC.unshare(CLONE_NEWUSER | CLONE_NEWNS) != 0:
                os._exit(1)
            os.write(ready_w, b"1")
            if os.read(go_r, 1) != b"1":
                os._exit(1)
            os.setresgid(0, 0, 0)
            os.setresuid(0, 0, 0)
            subprocess.run(["mount", "--make-rprivate", "/"], check=False)
            null = os.open("/dev/null", os.O_RDWR)
            for fd in (0, 1, 2):
                os.dup2(null, fd)
            os.write(ready_w, b"2")
            os.close(ready_w)
            signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
            while runroot.is_dir():
                time.sleep(2)
        finally:
            os._exit(0)
    os.close(ready_w)
    os.close(go_r)
    if os.read(ready_r, 1) != b"1":
        fail("could not make a user namespace")
    mapped = (
        subprocess.run(["newuidmap", str(pid), "0", str(os.getuid()), "1", "1", su, sc]).returncode
        == 0
        and subprocess.run(
            ["newgidmap", str(pid), "0", str(os.getgid()), "1", "1", sg, gc]
        ).returncode
        == 0
    )
    os.write(go_w, b"1" if mapped else b"0")
    os.close(go_w)
    if not mapped or os.read(ready_r, 1) != b"2":
        fail("could not map the subordinate IDs into the user namespace")
    os.close(ready_r)
    (runroot / "pause.pid").write_text(str(pid))
    return str(pid)


def enter(options: Options) -> None:
    """Join the pause process's namespaces, made first, unless already in them: this
    command again, through nsenter, in the same directory."""
    runroot = Path(options.runroot)
    runroot.mkdir(parents=True, exist_ok=True)
    pid = pause_pid(runroot)
    if pid is not None and ns_of("self") == ns_of(pid):
        return
    with locked(runroot / "pause.lock"):
        pid = pause_pid(runroot) or start_pause(runroot)
    if ns_of("self") == ns_of(pid):
        return
    os.execvp(
        "nsenter",
        ["nsenter", f"--target={pid}", "--user", "--mount", "--preserve-credentials",
         f"--wd={os.getcwd()}", sys.executable, "-I", os.path.abspath(__file__), *sys.argv[1:]],
    )  # fmt: skip


@contextlib.contextmanager
def locked(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(file, fcntl.LOCK_UN)


class Store:
    """Images by ID, their names, layers and containers, below ``--root``; containers'
    runtime state below ``--runroot``."""

    def __init__(self, options: Options) -> None:
        self.options = options
        self.root = Path(options.root)
        self.runroot = Path(options.runroot)
        for each in (self.root / "layers", self.root / "overlay", self.root / "containers",
                     self.runroot / "runsc", self.runroot / "crun", self.runroot / "netns",
                     Path(options.tmpdir)):  # fmt: skip
            each.mkdir(parents=True, exist_ok=True)
        self.index_path = self.root / "store.json"
        self.lock_path = self.root / "store.lock"
        self.pending: dict[str, Path] = {}

    @contextlib.contextmanager
    def index(self):
        """The store's index, written back when the block ends without an error."""
        with locked(self.lock_path):
            data = self._load()
            yield data
            temporary = self.index_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(data))
            temporary.replace(self.index_path)

    def read(self) -> dict:
        with locked(self.lock_path):
            return self._load()

    def _load(self) -> dict:
        if not self.index_path.exists():
            return {"images": {}, "tags": {}, "containers": {}}
        return json.loads(self.index_path.read_text())

    def layer(self, lid: str) -> Path:
        return self.pending.get(lid, self.root / "layers" / lid)

    def new_layer(self) -> tuple[str, Path]:
        lid = uuid.uuid4().hex[:16]
        # A build can mount its own unfinished stages. Other commands see each layer only
        # once add_image publishes it under the same lock the collector uses.
        path = self.root / "layers" / ("." + lid)
        path.mkdir(mode=0o755)
        self.pending[lid] = path
        return lid, path

    # --- names

    @staticmethod
    def normalize(name: str) -> str:
        """A reference as Podman names it: a registry, a repository and a tag."""
        name = name.removeprefix("sha256:") if re.fullmatch(r"sha256:[0-9a-f]{64}", name) else name
        name, _, digest = name.partition("@")
        first, _, rest = name.partition("/")
        if not rest:
            name = "docker.io/library/" + name
        elif not ("." in first or ":" in first or first == "localhost"):
            name = "docker.io/" + name
        repository, _, last = name.rpartition("/")
        if repository == "docker.io":
            repository = "docker.io/library"
        if digest:
            return f"{repository}/{last.partition(':')[0]}@{digest}"
        return f"{repository}/{last}" if ":" in last else f"{repository}/{last}:latest"

    def resolve(self, ref: str, data: dict | None = None) -> str | None:
        """The ID of the image ``ref`` names: an ID, a unique prefix of one, or a name."""
        data = data if data is not None else self.read()
        bare = ref.removeprefix("sha256:")
        if bare in data["images"]:
            return bare
        if re.fullmatch(r"[0-9a-f]{6,64}", bare):
            found = [i for i in data["images"] if i.startswith(bare)]
            if len(found) == 1:
                return found[0]
        for name in (ref, self.normalize(ref)):
            if name in data["tags"]:
                return data["tags"][name]
        return None

    def image(self, ref: str) -> dict:
        data = self.read()
        image_id = self.resolve(ref, data)
        if image_id is None:
            fail(f"{ref}: image not known")
        return data["images"][image_id]

    def add_image(self, meta: dict, names: list[str] = (), *, unpacked: Path | None = None) -> str:
        meta.setdefault("id", hashlib.sha256(json.dumps(
            {"layers": meta["layers"], "config": meta["config"], "nonce": uuid.uuid4().hex}
        ).encode()).hexdigest())  # fmt: skip
        with self.index() as data:
            for lid in meta["layers"]:
                if unpacked is not None:
                    target = self.root / "layers" / lid
                    if not target.exists():
                        (unpacked / lid).rename(target)
                elif lid in self.pending:
                    self.pending[lid].rename(self.root / "layers" / lid)
                    del self.pending[lid]
            data["images"][meta["id"]] = meta
            for name in names:
                data["tags"][self.normalize(name)] = meta["id"]
        return meta["id"]

    def container(self, ref: str) -> dict | None:
        data = self.read()
        cid = data["containers"].get(ref)
        if cid is None:
            found = [c for c in data["containers"].values() if c.startswith(ref)]
            cid = found[0] if len(found) == 1 else None
        if cid is None:
            return None
        path = self.root / "containers" / cid / "meta.json"
        return json.loads(path.read_text()) if path.is_file() else None

    def save_container(self, meta: dict) -> None:
        path = self.root / "containers" / meta["id"] / "meta.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(meta))
        temporary.replace(path)

    def containers(self, data: dict) -> list[dict]:
        """The records of the containers the index ``data`` names, but one still being made."""
        paths = [
            self.root / "containers" / cid / "meta.json" for cid in data["containers"].values()
        ]
        return [json.loads(path.read_text()) for path in paths if path.is_file()]

    def collect(self) -> None:
        """Remove the layers no image or container holds."""
        with self.index() as data:
            held = {lid for image in data["images"].values() for lid in image["layers"]}
            held.update(lid for meta in self.containers(data) for lid in meta["layers"])
            for path in (self.root / "layers").iterdir():
                if path.name not in held and not path.name.startswith("."):
                    run("rm", "-rf", "--one-file-system", str(path))


def mount_overlay(
    store: Store, layers: list[str], upper: Path | None, work: Path | None, target: Path
) -> None:
    target.mkdir(parents=True, exist_ok=True)
    lowers = ":".join(str(store.layer(lid)) for lid in reversed(layers))
    if upper is None:
        if len(layers) == 1:
            run("mount", "--bind", "-o", "ro", str(store.layer(layers[0])), str(target))
            return
        options = f"lowerdir={lowers},userxattr"
    else:
        options = f"lowerdir={lowers},upperdir={upper},workdir={work},userxattr"
    run("mount", "-t", "overlay", "overlay", "-o", options, str(target))


def unmount(target: Path) -> None:
    if os.path.ismount(target):
        run("umount", str(target), check=False)
        if os.path.ismount(target):
            run("umount", "-l", str(target))


def account(rootfs: Path, user: str) -> tuple[int, int, list[int], str]:
    """``user``'s uid, gid, groups and home in the image whose files are at ``rootfs``."""
    name, _, group = (user or "0").partition(":")
    passwd = []
    with contextlib.suppress(OSError):
        passwd = [line.split(":") for line in (rootfs / "etc/passwd").read_text().splitlines()]
    groups = []
    with contextlib.suppress(OSError):
        groups = [line.split(":") for line in (rootfs / "etc/group").read_text().splitlines()]
    uid, gid, home, login = None, None, "/", name
    for fields in passwd:
        if len(fields) >= 6 and (fields[0] == name or fields[2] == name):
            uid, gid, home, login = int(fields[2]), int(fields[3]), fields[5], fields[0]
            break
    if uid is None:
        if not name.isdigit():
            fail(f"user {name} is not in the image's /etc/passwd")
        uid, gid = int(name), int(name) if not group else 0
        home = "/" if uid else "/root"
    if group:
        match = [f for f in groups if len(f) >= 3 and (f[0] == group or f[2] == group)]
        if match:
            gid = int(match[0][2])
        elif group.isdigit():
            gid = int(group)
        else:
            fail(f"group {group} is not in the image's /etc/group")
    extra = sorted(
        {int(f[2]) for f in groups if len(f) >= 4 and login in f[3].split(",") and int(f[2]) != gid}
    )
    return uid, gid, extra, home or "/"


def base_spec(
    rootfs: Path, process: dict, *, hostname: str, shm_mb: int = 64, sysfs: bool = True
) -> dict:
    mounts = [
        {"destination": "/proc", "type": "proc", "source": "proc"},
        {"destination": "/dev", "type": "tmpfs", "source": "tmpfs",
         "options": ["nosuid", "strictatime", "mode=755", "size=65536k"]},
        {"destination": "/dev/pts", "type": "devpts", "source": "devpts",
         "options": ["nosuid", "noexec", "newinstance", "ptmxmode=0666", "mode=0620"]},
        {"destination": "/dev/shm", "type": "tmpfs", "source": "shm",
         "options": ["nosuid", "noexec", "nodev", "mode=1777", f"size={shm_mb}m"]},
        {"destination": "/dev/mqueue", "type": "mqueue", "source": "mqueue",
         "options": ["nosuid", "noexec", "nodev"]},
        {"destination": "/sys", "type": "sysfs", "source": "sysfs",
         "options": ["nosuid", "noexec", "nodev", "ro"]}
        if sysfs else
        {"destination": "/sys", "type": "bind", "source": "/sys",
         "options": ["rbind", "nosuid", "noexec", "nodev", "ro"]},
    ]  # fmt: skip
    if sysfs:
        # The Sandbox's own cgroups, as Podman mounts them: gVisor's, where Orbit's guest reads
        # the Sentry's OOM kills (memory.oom_control).
        mounts.append({"destination": "/sys/fs/cgroup", "type": "cgroup", "source": "cgroup",
                       "options": ["nosuid", "noexec", "nodev", "relatime", "ro"]})  # fmt: skip
    return {
        "ociVersion": "1.0.2",
        "process": process,
        "root": {"path": str(rootfs), "readonly": False},
        "hostname": hostname,
        "mounts": mounts,
        "linux": {
            "namespaces": [{"type": "pid"}, {"type": "ipc"}, {"type": "uts"}, {"type": "mount"}],
            "devices": [],
            "maskedPaths": MASKED,
            "readonlyPaths": READONLY,
        },
        "annotations": {},
    }


def process_spec(
    rootfs: Path, config: dict, args: list[str], env: list[str], caps: list[str] = ()
) -> dict:
    """The image's process ``args``, as its configuration runs it, with ``env`` and the
    capabilities ``caps`` added."""
    capabilities = list(dict.fromkeys([*CAPABILITIES, *caps]))
    uid, gid, extra, home = account(rootfs, config.get("User") or "0")
    merged = {item.partition("=")[0]: item for item in [*(config.get("Env") or []), *env]}
    merged.setdefault("PATH", "PATH=" + DEFAULT_PATH)
    merged.setdefault("HOME", "HOME=" + home)
    merged.setdefault("container", "container=podman")
    return {
        "terminal": False,
        "user": {"uid": uid, "gid": gid, "additionalGids": extra},
        "args": args,
        "env": list(merged.values()),
        "cwd": config.get("WorkingDir") or "/",
        "capabilities": {key: capabilities for key in ("bounding", "effective", "permitted")},
        # As high as this process may raise it, as rootless Podman sets it: no higher.
        "rlimits": [{"type": "RLIMIT_NOFILE", "hard": NOFILE, "soft": NOFILE}],
        "noNewPrivileges": False,
    }


def bind(source: str, destination: str, readonly: bool = False) -> dict:
    return {"destination": destination, "type": "bind", "source": source,
            "options": ["rbind", "ro" if readonly else "rw"]}  # fmt: skip


def command_of(config: dict, override: list[str]) -> list[str]:
    entry = config.get("Entrypoint") or []
    cmd = override or config.get("Cmd") or []
    args = [*entry, *cmd]
    if not args:
        fail("the image names no command to run")
    return args


def cdi_specs() -> list[dict]:
    """The node's CDI specs. PyYAML is one of the packages of the engine whose Python runs
    this."""
    import yaml

    return [
        yaml.safe_load(path.read_text())
        for directory in CDI_DIRS
        for path in sorted(Path(directory).glob("*"))
        if path.suffix in (".json", ".yaml", ".yml")
    ]


def cdi_edits(names: list[str]) -> list[dict]:
    """The container edits of the CDI devices ``names`` (``kind=name``), each spec's own
    edits once."""
    edits = []
    specs = cdi_specs()
    for qualified in names:
        kind, _, name = qualified.partition("=")
        for spec in specs:
            if spec.get("kind") != kind:
                continue
            for device in spec.get("devices", []):
                if device.get("name") == name:
                    if spec.get("containerEdits") and id(spec) not in [e[0] for e in edits]:
                        edits.append((id(spec), spec["containerEdits"]))
                    edits.append((None, device.get("containerEdits") or {}))
                    break
            else:
                continue
            break
        else:
            fail(f"no CDI device {qualified} in {' or '.join(CDI_DIRS)}")
    return [edit for _, edit in edits]


def apply_cdi(spec: dict, rootfs: Path, edits: list[dict], preload: Path | None = None) -> None:
    """Add the devices, mounts and variables of CDI ``edits`` to ``spec``, and do in the
    container's disk what their hooks would: the library links and the loader's folders.
    Orbit registers the libraries itself once the Sandbox runs (``ldconfig``)."""
    env = {item.partition("=")[0]: item for item in spec["process"]["env"]}
    folders: list[str] = []
    for edit in edits:
        for item in edit.get("env") or []:
            env.setdefault(item.partition("=")[0], item)
        for node in edit.get("deviceNodes") or []:
            add_device(spec, node.get("hostPath") or node["path"], node["path"])
        for mount in edit.get("mounts") or []:
            options = [
                o
                for o in mount.get("options") or []
                if o in ("ro", "rw", "nosuid", "nodev", "noexec")
            ]
            spec["mounts"].append({"destination": mount["containerPath"], "type": "bind",
                                   "source": mount["hostPath"],
                                   "options": ["rbind", *options]})  # fmt: skip
        for hook in edit.get("hooks") or []:
            args = hook.get("args") or []
            if "create-symlinks" in args:
                for i, arg in enumerate(args):
                    pair = (
                        args[i + 1]
                        if arg == "--link" and i + 1 < len(args)
                        else (arg if "::" in arg else "")
                    )
                    if "::" in pair:
                        target, _, link = pair.partition("::")
                        path = rootfs / link.lstrip("/")
                        path.parent.mkdir(parents=True, exist_ok=True)
                        if not os.path.lexists(path):
                            os.symlink(target, path)
            if "update-ldcache" in args:
                folders += [
                    args[i + 1]
                    for i, arg in enumerate(args)
                    if arg == "--folder" and i + 1 < len(args)
                ]
    if preload is not None:
        # The NUMA fix's directory, its library ahead of any the image preloads.
        spec["mounts"].append(bind(str(preload), NUMA_FIX_DIR, True))
        ours = f"{NUMA_FIX_DIR}/{NUMA_FIX_LIBRARY}"
        theirs = env.get("LD_PRELOAD", "").partition("=")[2]
        env["LD_PRELOAD"] = "LD_PRELOAD=" + (f"{ours} {theirs}" if theirs else ours)
    if folders:
        conf = rootfs / "etc/ld.so.conf.d"
        conf.mkdir(parents=True, exist_ok=True)
        (conf / "000-cdi.conf").write_text("".join(f + "\n" for f in dict.fromkeys(folders)))
    spec["process"]["env"] = list(env.values())


def add_device(spec: dict, host: str, path: str) -> None:
    if any(d["path"] == path for d in spec["linux"]["devices"]):
        return
    status = os.stat(host)
    kind = "c" if stat.S_ISCHR(status.st_mode) else "b"
    spec["linux"]["devices"].append({
        "path": path, "type": kind, "major": os.major(status.st_rdev),
        "minor": os.minor(status.st_rdev), "fileMode": 0o666, "uid": 0, "gid": 0,
    })  # fmt: skip


#: Until Orbit's runsc prints a process's ``Mems_allowed`` as Linux does, a library preloaded
#: into a GPU Sandbox on a node with NUMA node IDs past 3 rewrites that line as the process reads
#: its own status: gVisor's 4-bit mask has libcuda write past an array of NUMA nodes (cluster
#: ``AGENTS.md``, "GPUs on NUMA nodes past 3").
NUMA_FIX_DIR = "/usr/local/lib/orbit-gvisor-numa"
NUMA_FIX_LIBRARY = "mems-allowed.so"
NUMA_FIX_SOURCE = r"""
#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <stdarg.h>
#include <stdio.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <unistd.h>

static const char line[] = "Mems_allowed:\t@MASK@\n";

static int own_status(const char *path) {
    char own[64];
    if (!path) return 0;
    if (!strcmp(path, "/proc/self/status") || !strcmp(path, "/proc/thread-self/status")) return 1;
    snprintf(own, sizeof own, "/proc/%d/status", getpid());
    return !strcmp(path, own);
}

static int rewritten(const char *path) {
    char buf[32768];
    ssize_t n = 0, r;
    int in = (int)syscall(SYS_openat, AT_FDCWD, path, O_RDONLY | O_CLOEXEC);
    if (in < 0) return -1;
    while (n < (ssize_t)sizeof buf - 1 && (r = read(in, buf + n, sizeof buf - 1 - n)) > 0) n += r;
    close(in);
    buf[n] = 0;
    int out = memfd_create("status", MFD_CLOEXEC);
    if (out < 0) return (int)syscall(SYS_openat, AT_FDCWD, path, O_RDONLY | O_CLOEXEC);
    for (char *at = buf, *next; at && *at; at = next) {
        next = strchr(at, '\n');
        size_t len = next ? (size_t)(++next - at) : strlen(at);
        if (!strncmp(at, "Mems_allowed:", 13)) write(out, line, sizeof line - 1);
        else write(out, at, len);
    }
    lseek(out, 0, SEEK_SET);
    return out;
}

#define OPEN(name) \
    int name(const char *path, int flags, ...) { \
        static int (*real)(const char *, int, ...); \
        va_list ap; va_start(ap, flags); int mode = va_arg(ap, int); va_end(ap); \
        if (own_status(path)) return rewritten(path); \
        if (!real) real = (int (*)(const char *, int, ...))dlsym(RTLD_NEXT, #name); \
        return real(path, flags, mode); \
    }
OPEN(open)
OPEN(open64)
#define OPENAT(name) \
    int name(int dir, const char *path, int flags, ...) { \
        static int (*real)(int, const char *, int, ...); \
        va_list ap; va_start(ap, flags); int mode = va_arg(ap, int); va_end(ap); \
        if (own_status(path)) return rewritten(path); \
        if (!real) real = (int (*)(int, const char *, int, ...))dlsym(RTLD_NEXT, #name); \
        return real(dir, path, flags, mode); \
    }
OPENAT(openat)
OPENAT(openat64)
#define FOPEN(name) \
    FILE *name(const char *path, const char *mode) { \
        static FILE *(*real)(const char *, const char *); \
        if (own_status(path)) { \
            int fd = rewritten(path); \
            return fd < 0 ? NULL : fdopen(fd, "r"); \
        } \
        if (!real) real = (FILE *(*)(const char *, const char *))dlsym(RTLD_NEXT, #name); \
        return real(path, mode); \
    }
FOPEN(fopen)
FOPEN(fopen64)
"""


def highest_numa_node() -> int:
    """The highest NUMA node ID the node may have, 0 where it says none."""
    try:
        text = Path("/sys/devices/system/node/possible").read_text().strip()
    except OSError:
        return 0
    return max((int(part.rpartition("-")[2]) for part in text.split(",") if part), default=0)


def mems_allowed(highest: int) -> str:
    """Node 0 alone, as Linux prints a nodemask, in words of 32 bits, the highest first: as many
    as node IDs up to ``highest`` need, and at least two. Linux prints the kernel's
    ``MAX_NUMNODES`` bits, which no file shows; libcuda needs only room for every node ID."""
    words = max(2, highest // 32 + 1)
    return ",".join(["00000000"] * (words - 1) + ["00000001"])


def numa_fix(store: Store) -> Path | None:
    """The directory of the NUMA fix's library, built once in the store with the node's C
    compiler, where the node needs it; none, saying so, where it cannot be built."""
    highest = highest_numa_node()
    if highest <= 3:
        return None
    directory = store.root / "numa-fix"
    library = directory / NUMA_FIX_LIBRARY
    with locked(store.root / "numa-fix.lock"):
        if not library.is_file():
            directory.mkdir(exist_ok=True)
            compiler = shutil.which("cc") or shutil.which("gcc")
            built = compiler and subprocess.run(
                [compiler, "-O2", "-fPIC", "-shared", "-x", "c", "-o", str(library) + ".part", "-",
                 "-ldl"],
                input=NUMA_FIX_SOURCE.replace("@MASK@", mems_allowed(highest)).encode(),
                capture_output=True,
            )  # fmt: skip
            if not built or built.returncode:
                detail = built.stderr.decode(errors="replace")[-300:] if built else "no C compiler"
                print(f"podman_stand_in: the NUMA fix could not be built ({detail}); a CUDA "
                      "process may abort as it exits on a GPU of a NUMA node past 3",
                      file=sys.stderr)  # fmt: skip
                return None
            os.rename(str(library) + ".part", library)
    return directory


def make_netns(path: Path) -> None:
    """A network namespace of this user namespace, bound at ``path``."""
    path.touch()
    ready_r, ready_w = os.pipe()
    done_r, done_w = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(ready_r)
        os.close(done_w)
        ok = LIBC.unshare(CLONE_NEWNET) == 0
        os.write(ready_w, b"1" if ok else b"0")
        os.read(done_r, 1)
        os._exit(0)
    os.close(ready_w)
    os.close(done_r)
    try:
        if os.read(ready_r, 1) != b"1":
            fail("could not make a network namespace")
        run("mount", "--bind", f"/proc/{pid}/ns/net", str(path))
    finally:
        os.write(done_w, b"1")
        os.waitpid(pid, 0)
    run("nsenter", f"--net={path}", "ip", "link", "set", "lo", "up", check=False)


def connect(netns: Path, directory: Path) -> None:
    """Give ``netns`` pasta's interface to the node's network, as slirp4netns gives rootless
    Podman's, without the node's loopback."""
    run(
        "pasta", "--config-net", "--quiet", "--no-map-gw", "-t", "none", "-u", "none",
        "-T", "none", "-U", "none", "--pid", str(directory / "pasta.pid"), "--netns", str(netns),
        capture_output=True,
    )  # fmt: skip


def release_network(meta: dict) -> None:
    """End pasta, which holds the namespace, then the namespace."""
    directory = Path(meta["dir"])
    with contextlib.suppress(OSError, ValueError):
        pasta = int((directory / "pasta.pid").read_text().strip())
        os.kill(pasta, signal.SIGTERM)
        deadline = time.monotonic() + 10
        while alive(pasta) and time.monotonic() < deadline:
            time.sleep(0.1)
        if alive(pasta):
            os.kill(pasta, signal.SIGKILL)
    netns = meta.get("netns")
    if netns and os.path.exists(netns):
        if run("umount", netns, check=False, capture_output=True).returncode:
            run("umount", "-l", netns, check=False, capture_output=True)
        with contextlib.suppress(OSError):
            os.unlink(netns)


def runsc_argv(store: Store, meta: dict) -> list[str]:
    root = "--root=" + str(store.runroot / "runsc")
    return [meta["runtime"], root, *("--" + flag for flag in meta["runtime_flags"])]


def state(store: Store, meta: dict) -> dict:
    done = run(*runsc_argv(store, meta), "state", meta["id"], check=False, capture_output=True)
    if done.returncode:
        return {}
    return json.loads(done.stdout)


def alive(pid: int) -> bool:
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
    except OSError:
        return False
    return bool(fields) and fields[0] not in ("Z", "X")


def monitor(store: Store, meta: dict) -> int:
    """Start the container under a process of its own, which waits for it, as Podman's conmon
    does; that process's ID."""
    directory = Path(meta["dir"])
    read_end, write_end = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.setsid()
            os.close(read_end)
            null = os.open("/dev/null", os.O_RDWR)
            logfile = os.open(directory / "ctr.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            os.dup2(null, 0)
            os.dup2(logfile, 1)
            os.dup2(logfile, 2)
            child = subprocess.Popen(
                [*runsc_argv(store, meta), "run", "--bundle", str(directory / "bundle"),
                 meta["id"]],
                cwd=directory / "bundle", stdin=null, stdout=logfile, stderr=logfile,
            )  # fmt: skip
            os.write(write_end, b"1")
            os.close(write_end)
            signal.signal(signal.SIGTERM, lambda *_: child.send_signal(signal.SIGTERM))
            child.wait()
        finally:
            os._exit(0)
    os.close(write_end)
    os.read(read_end, 1)
    os.close(read_end)
    return pid


#: The options of ``create`` the worker gives, each with a value.
CREATE_OPTIONS = {
    "--name", "--runtime", "--runtime-flag", "--shm-size", "--network", "-e", "--env", "--device",
    "--volume", "--cgroups", "--env-host", "--http-proxy", "--annotation", "--image-volume",
    "--cap-add",
}  # fmt: skip


def create(store: Store, options: Options, argv: list[str]) -> None:
    found, rest = parse(argv, set(), CREATE_OPTIONS)
    if not rest:
        fail("no image given")
    image = store.image(rest[0])
    network = (found.get("--network") or ["slirp4netns"])[-1].partition(":")[0]
    if network not in ("slirp4netns", "pasta", "none"):
        fail(f"network {network} is not supported")
    shm = (found.get("--shm-size") or ["64m"])[-1].lower()
    if not shm.endswith("m"):
        fail(f"--shm-size={shm} is not in megabytes")
    cid = uuid.uuid4().hex + uuid.uuid4().hex[:32]
    directory = store.root / "containers" / cid
    overlay = store.root / "overlay" / cid
    env = [*found.get("-e", []), *found.get("--env", [])]
    meta = {
        "id": cid, "name": (found.get("--name") or [f"ctr-{cid[:12]}"])[-1], "image": image["id"],
        "layers": image["layers"], "dir": str(directory), "upper": str(overlay / "upper"),
        "merged": str(overlay / "merged"), "runtime": (found.get("--runtime") or ["runsc"])[-1],
        "runtime_flags": [*options.runtime_flags, *found.get("--runtime-flag", [])],
        "netns": "", "sealed": network == "none", "env": env,
    }  # fmt: skip
    # Named and recorded at once, so no other command sees the one without the other.
    with store.index() as data:
        if meta["name"] in data["containers"]:
            fail(f"the container name {meta['name']} is already in use")
        data["containers"][meta["name"]] = cid
        store.save_container(meta)
    try:
        (directory / "bundle").mkdir()
        (overlay / "work").mkdir(parents=True)
        (overlay / "upper").mkdir()
        merged = Path(meta["merged"])
        mount_overlay(store, image["layers"], overlay / "upper", overlay / "work", merged)
        caps = ["CAP_" + cap.upper().removeprefix("CAP_") for cap in found.get("--cap-add", [])]
        config = image["config"]
        process = process_spec(merged, config, command_of(config, rest[1:]), env, caps)
        hostname = cid[:12]
        spec = base_spec(merged, process, hostname=hostname, shm_mb=int(shm[:-1]))
        for item in found.get("--annotation", []):
            key, _, value = item.partition("=")
            spec["annotations"][key] = value
        # The names the Sandbox resolves itself by, and the node's resolver, as Podman writes them.
        (directory / "hosts").write_text(
            f"127.0.0.1\tlocalhost\n::1\tlocalhost\n127.0.1.1\t{hostname}\n"
        )
        (directory / "hostname").write_text(hostname + "\n")
        shutil.copyfile("/etc/resolv.conf", directory / "resolv.conf")
        for each in ("hosts", "hostname", "resolv.conf"):
            spec["mounts"].append(bind(str(directory / each), "/etc/" + each))
        for volume in found.get("--volume", []):
            source, target, *mode = volume.split(":")
            if not source.startswith("/"):
                fail(f"volume {source} is not a path: named volumes are not supported")
            spec["mounts"].append(bind(source, target, bool(mode) and "ro" in mode[0].split(",")))
        if devices := found.get("--device"):
            apply_cdi(spec, merged, cdi_edits(devices), numa_fix(store))
        (directory / "bundle" / "config.json").write_text(json.dumps(spec, indent=1))
    except BaseException:
        remove_container(store, meta, 0)
        raise
    print(cid)


def start_container(store: Store, meta: dict, flags: list[str]) -> None:
    """Start the container on a network namespace of its own, made as it first starts."""
    meta["runtime_flags"] += [flag for flag in flags if flag not in meta["runtime_flags"]]
    if not meta["netns"]:
        directory = Path(meta["dir"])
        netns = store.runroot / "netns" / meta["id"]
        make_netns(netns)
        meta["netns"] = str(netns)
        store.save_container(meta)
        if not meta["sealed"]:
            connect(netns, directory)
        spec = json.loads((directory / "bundle" / "config.json").read_text())
        spec["linux"]["namespaces"].append({"type": "network", "path": str(netns)})
        (directory / "bundle" / "config.json").write_text(json.dumps(spec, indent=1))
        if not any(f.startswith("network=") for f in meta["runtime_flags"]):
            meta["runtime_flags"].append("network=" + ("none" if meta["sealed"] else "sandbox"))
    meta["monitor"] = monitor(store, meta)
    store.save_container(meta)
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        found = state(store, meta)
        if found.get("status") == "running" and found.get("pid"):
            meta["pid"] = int(found["pid"])
            store.save_container(meta)
            return
        if not alive(meta["monitor"]):
            break
        time.sleep(0.2)
    tail = ""
    with contextlib.suppress(OSError):
        tail = (Path(meta["dir"]) / "ctr.log").read_text(errors="replace")[-3000:]
    fail(f"the container did not start: {tail}")


def stop_container(store: Store, meta: dict, timeout: int) -> None:
    """TERM, then, after ``timeout`` seconds, KILL to every process of the container, whose
    monitor may already be gone, and its runtime state deleted. One never started has none."""
    monitor_pid = int(meta.get("monitor") or 0)
    if not monitor_pid:
        return
    runsc = runsc_argv(store, meta)

    def wait(seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while alive(monitor_pid) and time.monotonic() < deadline:
            time.sleep(0.2)

    if alive(monitor_pid):
        run(*runsc, "kill", meta["id"], "TERM", check=False, capture_output=True)
        wait(timeout)
    run(*runsc, "kill", "--all", meta["id"], "KILL", check=False, capture_output=True)
    wait(30)
    if alive(monitor_pid):
        with contextlib.suppress(OSError):
            os.kill(monitor_pid, signal.SIGKILL)
    run(*runsc, "delete", "-force", meta["id"], check=False, capture_output=True)


def remove_container(store: Store, meta: dict, timeout: int) -> None:
    stop_container(store, meta, timeout)
    release_network(meta)
    unmount(Path(meta["merged"]))
    run("rm", "-rf", "--one-file-system", str(Path(meta["merged"]).parent), meta["dir"])
    with store.index() as data:
        data["containers"].pop(meta["name"], None)


def registry_get(url: str, token: str | None, accept: str = "*/*"):
    headers = {"Accept": accept}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=600)


def registry_token(registry: str, repository: str) -> str | None:
    try:
        registry_get(f"https://{registry}/v2/", None)
        return None
    except urllib.error.HTTPError as error:
        challenge = error.headers.get("WWW-Authenticate", "")
        if error.code != 401 or not challenge.lower().startswith("bearer"):
            raise
    fields = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
    query = f"service={fields.get('service', '')}&scope=repository:{repository}:pull"
    return json.load(registry_get(f"{fields['realm']}?{query}", None))["token"]


MANIFESTS = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])  # fmt: skip


def pull(store: Store, ref: str) -> str:
    """Pull the node's platform of ``ref`` into one layer of its own; its ID."""
    name = store.normalize(ref)
    registry, _, path = name.partition("/")
    api = "registry-1.docker.io" if registry == "docker.io" else registry
    if "@" in path:
        repository, _, reference = path.partition("@")
    else:
        repository, _, reference = path.rpartition(":")
    token = registry_token(api, repository)
    base = f"https://{api}/v2/{repository}"
    response = registry_get(f"{base}/manifests/{reference}", token, MANIFESTS)
    digests = [response.headers.get("Docker-Content-Digest", "")]
    manifest = json.load(response)
    arch = {"aarch64": "arm64", "x86_64": "amd64"}[platform.machine()]
    if "manifests" in manifest:
        picked = [m for m in manifest["manifests"]
                  if m.get("platform", {}).get("architecture") == arch
                  and m["platform"].get("os") == "linux"]  # fmt: skip
        if not picked:
            fail(f"{ref} has no linux/{arch} image")
        digests.append(picked[0]["digest"])
        manifest = json.load(
            registry_get(f"{base}/manifests/{picked[0]['digest']}", token, MANIFESTS)
        )
    config_digest = manifest["config"]["digest"]
    image_id = config_digest.removeprefix("sha256:")
    known = store.read()
    if image_id in known["images"]:
        with store.index() as data:
            data["tags"][name] = image_id
        return image_id
    config = json.load(registry_get(f"{base}/blobs/{config_digest}", token))
    lid, layer = store.new_layer()
    try:
        for each in manifest["layers"]:
            with tempfile.NamedTemporaryFile(dir=store.options.tmpdir) as blob:
                digest = hashlib.sha256()
                response = registry_get(f"{base}/blobs/{each['digest']}", token)
                for chunk in iter(lambda response=response: response.read(1 << 20), b""):
                    digest.update(chunk)
                    blob.write(chunk)
                blob.flush()
                if "sha256:" + digest.hexdigest() != each["digest"]:
                    fail(f"layer {each['digest']} of {ref} does not match its digest")
                unpack(blob.name, layer)
    except BaseException:
        run("rm", "-rf", str(layer), check=False)
        raise
    meta = {
        "id": image_id, "layers": [lid], "config": config.get("config") or {},
        "os": config.get("os", "linux"), "architecture": config.get("architecture", arch),
        "repo_digests": [f"{registry}/{repository}@{d}"
                         for d in digests if d],
    }  # fmt: skip
    store.add_image(meta, [name])
    return image_id


def unpack(archive: str, layer: Path) -> None:
    """Apply one image layer's tar to the flattened ``layer``: its whiteouts delete, its
    owners and modes are kept, device nodes are left to the runtime."""

    def remove(path: Path) -> None:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        elif os.path.lexists(path):
            path.unlink()

    root = layer.resolve(strict=True)
    with tarfile.open(archive) as tar:
        members = []
        for member in tar.getmembers():
            marker = Path(member.name)
            if not marker.name.startswith(".wh."):
                if not (member.isdev() or member.isfifo()):
                    members.append(member)
                continue

            # Whiteouts apply to the lower layers before extracting this layer's entries.
            # Resolve their parent, not the final entry: a removed symlink is only unlinked.
            if marker.is_absolute() or ".." in marker.parts:
                fail(f"invalid image whiteout path: {member.name}")
            parent = (root / marker.parent).resolve()
            if not parent.is_relative_to(root):
                fail(f"whiteout parent outside the image: {member.name}")
            if marker.name == ".wh..wh..opq":
                for entry in list(parent.iterdir()) if parent.is_dir() else []:
                    remove(entry)
            else:
                name = marker.name.removeprefix(".wh.")
                if name in ("", ".", ".."):
                    fail(f"invalid image whiteout name: {member.name}")
                remove(parent / name)

        def keep(member, path):
            # A tar hard link also reads a path on the host. Absolute symlinks, on the
            # other hand, are image metadata and are interpreted under the guest root.
            checked = (
                tarfile.data_filter(member, path)
                if member.islnk()
                else tarfile.tar_filter(member, path)
            )
            return checked.replace(mode=member.mode, uid=member.uid, gid=member.gid, deep=False)

        tar.extractall(layer, members=members, numeric_owner=True, filter=keep)


class Build:
    """A Dockerfile's instructions, carried out over the image its ``FROM`` names."""

    def __init__(
        self, store: Store, context: Path, contexts: dict[str, str], proxies: bool
    ) -> None:
        self.store = store
        self.context = context
        self.contexts = contexts
        self.proxies = proxies
        self.layers: list[str] = []
        self.config: dict = {}
        self.base: dict = {}
        self.args: dict[str, str] = {}
        #: The names of the build's earlier stages, which ``COPY --from`` may not name.
        self.stages: set[str] = set()
        self.ignore = self._dockerignore()

    def _dockerignore(self) -> list[str]:
        path = self.context / ".dockerignore"
        if not path.is_file():
            return []
        return [
            line.strip()
            for line in path.read_text().splitlines()
            if line.strip() and not line.startswith("#")
        ]

    def expand(self, text: str) -> str:
        env = {
            **self.args,
            **{e.partition("=")[0]: e.partition("=")[2] for e in self.config.get("Env") or []},
        }

        def value(match: re.Match) -> str:
            key = match.group(1) or match.group(2)
            return env.get(key, "")

        return re.sub(r"\$\{(\w+)\}|\$(\w+)", value, text)

    def run(self, dockerfile: str) -> str:
        for keyword, body in instructions(dockerfile):
            handler = getattr(self, "do_" + keyword.lower(), None)
            if handler is None:
                fail(f"Dockerfile instruction {keyword} is not supported")
            handler(body)
        if not self.layers and not self.base:
            fail("the Dockerfile has no FROM")
        meta = {
            "layers": list(self.layers), "config": self.config,
            "os": self.base.get("os", "linux"), "architecture": self.base.get("architecture", ""),
            "repo_digests": [],
        }  # fmt: skip
        return self.store.add_image(meta)

    def do_from(self, body: str) -> None:
        ref, *rest = [w for w in self.expand(body).split() if not w.startswith("--platform")]
        if len(rest) == 2 and rest[0].lower() == "as":
            self.stages.add(rest[1])
        if ref == "scratch":
            self.layers, self.config, self.base = [], {}, {}
        else:
            if self.store.resolve(ref) is None:
                pull(self.store, ref)
            image = self.store.image(ref)
            self.layers, self.config, self.base = list(image["layers"]), image["config"], image

    def do_arg(self, body: str) -> None:
        key, _, value = body.strip().partition("=")
        self.args.setdefault(key, self.expand(value.strip().strip('"')))

    def do_env(self, body: str) -> None:
        pairs = shlex.split(self.expand(body))
        if pairs and "=" not in pairs[0]:
            pairs = [pairs[0] + "=" + " ".join(pairs[1:])]
        env = {e.partition("=")[0]: e for e in self.config.get("Env") or []}
        for pair in pairs:
            env[pair.partition("=")[0]] = pair
        self.config["Env"] = list(env.values())

    def do_label(self, body: str) -> None:
        labels = dict(self.config.get("Labels") or {})
        for pair in shlex.split(body):
            key, _, value = pair.partition("=")
            labels[key] = value
        self.config["Labels"] = labels

    def do_user(self, body: str) -> None:
        self.config["User"] = self.expand(body.strip())

    def do_workdir(self, body: str) -> None:
        path = self.expand(body.strip())
        if not path.startswith("/"):
            path = os.path.join(self.config.get("WorkingDir") or "/", path)
        self.config["WorkingDir"] = path
        self.step(lambda root: (root / path.lstrip("/")).mkdir(parents=True, exist_ok=True))

    def _form(self, body: str) -> list[str]:
        body = body.strip()
        if body.startswith("["):
            return json.loads(body)
        return [*(self.config.get("Shell") or ["/bin/sh", "-c"]), body]

    def do_shell(self, body: str) -> None:
        shell = json.loads(body)
        if (
            not isinstance(shell, list)
            or not shell
            or not all(isinstance(arg, str) for arg in shell)
        ):
            fail("SHELL needs a JSON array of command arguments")
        self.config["Shell"] = shell

    def do_cmd(self, body: str) -> None:
        self.config["Cmd"] = self._form(body)

    def do_entrypoint(self, body: str) -> None:
        self.config["Entrypoint"] = self._form(body)

    def do_expose(self, body: str) -> None:
        return

    do_volume = do_stopsignal = do_healthcheck = do_onbuild = do_maintainer = do_expose

    def step(self, change) -> None:
        """A new layer: what ``change`` does to the image's files, mounted with it on top."""
        lid, upper = self.store.new_layer()
        scratch = Path(tempfile.mkdtemp(dir=self.store.options.tmpdir))
        try:
            (scratch / "work").mkdir()
            merged = scratch / "merged"
            if self.layers:
                mount_overlay(self.store, self.layers, upper, scratch / "work", merged)
                root = merged
            else:
                root = upper
            try:
                change(root)
            finally:
                if self.layers:
                    unmount(merged)
        except BaseException:
            run("rm", "-rf", "--one-file-system", str(upper), check=False)
            raise
        finally:
            run("rm", "-rf", "--one-file-system", str(scratch), check=False)
        self.layers.append(lid)

    def do_run(self, body: str) -> None:
        mounts = []
        body = body.strip()
        while body.startswith("--"):
            option, _, body = body.partition(" ")
            body = body.strip()
            name, _, value = option.partition("=")
            if name != "--mount":
                fail(f"RUN option {name} is not supported")
            fields = dict(item.partition("=")[::2] for item in value.split(","))
            if fields.get("type", "bind") != "bind":
                fail(f"RUN --mount type {fields.get('type')} is not supported")
            given = fields.get("from")
            source_root = (
                self.contexts.get(given, str(self.context)) if given else str(self.context)
            )
            source = os.path.join(
                source_root, fields.get("source", fields.get("src", "")).lstrip("/")
            )
            target = fields.get("target") or fields.get("dst") or fields.get("destination")
            readonly = fields.get("rw", fields.get("readwrite", "false")) not in ("true", "")
            mounts.append(bind(os.path.realpath(source), target, readonly))
        args = self._form(body)
        self.step(lambda root: self._execute(root, args, mounts))

    def _execute(self, root: Path, args: list[str], mounts: list[dict]) -> None:
        env = dict(self.args)
        if self.proxies:
            for name in PROXIES:
                for variable in (name, name.upper()):
                    if os.environ.get(variable):
                        env.setdefault(variable, os.environ[variable])
        # An image ENV takes precedence over a build ARG with the same name.
        env.update(item.partition("=")[::2] for item in self.config.get("Env") or [])
        process = process_spec(root, self.config, args, [f"{k}={v}" for k, v in env.items()])
        spec = base_spec(root, process, hostname="buildkitsandbox", sysfs=False)
        spec["mounts"] += [
            bind("/etc/resolv.conf", "/etc/resolv.conf", True),
            bind("/etc/hosts", "/etc/hosts", True),
            *mounts,
        ]
        bundle = Path(tempfile.mkdtemp(dir=self.store.options.tmpdir))
        try:
            (bundle / "config.json").write_text(json.dumps(spec))
            name = "build-" + uuid.uuid4().hex[:12]
            # A step's output goes to standard error: standard output carries the image's ID.
            done = run("crun", f"--root={self.store.runroot / 'crun'}", "--cgroup-manager=disabled",
                       "run", "--bundle", str(bundle), name, check=False, stdin=subprocess.DEVNULL,
                       stdout=sys.stderr.fileno())  # fmt: skip
            run(
                "crun",
                f"--root={self.store.runroot / 'crun'}",
                "delete",
                "-f",
                name,
                check=False,
                capture_output=True,
            )
            if done.returncode:
                fail(f'building at STEP "RUN {shlex.join(args)}": exit status {done.returncode}')
        finally:
            shutil.rmtree(bundle, ignore_errors=True)

    def do_add(self, body: str) -> None:
        self.do_copy(body)

    def do_copy(self, body: str) -> None:
        words = (
            shlex.split(self.expand(body)) if not body.strip().endswith("]") else json.loads(body)
        )
        chmod = chown = source_from = None
        while words and words[0].startswith("--"):
            name, _, value = words.pop(0).partition("=")
            if name == "--chmod":
                chmod = int(value, 8)
            elif name == "--chown":
                chown = value
            elif name == "--from":
                source_from = value
            elif name != "--link":
                fail(f"COPY option {name} is not supported")
        *sources, destination = words
        if source_from is not None:
            if source_from in self.contexts:
                base, mounted = Path(self.contexts[source_from]), None
            elif source_from in self.stages:
                fail("COPY --from a build stage is not supported")
            else:
                image = self.store.image(source_from) if self.store.resolve(source_from) else \
                    self.store.read()["images"][pull(self.store, source_from)]  # fmt: skip
                mounted = Path(tempfile.mkdtemp(dir=self.store.options.tmpdir)) / "m"
                mount_overlay(self.store, image["layers"], None, None, mounted)
                base = mounted
        else:
            base, mounted = self.context, None
        try:
            self.step(
                lambda root: self._copy(
                    root, base, sources, destination, chmod, chown, source_from is None
                )
            )
        finally:
            if mounted is not None:
                unmount(mounted)
                shutil.rmtree(mounted.parent, ignore_errors=True)

    def _copy(self, root: Path, base: Path, sources: list[str], destination: str,
              chmod: int | None, chown: str | None, from_context: bool) -> None:  # fmt: skip
        uid = gid = 0
        if chown:
            uid, gid, _, _ = account(root, chown)
        if not destination.startswith("/"):
            destination = os.path.join(self.config.get("WorkingDir") or "/", destination)
        many = len(sources) > 1 or destination.endswith("/")
        target = root / destination.lstrip("/")
        for source in sources:
            path = (base / source.lstrip("/")).resolve() if not from_context else (base / source)
            if from_context and not os.path.realpath(path).startswith(os.path.realpath(base)):
                fail(f"COPY source {source} is outside the build context")
            if not os.path.lexists(path):
                fail(f"COPY source {source} does not exist")
            if path.is_dir() and not path.is_symlink():
                target.mkdir(parents=True, exist_ok=True)
                place = target
                for entry in path.rglob("*"):
                    relative = entry.relative_to(path)
                    if from_context and self._ignored(entry.relative_to(self.context)):
                        continue
                    out = place / relative
                    if entry.is_dir() and not entry.is_symlink():
                        out.mkdir(parents=True, exist_ok=True)
                    else:
                        out.parent.mkdir(parents=True, exist_ok=True)
                        self._place(entry, out)
                    self._own(out, uid, gid, chmod)
                self._own(place, uid, gid, chmod) if source.rstrip("/") not in ("", ".") else None
            else:
                out = target / path.name if many or target.is_dir() else target
                out.parent.mkdir(parents=True, exist_ok=True)
                self._place(path, out)
                self._own(out, uid, gid, chmod)

    def _ignored(self, relative: Path) -> bool:
        text = str(relative)
        ignored = False
        for pattern in self.ignore:
            negate = pattern.startswith("!")
            pattern = pattern.lstrip("!").strip("/")
            if fnmatch.fnmatch(text, pattern) or fnmatch.fnmatch(text, pattern + "/*"):
                ignored = not negate
        return ignored

    @staticmethod
    def _place(source: Path, out: Path) -> None:
        if os.path.lexists(out) and not out.is_dir():
            out.unlink()
        if source.is_symlink():
            os.symlink(os.readlink(source), out)
        else:
            shutil.copy2(source, out)

    @staticmethod
    def _own(path: Path, uid: int, gid: int, chmod: int | None) -> None:
        os.lchown(path, uid, gid)
        if chmod is not None and not path.is_symlink():
            os.chmod(path, chmod)


def instructions(dockerfile: str) -> list[tuple[str, str]]:
    """A Dockerfile's instructions: each keyword and the rest of its logical line."""
    found = []
    current = ""
    for raw in dockerfile.splitlines():
        line = raw.rstrip()
        if not current and (not line.strip() or line.strip().startswith("#")):
            continue
        if line.endswith("\\"):
            current += line[:-1] + " "
            continue
        current += line
        keyword, _, body = current.strip().partition(" ")
        found.append((keyword.upper(), body.strip()))
        current = ""
    if current.strip():
        keyword, _, body = current.strip().partition(" ")
        found.append((keyword.upper(), body.strip()))
    return found


def render(template: str, value: dict) -> str:
    """Podman's ``--format`` template over ``value``, as far as the worker writes them: fields,
    ``json``, ``len`` and ``index``."""

    def get(path: str):
        current = value
        for part in filter(None, path.strip().lstrip(".").split(".")):
            current = current.get(part) if isinstance(current, dict) else None
        return current

    def show(item) -> str:
        if item is None:
            return "<no value>"
        if isinstance(item, (dict, list)):
            return json.dumps(item)
        return str(item)

    def evaluate(match: re.Match) -> str:
        expression = match.group(1).strip()
        if expression.startswith("json "):
            return json.dumps(get(expression[5:]))
        if expression.startswith("len "):
            return str(len(get(expression[4:]) or []))
        if indexed := re.fullmatch(r'index\s+(\S+)\s+"([^"]*)"', expression):
            return show((get(indexed.group(1)) or {}).get(indexed.group(2)))
        return show(get(expression))

    return re.sub(r"\{\{(.*?)\}\}", evaluate, template)


def image_view(store: Store, image: dict, *, size: bool) -> dict:
    config = image["config"]
    paths = [str(store.layer(lid)) for lid in image["layers"]]
    return {
        "Id": image["id"], "RepoDigests": image.get("repo_digests") or [],
        "Os": image.get("os") or "linux", "Architecture": image.get("architecture") or "",
        "Config": {"User": "", "Volumes": None, **config}, "Labels": config.get("Labels") or {},
        "RootFS": {"Layers": image["layers"]},
        # Measured only where the template asks for it.
        "Size": int(output("du", "-scb", *paths).split()[-2]) if size and paths else 0,
    }  # fmt: skip


def container_view(meta: dict) -> dict:
    running = bool(meta.get("monitor")) and alive(int(meta["monitor"]))
    return {
        "Id": meta["id"], "Image": meta["image"],
        "State": {"Pid": meta.get("pid", 0) if running else 0, "ConmonPid": meta.get("monitor", 0)},
        "NetworkSettings": {"SandboxKey": meta["netns"]},
    }  # fmt: skip


def cmd_inspect(store: Store, argv: list[str], *, images_only: bool) -> None:
    found, rest = parse(argv, set(), {"-f", "--format"})
    template = (found.get("-f") or found.get("--format") or ["{{json .}}"])[-1]
    for ref in rest:
        meta = None if images_only else store.container(ref)
        if meta is not None:
            print(render(template, container_view(meta)))
        else:
            image = store.image(ref)
            print(render(template, image_view(store, image, size=".Size" in template)))


def cmd_build(store: Store, argv: list[str]) -> None:
    found, rest = parse(
        argv,
        {"-q", "--quiet", "--squash-all"},
        {"--iidfile", "--file", "--tag", "--build-context", "--http-proxy", "--pull"},
    )
    context = Path(rest[0]).resolve()
    dockerfile = Path((found.get("--file") or [str(context / "Dockerfile")])[-1])
    contexts = {
        key: os.path.realpath(value)
        for key, _, value in (item.partition("=") for item in found.get("--build-context", []))
    }
    proxies = (found.get("--http-proxy") or ["true"])[-1] != "false"
    image_id = Build(store, context, contexts, proxies).run(dockerfile.read_text())
    if "--squash-all" in found:
        built, image_id = image_id, squash(store, image_id)
        with store.index() as data:
            del data["images"][built]
        store.collect()
    with store.index() as data:
        for tag in found.get("--tag", []):
            data["tags"][store.normalize(tag)] = image_id
    for path in found.get("--iidfile", []):
        Path(path).write_text("sha256:" + image_id)
    print(image_id)


def squash(store: Store, image_id: str) -> str:
    """The image ``image_id`` as one layer, with its configuration."""
    image = store.read()["images"][image_id]
    lid, layer = store.new_layer()
    mounted = Path(tempfile.mkdtemp(dir=store.options.tmpdir)) / "m"
    try:
        mount_overlay(store, image["layers"], None, None, mounted)
        try:
            run("cp", "-a", "--reflink=auto", str(mounted) + "/.", str(layer) + "/")
        finally:
            unmount(mounted)
    finally:
        shutil.rmtree(mounted.parent, ignore_errors=True)
    meta = {**{k: v for k, v in image.items() if k != "id"}, "layers": [lid], "repo_digests": []}
    return store.add_image(meta)


def cmd_save(store: Store, argv: list[str]) -> None:
    """Write the image to standard output: its record and its layers, as one tar archive that
    only ``load`` reads."""
    image = store.image(argv[0])
    scratch = Path(tempfile.mkdtemp(dir=store.options.tmpdir))
    try:
        (scratch / "orbit-image.json").write_text(json.dumps(image))
        run(*TAR, "-c", "-f", "-", "-C", str(scratch), "orbit-image.json",
            "-C", str(store.root / "layers"), *image["layers"])  # fmt: skip
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def cmd_load(store: Store, argv: list[str]) -> None:
    found, _ = parse(argv, {"-q"}, {"-i"})
    archive = found["-i"][-1]
    scratch = Path(tempfile.mkdtemp(dir=store.root / "layers", prefix="."))
    try:
        run(*TAR, "-x", "-f", archive, "-C", str(scratch))
        image = json.loads((scratch / "orbit-image.json").read_text())
        store.add_image(image, unpacked=scratch)
    finally:
        run("rm", "-rf", "--one-file-system", str(scratch), check=False)
    print("Loaded image: sha256:" + image["id"])


def cmd_rmi(store: Store, argv: list[str]) -> None:
    for ref in argv:
        with store.index() as data:
            image_id = store.resolve(ref, data)
            if image_id is None:
                fail(f"{ref}: image not known")
            name = store.normalize(ref)
            if data["tags"].get(name) == image_id:
                del data["tags"][name]
            elif data["tags"].get(ref) == image_id:
                del data["tags"][ref]
            tagged = image_id in data["tags"].values()
            layers = data["images"][image_id]["layers"]
            parent = any(
                other["layers"][: len(layers)] == layers and other["id"] != image_id
                for other in data["images"].values()
            )
            used = any(meta["image"] == image_id for meta in store.containers(data))
            if not tagged and not parent and not used:
                del data["images"][image_id]
        print(f"Untagged: {ref}")
    store.collect()


def named(store: Store, name: str) -> dict:
    meta = store.container(name)
    if meta is None:
        fail(f"no container with name or ID {name} found")
    return meta


def cmd_exec(store: Store, argv: list[str]) -> None:
    found, rest = parse(argv, {"-i"}, {"--user", "--workdir", "-e", "--env"})
    meta = named(store, rest[0])
    if not meta.get("monitor") or not alive(int(meta["monitor"])):
        fail(f"container {meta['name']} is not running")
    flags = [f"--env={item}" for item in [*found.get("-e", []), *found.get("--env", [])]]
    if user := found.get("--user"):
        uid, gid, _, _ = account(Path(meta["merged"]), user[-1])
        flags.append(f"--user={uid}:{gid}")
    if workdir := found.get("--workdir"):
        flags.append("--cwd=" + workdir[-1])
    argv = [*runsc_argv(store, meta), "exec", *flags, meta["id"], *rest[1:]]
    os.execvp(argv[0], argv)


def cmd_stop(store: Store, argv: list[str]) -> None:
    found, rest = parse(argv, set(), {"-t"})
    for name in rest:
        stop_container(store, named(store, name), int((found.get("-t") or ["10"])[-1]))


def cmd_rm(store: Store, argv: list[str]) -> None:
    found, rest = parse(argv, {"-f", "-a", "-v"}, {"-t"})
    timeout = int((found.get("-t") or ["10"])[-1])
    for name in list(store.read()["containers"]) if "-a" in found else rest:
        meta = store.container(name)
        if meta is None and "-f" not in found:
            fail(f"no container with name or ID {name} found")
        if meta is not None:
            remove_container(store, meta, timeout)
    store.collect()


def cmd_commit(store: Store, argv: list[str]) -> None:
    """The container's upper layer, over its image's, as a new image named ``rest[1]``."""
    _, rest = parse(argv, {"-q"}, set())
    meta = named(store, rest[0])
    image = store.read()["images"][meta["image"]]
    lid, layer = store.new_layer()
    run("cp", "-a", "--reflink=auto", meta["upper"] + "/.", str(layer) + "/")
    config = image["config"]
    env = {item.partition("=")[0]: item for item in [*(config.get("Env") or []), *meta["env"]]}
    config["Env"] = list(env.values())
    new = {**{k: v for k, v in image.items() if k != "id"}, "config": config,
           "layers": [*meta["layers"], lid], "repo_digests": []}  # fmt: skip
    print(store.add_image(new, rest[1:2]))


def cmd_tag(store: Store, argv: list[str]) -> None:
    image_id = store.image(argv[0])["id"]
    with store.index() as data:
        for name in argv[1:]:
            data["tags"][store.normalize(name)] = image_id


def cmd_image(store: Store, argv: list[str]) -> None:
    sub, rest = argv[0], argv[1:]
    if sub == "inspect":
        cmd_inspect(store, rest, images_only=True)
    elif sub in ("mount", "unmount"):
        for ref in rest:
            image = store.image(ref)
            target = store.root / "mounts" / image["id"]
            if sub == "unmount":
                unmount(target)
                continue
            if not os.path.ismount(target):
                mount_overlay(store, image["layers"], None, None, target)
            print(target)
    else:
        fail(f"image {sub} is not supported")


def cmd_cp(store: Store, argv: list[str]) -> None:
    """Copy a path out of a container."""
    source, destination = argv
    name, colon, path = source.partition(":")
    if not colon:
        fail("only copies out of a container are supported")
    inside = Path(named(store, name)["merged"]) / path.lstrip("/")
    if Path(destination).is_dir():
        destination = os.path.join(destination, inside.name)
    run("cp", "-a", str(inside), destination)


#: The commands that take the store and their arguments alone.
COMMANDS = {
    "exec": cmd_exec, "build": cmd_build, "save": cmd_save, "load": cmd_load, "tag": cmd_tag,
    "rmi": cmd_rmi, "rm": cmd_rm, "stop": cmd_stop, "commit": cmd_commit, "cp": cmd_cp,
    "image": cmd_image,
}  # fmt: skip


def main() -> None:
    options, argv = parse_global(sys.argv[1:])
    if not argv:
        fail("no command given")
    enter(options)
    store = Store(options)
    os.environ["TMPDIR"] = options.tmpdir
    try:
        dispatch(store, argv)
    finally:
        # Failed builds and discarded Dockerfile stages may still have private layers.
        if store.pending:
            run(
                "rm",
                "-rf",
                "--one-file-system",
                "--",
                *map(str, store.pending.values()),
                check=False,
            )


def dispatch(store: Store, argv: list[str]) -> None:
    command, rest = argv[0], argv[1:]
    if command == "unshare":
        os.execvp(rest[0], rest)
    elif command == "pull":
        for ref in parse(rest, {"-q"}, set())[1]:
            print(pull(store, ref))
    elif command == "create":
        create(store, store.options, rest)
    elif command == "start":
        for name in rest:
            start_container(store, named(store, name), store.options.runtime_flags)
    elif command in ("pause", "unpause", "kill"):
        found, names = parse(rest, set(), {"--signal"})
        for name in names:
            meta = named(store, name)
            if command == "kill":
                action = ["kill", meta["id"], (found.get("--signal") or ["KILL"])[-1]]
            else:
                action = ["pause" if command == "pause" else "resume", meta["id"]]
            run(*runsc_argv(store, meta), *action)
    elif command in ("mount", "umount"):
        # A container's root is mounted from its creation until its removal.
        for name in rest:
            meta = named(store, name)
            if command == "mount":
                print(meta["merged"])
    elif command == "container" and rest[:1] == ["exists"]:
        sys.exit(0 if store.container(rest[1]) is not None else 1)
    elif command == "inspect":
        cmd_inspect(store, rest, images_only=False)
    elif command in COMMANDS:
        COMMANDS[command](store, rest)
    else:
        fail(f"{' '.join(argv[:2])} is not supported")


if __name__ == "__main__":
    try:
        main()
    except Failure as error:
        print(f"Error: {error}", file=sys.stderr)
        sys.exit(125)
