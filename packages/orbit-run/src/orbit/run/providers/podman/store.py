"""This machine's Podman store, as Orbit keeps it apart from the machine's own: its program,
found or fetched, its configuration, its directories on the machine's own disk, Orbit's
runsc in it, and the checks the machine must pass for rootless Podman to run there.

Podman reads its configuration from ``/etc/containers``, the account's ``~/.config`` and the
variables its environment names, any of which a site may have set for its own use, as a
cluster's ``storage.conf`` may put the runtime directory where a job cannot write. So every
Podman command Orbit runs gets Orbit's own files and directories, below the store, and
nothing else.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import pwd
import shutil
import signal
import stat
import sys
import tarfile
from dataclasses import dataclass
from pathlib import Path

import yaml

from orbit.core.capability import Arch
from orbit.core.config import PodmanProviderConfig
from orbit.core.errors import ProviderCapabilityError, ProviderStartError
from orbit.run.providers import storage
from orbit.run.providers.cluster import worker
from orbit.run.providers.docker import gvisor
from orbit.run.sources import cache_root, fetched

__all__ = [
    "CDI_SPEC_DIRS",
    "STATIC_VERSION",
    "Store",
    "cdi_devices",
    "check_machine",
    "shared_path",
    "store",
    "store_path",
]

#: The static build of Podman Orbit fetches where the machine has none: mgoltzsche's
#: podman-static, which carries conmon, crun, pasta, netavark and catatonit beside Podman;
#: each architecture's release asset with its published SHA-256.
STATIC_VERSION = "6.2.1"
_STATIC = {
    Arch.X86_64: (
        "podman-linux-amd64.tar.gz",
        "e95435d3ad37be41ec00a6b10ea5063563c9f8b485da47fbb1cbc21eb102464f",
    ),
    Arch.ARM64: (
        "podman-linux-arm64.tar.gz",
        "8379c337701ec827bc86916478ba8953aca9992d0a08bc6b85a9de72e352f857",
    ),
}
#: The subordinate IDs rootless Podman maps an image's accounts to: an image's own accounts
#: reach 65535, as ``nobody``'s does.
SUBORDINATE_IDS = 65536
#: Filesystems a store may not be on: a network filesystem, whose clients refuse overlay's
#: extended attributes (``lsetxattr``: operation not supported, on NFS), and memory, which a
#: Sandbox's disk would fill.
_REMOTE = ("nfs", "nfs4", "cifs", "smb3", "smbfs", "ceph", "glusterfs", "lustre", "gpfs")
_REMOTE_PREFIXES = ("fuse.", "beegfs", "9p", "afs")
#: What a Sandbox's network seal and its disk need of the machine, beside Podman.
TOOLS = ("tc", "ip", "nsenter")
#: Where Podman finds the CDI specs that name the devices a container is given, as the NVIDIA
#: Container Toolkit writes them: Podman's own default, which the store's configuration names.
CDI_SPEC_DIRS = ("/etc/cdi", "/var/run/cdi")


@dataclass(frozen=True)
class Store:
    """Podman's store below ``path``, used by ``program``; ``tree`` is the static build's
    directory where Orbit fetched it, whose helpers its configuration names."""

    path: Path
    program: Path
    tree: Path | None = None

    @property
    def config(self) -> Path:
        return self.path / "config" / "containers"

    def environment(self, *, proxies: bool = True) -> dict[str, str]:
        """Everything a Podman command of the store runs with: Orbit's configuration and
        directories, the account and, with ``proxies``, the proxies Podman pulls through;
        no credential of Orbit's own environment."""
        path = [str(self.program.parent), *os.environ.get("PATH", "").split(os.pathsep)]
        environment = {
            "PATH": os.pathsep.join([*dict.fromkeys(path), *worker.SYSTEM_PATH]),
            "HOME": str(Path.home()),
            "USER": _account(),
            "LOGNAME": _account(),
            "LANG": "C.UTF-8",
            # The program the worker runs, as the store's own commands do.
            "ORBIT_PODMAN": str(self.program),
            "XDG_RUNTIME_DIR": str(self.path / "xdg"),
            "XDG_CONFIG_HOME": str(self.path / "config"),
            "XDG_DATA_HOME": str(self.path / "data"),
            "TMPDIR": str(self.path),
            "CONTAINERS_CONF": str(self.config / "containers.conf"),
            "CONTAINERS_STORAGE_CONF": str(self.config / "storage.conf"),
            "CONTAINERS_REGISTRIES_CONF": str(self.config / "registries.conf"),
        }
        for name in (*worker.PROXIES, "no_proxy") if proxies else ():
            for variable in (name, name.upper()):
                if variable in os.environ:
                    environment[variable] = os.environ[variable]
        return environment

    def command(self, *args: str) -> list[str]:
        """A Podman command of the store, as a session the Provider keeps open runs it,
        whose environment its command line sets: the store's, without the proxies, which
        may hold credentials that every account reads in a command line, and which no
        session into a running container uses."""
        assignments = [f"{name}={value}" for name, value in self.environment(proxies=False).items()]
        return ["env", "-i", *assignments, str(self.program), *self.options(), *args]

    def options(self) -> list[str]:
        return worker.store_options(str(self.path))

    async def run(self, *args: str, timeout: float = 300) -> str:
        """A Podman command of the store, which must succeed: its output."""
        out, err, code = await _ran(
            [str(self.program), *self.options(), *args],
            self.environment(),
            self.path,
            timeout,
            f"podman {args[0]}",
        )
        if code:
            raise ProviderStartError(f"podman {' '.join(args[:2])} failed: {err.strip()}")
        return out.strip()

    async def worker(
        self, mode: str, *args: str, cwd: Path | None = None, timeout: float = 600
    ) -> str:
        """One of the worker's modes on this machine's store, as a node runs it in a job's
        (``cluster/worker.py``): its output. A failure says what the worker and what it ran
        said last."""
        out, err, code = await _ran(
            [sys.executable, "-I", worker.__file__, mode, str(self.path), *args],
            self.environment(),
            cwd or self.path,
            timeout,
            f"podman's {mode}",
        )
        if code:
            # Podman writes the cause before the worker's (often long) Python traceback.
            diagnostic, _, traceback = err.partition("Traceback (most recent call last):")
            if diagnostic.strip() and traceback.strip():
                err = diagnostic + "\n" + traceback.strip().splitlines()[-1]
            said = [line for line in err.strip().splitlines() if line.strip()]
            raise ProviderStartError(f"podman's {mode} failed: {' / '.join(said[-12:])}")
        return out.strip()

    def configure(self) -> None:
        """Write Orbit's configuration of the store, where it differs."""
        self.config.mkdir(parents=True, exist_ok=True)
        (self.path / "xdg").mkdir(mode=0o700, exist_ok=True)
        os.chmod(self.path / "xdg", 0o700)
        # Locks are files of the store's own, which the kernel releases as their holder
        # dies, not Podman's one shared-memory segment per account (AGENTS.md).
        engine = ['cgroup_manager = "cgroupfs"', 'events_logger = "file"', 'lock_type = "file"']
        if self.tree is not None:
            helpers = [self.tree / "usr/local/lib/podman", self.tree / "usr/local/libexec/podman"]
            directories = [*map(str, helpers), str(self.program.parent)]
            engine += [
                f"helper_binaries_dir = {json.dumps(directories)}",
                f"conmon_path = {json.dumps([str(helpers[0] / 'conmon')])}",
                f"init_path = {json.dumps(str(helpers[0] / 'catatonit'))}",
                # Its own, never an older one of the machine's, which Podman's default paths
                # find first.
                "[engine.runtimes]",
                *(
                    f"{name} = {json.dumps([str(self.program.parent / name)])}"
                    for name in ("crun", "runc")
                ),
            ]
        files = {
            # No variable or proxy of Podman's own reaches a container: a Sandbox gets what
            # its request names.
            "containers.conf": "\n".join(
                [
                    "[containers]",
                    "env_host = false",
                    "http_proxy = false",
                    "[engine]",
                    f"cdi_spec_dirs = {json.dumps(list(CDI_SPEC_DIRS))}",
                    *engine,
                    "[network]",
                    'default_rootless_network_cmd = "pasta"',
                ]
            ),
            "storage.conf": "\n".join(
                [
                    "[storage]",
                    'driver = "overlay"',
                    f"graphroot = {json.dumps(str(self.path / 'root'))}",
                    f"runroot = {json.dumps(worker.runroot(str(self.path)))}",
                ]
            ),
            "registries.conf": 'unqualified-search-registries = ["docker.io"]',
            "policy.json": json.dumps({"default": [{"type": "insecureAcceptAnything"}]}),
        }
        for name, text in files.items():
            target = self.config / name
            if not target.is_file() or target.read_text() != text + "\n":
                partial = target.with_name(f".{name}.{os.getpid()}")
                partial.write_text(text + "\n")
                partial.replace(target)

    async def hold(self) -> None:
        """Make the store's user namespace, which every Podman command of it joins. Under
        Ubuntu's restriction of unprivileged user namespaces, a Podman with no AppArmor
        profile of its own, as Orbit's static build, fails its first command (``failed to
        reexec: Permission denied``) and runs the next, which then holds the namespace for
        the rest; one with a profile runs the first."""
        try:
            await self.run("unshare", "true", timeout=120)
        except ProviderStartError as error:
            if "failed to reexec" not in str(error):
                raise
            await self.run("unshare", "true", timeout=120)

    async def runtime(self) -> Path:
        """Orbit's runsc, in the store, copied once from its published image, as a cluster's
        nodes get it: the directory that holds it and ptq."""
        found = Path(await self.worker("runtime", gvisor.VERSION, gvisor.BUILD_ID, timeout=1800))
        process = await asyncio.create_subprocess_exec(
            str(found / "runsc"), "--version", stdout=asyncio.subprocess.PIPE
        )
        out, _ = await process.communicate()
        version = out.decode(errors="replace").splitlines()[0] if out else ""
        if not version.endswith(gvisor.BUILD):
            raise ProviderStartError(f"{found / 'runsc'} is {version!r}, not {gvisor.BUILD}")
        return found


async def _ran(
    argv: list[str], environment: dict[str, str], cwd: Path, timeout: float, what: str
) -> tuple[str, str, int]:
    """``argv``'s output, errors and exit code, run in a session of its own: one that times
    out ends with everything it started, as a build or a save does; one cancelled still ends
    as it would have, never half-way."""
    process = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env=environment,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out, err = await asyncio.wait_for(process.communicate(), timeout)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.communicate()
        raise ProviderStartError(f"{what} timed out after {timeout:.0f} s") from None
    except BaseException:
        await asyncio.shield(process.communicate())
        raise
    return out.decode(errors="replace"), err.decode(errors="replace"), process.returncode or 0


def store_path(config: PodmanProviderConfig) -> Path:
    """The directory of the store ``config`` names, through no symbolic link: runsc refuses
    to mount a Sandbox's disk by a path that leads through one, as a home linked elsewhere
    does."""
    named = os.path.expanduser(os.path.expandvars(config.store_dir))
    return (Path(named) if named else cache_root() / "podman").resolve()


def shared_path(config: PodmanProviderConfig) -> Path | None:
    """The directory on a shared file system ``config`` names, if any."""
    named = os.path.expanduser(os.path.expandvars(config.shared_fs_dir))
    return Path(named).resolve() if named else None


def cdi_devices(directories: tuple[str, ...] = CDI_SPEC_DIRS) -> set[str]:
    """Every device the CDI specs in ``directories`` name, as ``<kind>=<name>``, which is how
    Podman's ``--device`` names it; a spec it cannot read names none."""
    named: set[str] = set()
    for directory in directories:
        for path in sorted(Path(directory).glob("*")):
            if path.suffix not in (".yaml", ".yml", ".json"):
                continue
            try:
                spec = yaml.safe_load(path.read_text())
                named.update(f"{spec['kind']}={device['name']}" for device in spec["devices"])
            except (OSError, yaml.YAMLError, LookupError, TypeError):
                continue
    return named


def store(config: PodmanProviderConfig, arch: Arch) -> Store:
    """The store ``config`` names, used by the Podman it names, else the first on ``PATH``,
    else Orbit's static build, fetched once into Orbit's cache."""
    path = store_path(config)
    if config.podman:
        named = os.path.expanduser(config.podman)
        return Store(path, Path(shutil.which(named) or named).absolute())
    if found := shutil.which("podman"):
        return Store(path, Path(found))
    tree = _static(arch)
    return Store(path, tree / "usr/local/bin/podman", tree)


def _static(arch: Arch) -> Path:
    """Orbit's static build of Podman, fetched once and checked against its published
    SHA-256: the directory that holds its ``usr``."""
    asset, sha256 = _STATIC[arch]
    folder = asset.removesuffix(".tar.gz")

    def unpack(payload: bytes, into: Path) -> None:
        with tarfile.open(fileobj=io.BytesIO(payload)) as bundle:
            bundle.extractall(into, filter="data")
        if not (into / folder / "usr/local/bin/podman").is_file():
            raise ProviderStartError(f"{asset} holds no usr/local/bin/podman")

    root = fetched(
        cache_root() / "podman-static" / STATIC_VERSION / arch.value,
        f"https://github.com/mgoltzsche/podman-static/releases/download/v{STATIC_VERSION}/{asset}",
        sha256,
        unpack,
        what="Podman",
    )
    return root / folder


def check_machine(path: Path) -> None:
    """Refuse, saying what to change, a machine on which rootless Podman cannot keep a store
    at ``path`` or map an image's accounts: Podman would fall back to mapping the account
    alone, and an image's files of other owners would fail to unpack."""
    account = _account()
    lacking = [
        name
        for name in ("newuidmap", "newgidmap")
        if not _privileged(shutil.which(name, path=_path()))
    ]
    if lacking:
        verb = "are" if len(lacking) > 1 else "is"
        raise ProviderCapabilityError(
            f"podman:gvisor cannot run here: {' and '.join(lacking)} {verb} not installed "
            "setuid root, and rootless Podman needs newuidmap and newgidmap to map an image's "
            "accounts. An administrator installs them with the uidmap package (`sudo apt-get "
            "install uidmap` on Debian and Ubuntu; shadow-utils on RHEL, Rocky and Alma)"
        )
    for table in ("/etc/subuid", "/etc/subgid"):
        if _subordinate(Path(table), account) < SUBORDINATE_IDS:
            raise ProviderCapabilityError(
                f"the account {account} has no range of {SUBORDINATE_IDS} subordinate IDs in "
                f"{table}, to which rootless Podman maps an image's accounts: an administrator "
                f"adds one with `usermod --add-subuids 200000-265535 --add-subgids "
                f"200000-265535 {account}`, which no other account's range may overlap"
            )
    missing = [tool for tool in TOOLS if shutil.which(tool, path=_path()) is None]
    if missing:
        raise ProviderCapabilityError(
            f"podman:gvisor needs {', '.join(missing)} (iproute2 and util-linux) to seal a "
            "Sandbox's network"
        )
    if not os.access("/dev/fuse", os.R_OK | os.W_OK):
        raise ProviderCapabilityError("podman:gvisor needs /dev/fuse, which a Sandbox's disk uses")
    path.mkdir(parents=True, exist_ok=True)
    kind = filesystem(path)
    if kind in _REMOTE or kind.startswith(_REMOTE_PREFIXES):
        raise ProviderCapabilityError(
            f"podman:gvisor's store {path} is on {kind}, a network filesystem, on which "
            "Podman's overlay storage fails: set [sandbox.podman].store_dir to a directory "
            "on this machine's own disk"
        )
    storage.check_block_map(path, "[sandbox.podman].store_dir")


def filesystem(path: Path) -> str:
    """The type of the filesystem ``path`` is on, as the kernel's mount table names it."""
    resolved = path.resolve()
    best, kind = -1, ""
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        fields = line.split()
        separator = fields.index("-")
        mount = Path(fields[4].encode().decode("unicode_escape"))
        if resolved.is_relative_to(mount) and len(mount.parts) > best:
            best, kind = len(mount.parts), fields[separator + 1]
    return kind


def _account() -> str:
    return pwd.getpwuid(os.getuid()).pw_name


def _path() -> str:
    return os.pathsep.join([*os.environ.get("PATH", "").split(os.pathsep), *worker.SYSTEM_PATH])


def _privileged(program: str | None) -> bool:
    """Whether ``program`` runs with root's rights to map IDs: setuid root, or with file
    capabilities, as some distributions install ``newuidmap``."""
    if program is None:
        return False
    found = os.stat(program)
    if found.st_uid == 0 and found.st_mode & stat.S_ISUID:
        return True
    try:
        return bool(os.getxattr(program, "security.capability"))
    except OSError:
        return False


def _subordinate(table: Path, account: str) -> int:
    """How many subordinate IDs ``table`` gives the account, by name or by ID."""
    names = {account, str(os.getuid())}
    try:
        lines = table.read_text().splitlines()
    except OSError:
        return 0
    total = 0
    for line in lines:
        fields = line.strip().split(":")
        if len(fields) == 3 and fields[0] in names and fields[2].isdigit():
            total += int(fields[2])
    return total
