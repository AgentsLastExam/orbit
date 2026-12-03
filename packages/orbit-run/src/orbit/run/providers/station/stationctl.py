"""Orbit's program on a Station: the framework's record, its Lanes and their removal.

The station Provider runs this file as root, on the framework's own Python, from the
framework directory it installed (``<root>/stationctl.py``). It is standard library only and
imports nothing of the engine's, since it runs on the machine rather than on the Host.

* **Record.** ``install`` notes, in ``<root>/state`` (root only), everything a Run changes
  that is not a Lane's alone: the account databases' backup copies, the system services
  that run, the names in the system's state directories, the counters a Lane advances.
  ``uninstall`` puts back what the record says and reports what else appeared.
* **Runs.** Every Run that uses the machine registers a token and holds a lock on it for as
  long as it runs (``hold``); a token nobody holds, older than ``RUN_GRACE_SEC``, is a Run
  that ended without saying so. ``leave`` ends a Run, removes the Lanes such Runs left that
  were not kept, and uninstalls the framework once no Run and no Lane is left.
* **Lanes.** ``create`` admits a Lane while the machine and the Run's ``--lanes`` have room
  for it, else exits with ``BUSY``; it makes a fresh account that is never reused, with its
  runtime directory, X cookie, cgroup slice and directories. ``teardown`` removes one and
  everything it left, in an order each step of which exists because a residue was measured.

Every deletion goes through a descriptor or ``lstat``, and a link is removed, never followed;
what a Lane may have left where other accounts write is removed only where its uid owns it.
What an operating system does differently lives in the functions named for it, so another
system's Station adds its own beside them.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import pwd
import re
import shlex
import shutil
import signal
import stat
import struct
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

#: The framework directory: this file's own.
ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
LANES = STATE / "lanes"
RUNS = STATE / "runs"
#: Where each Lane's own copies of the framework's paths are, by Lane id.
LANE_DIRS = ROOT / "lanes"
#: The exit status of a ``create`` the machine has no room for yet.
BUSY = 75
#: How long a Run's token counts as alive before its Run holds it.
RUN_GRACE_SEC = 300
#: Lane uids come from systemd's range for dynamic users, which ``useradd`` never hands out.
#: journald writes what such a uid logs into the system journal rather than a file of its
#: own, so a Lane leaves no journal file a later account of the same uid could read.
FIRST_UID, LAST_UID = 61184, 65519
#: The first X display number a Lane may take.
FIRST_DISPLAY = 90
#: The paths every Linux Sandbox has, which the engine names whatever the machine. Each Lane
#: has a mount namespace of its own (``namespace_script``), held by the unit
#: ``orbit-<id>-ns.service`` and entered by every session of the Lane, where each of these is
#: the Lane's own directory (``LANE_DIRS/<id>/<name>``). On the machine they are empty
#: directories while the framework is there.
MOUNTPOINTS: dict[str, str] = {
    "/opt/orbit": "stage",
    "/opt/validation": "validation",
    "/logs": "logs",
}
#: Where the engine runs the framework's Python. In a Lane it is an overlay on the
#: framework's own, which the Lane's framework work may add packages to, as the verifier's
#: library, without changing the framework's.
FRAMEWORK_PYTHON = "/opt/orbit-python"
#: The machine's own Pythons that the episode may add the verifier's library to: their
#: package directories are each Lane's own overlay too (``purelibs``).
SYSTEM_PYTHONS = ("python3", "python3.12")
_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
#: The account databases, whose backup copies (``/etc/passwd-`` ...) every ``useradd`` and
#: ``userdel`` rewrites.
ACCOUNT_FILES = ("passwd", "group", "shadow", "gshadow", "subuid", "subgid")
#: Where system services keep what they create, listed by name at install.
STATE_DIRS = ("/etc", "/var/lib", "/var/cache", "/var/spool", "/var/crash", "/run/lock")
#: Below those, what changes on its own and is never a Lane's.
_UNLISTED = ("/var/lib/dpkg/", "/var/lib/apt/lists/", "/var/cache/apt/")
#: The local filesystems a Lane's files may be left on.
LOCAL_FILESYSTEMS = {"ext4", "ext3", "xfs", "btrfs", "tmpfs", "f2fs", "mqueue"}
#: Directories of the system's runtime state that a Run's Lanes create where the machine had
#: none: systemd's for ``set-property --runtime`` drop-ins, and sudo's timestamps, which a
#: Lane's refused ``sudo`` makes. Removed at the end when they were absent and are empty.
RUNTIME_DIRS = ("/run/systemd/system.control", "/run/sudo/ts")
#: apport's lock, which it makes at the first crash it is called for since boot, a Lane's
#: included, though it ignores those as crashes in another mount namespace (Ubuntu 24.04).
#: Removed at the end when it was absent and no apport holds it.
RUNTIME_LOCKS = ("/run/apport.lock",)
#: Records other programs keep under a Lane's name, owned by root.
NAMED_RECORDS = (
    "/var/lib/sudo/lectured/{name}",
    "/var/lib/sudo/lectured/{uid}",
    "/var/lib/AccountsService/users/{name}",
    "/var/lib/AccountsService/icons/{name}",
    "/run/faillock/{name}",
    "/var/spool/cron/crontabs/{name}",
    "/var/mail/{name}",
    "/var/lib/systemd/linger/{name}",
    "/run/sudo/ts/{name}",
)
_ID = re.compile(r"[0-9a-f]{8}")
_TOKEN = re.compile(r"[0-9a-f]{32}")


class Refused(Exception):
    """A request this program will not carry out, with why."""


def say(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def run(*argv: str, check: bool = False, quiet: bool = True) -> subprocess.CompletedProcess[str]:
    """``argv`` with the C locale, its output captured; its failure raised with ``check``."""
    done = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        errors="replace",
        env={**os.environ, "LC_ALL": "C"},
        check=False,
    )
    if check and done.returncode:
        raise Refused(f"{' '.join(argv)}: {(done.stderr or done.stdout).strip()[-500:]}")
    if not quiet and done.stderr.strip():
        say(done.stderr.strip())
    return done


# --- locking and records ----------------------------------------------------------------


@contextlib.contextmanager
def machine_lock(held: bool) -> Iterator[None]:
    """The lock every change to the framework and its Lanes takes: on the framework's parent
    directory, which exists before the framework does and outlives it, so taking it leaves
    nothing behind. ``held`` when the caller took it already, as the installer does."""
    if held:
        yield
        return
    descriptor = os.open(ROOT.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def write_json(path: Path, value: object) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        json.dump(value, handle, indent=1, sort_keys=True)
    os.replace(temporary, path)


def read_json(path: Path) -> Any:
    with open(path) as handle:
        return json.load(handle)


def lanes() -> list[dict[str, Any]]:
    if not LANES.is_dir():
        return []
    return [read_json(path) for path in sorted(LANES.glob("*.json"))]


def lane(lane_id: str) -> dict[str, Any] | None:
    if not _ID.fullmatch(lane_id):
        raise Refused(f"{lane_id!r} is not a Lane id")
    path = LANES / f"{lane_id}.json"
    return read_json(path) if path.exists() else None


def installed_identity() -> str:
    try:
        return (STATE / "identity").read_text().strip()
    except OSError:
        return ""


# --- runs ---------------------------------------------------------------------------------


def register_run(token: str) -> None:
    if not _TOKEN.fullmatch(token):
        raise Refused(f"{token!r} is not a Run token")
    write_json(RUNS / token, {"since": time.time()})


def live_runs() -> list[str]:
    """The tokens of the Runs still running: held by their Run, or too new to be."""
    alive = []
    for path in sorted(RUNS.glob("*")) if RUNS.is_dir() else []:
        if not _TOKEN.fullmatch(path.name):
            continue
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            held = False
        except BlockingIOError:
            held = True
        finally:
            os.close(descriptor)
        try:
            since = float(read_json(path).get("since", 0))
        except (OSError, ValueError):
            since = 0.0
        if held or time.time() - since < RUN_GRACE_SEC:
            alive.append(path.name)
    return alive


def hold(token: str) -> None:
    """Hold the Run's token until the Run's session ends, which its standard input says."""
    path = RUNS / token
    if not _TOKEN.fullmatch(token) or not path.exists():
        raise Refused(f"Run {token} is not registered on this machine")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    fcntl.flock(descriptor, fcntl.LOCK_SH)
    print("held", flush=True)
    while os.read(0, 4096):
        pass


def slot() -> None:
    """Hold the machine's verification slot until the caller's session ends, which its
    standard input says: where Lanes share the verifier directory, which Tasks name by a
    fixed path, their verifications take turns."""
    descriptor = os.open(STATE / "verification", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    print("held", flush=True)
    while os.read(0, 4096):
        pass


# --- install and uninstall -----------------------------------------------------------------


def install(identity: str, token: str, made_parent: str | None) -> dict[str, Any]:
    """Record the machine as it is before the framework's first Lane; the framework's files
    are unpacked already. Called under the machine lock."""
    for directory in (STATE, LANES, RUNS, STATE / "etc"):
        directory.mkdir(mode=0o700, exist_ok=True)
    os.chmod(ROOT, 0o755)
    LANE_DIRS.mkdir(mode=0o700, exist_ok=True)
    os.chmod(ROOT / "guestd", 0o700)
    record_machine()
    overlays = purelibs()
    write_json(STATE / "overlays", overlays)
    created = []
    for target in [*MOUNTPOINTS, FRAMEWORK_PYTHON, *overlays]:
        path = Path(target)
        if not os.path.lexists(path):
            for parent in reversed(path.parents):
                if not os.path.lexists(parent):
                    parent.mkdir(mode=0o755)
                    created.append(str(parent))
            path.mkdir(mode=0o755)
            created.append(str(path))
        elif not path.is_dir() or path.is_symlink():
            raise Refused(f"{path} exists and is not a directory a Lane's own can be put on")
    write_json(STATE / "mountpoints", created)
    if made_parent:
        (STATE / "created-parent").write_text(made_parent + "\n")
    (STATE / "identity").write_text(identity + "\n")
    register_run(token)
    return status()


def purelibs() -> list[str]:
    """The package directories of the machine's Pythons that the episode would add the
    verifier's library to: those of 3.12 or later, as it chooses one."""
    found: list[str] = []
    script = (
        "import sys, sysconfig; "
        "print(sysconfig.get_paths()['purelib'] if sys.version_info >= (3, 12) else '')"
    )
    for name in SYSTEM_PYTHONS:
        python = shutil.which(name, path=_PATH)
        if python is None:
            continue
        done = subprocess.run(
            [python, "-I", "-c", script], capture_output=True, text=True, check=False
        )
        path = done.stdout.strip()
        if done.returncode == 0 and path.startswith("/") and path not in found:
            found.append(path)
    return found


def record_machine() -> None:
    """What the Run's Lanes will change that is not theirs alone (``record_linux``)."""
    if sys.platform.startswith("linux"):
        record_linux()
    (STATE / "installed-epoch").write_text(f"{int(time.time())}\n")
    (STATE / "lane-uids").write_text("")


def record_linux() -> None:
    etc = STATE / "etc"
    for name in ACCOUNT_FILES:
        current, backup = Path("/etc") / name, Path("/etc") / f"{name}-"
        if current.exists():
            (etc / f"{name}.sha256").write_text(sha256(current) + "\n")
        if backup.exists():
            shutil.copy2(backup, etc / f"{name}-")
        else:
            (etc / f"{name}-.absent").write_text("")
    write_json(STATE / "runtime-dirs", [path for path in RUNTIME_DIRS if not os.path.lexists(path)])
    write_json(
        STATE / "runtime-locks", [path for path in RUNTIME_LOCKS if not os.path.lexists(path)]
    )
    (STATE / "units").write_text("".join(f"{unit} {state}\n" for unit, state in units()))
    (STATE / "manifest").write_text("".join(f"{path}\n" for path in state_dir_names()))
    if os.path.exists("/var/spool/cron/atjobs/.SEQ"):
        shutil.copy2("/var/spool/cron/atjobs/.SEQ", STATE / "at.SEQ")
    if os.path.exists("/var/log/lastlog"):
        (STATE / "lastlog.size").write_text(f"{os.stat('/var/log/lastlog').st_size}\n")


def uninstall(teardown_left: bool = True) -> list[str]:
    """Remove the framework and put back what its record says. Called under the machine
    lock, once no Run and no Lane uses it."""
    done: list[str] = []
    if teardown_left:
        for left in lanes():
            done.append(f"lane {left['id']} still recorded; tearing it down")
            done.extend(teardown(left["id"]))
    if sys.platform.startswith("linux"):
        done.extend(restore_linux())
    for path in sorted(read_json(STATE / "mountpoints"), key=len, reverse=True):
        with contextlib.suppress(OSError):
            os.rmdir(path)
            done.append(f"removed {path}")
    parent = ""
    with contextlib.suppress(OSError):
        parent = (STATE / "created-parent").read_text().strip()
    shutil.rmtree(ROOT)
    done.append(f"removed {ROOT}")
    if parent:
        with contextlib.suppress(OSError):
            os.rmdir(parent)
            done.append(f"removed {parent}")
    return done


def restore_linux() -> list[str]:
    done: list[str] = []
    run("systemctl", "stop", "orbit.slice")
    run("systemctl", "revert", "orbit.slice")
    lane_uids = set((STATE / "lane-uids").read_text().split())
    before = dict(
        line.split()
        for line in (STATE / "units").read_text().splitlines()
        if len(line.split()) == 2
    )
    manifest = set((STATE / "manifest").read_text().splitlines())
    # System services a Lane woke up. The system bus logs every activation with the uid that
    # asked; a unit that was not running when the framework was installed and that a Lane's
    # uid activated is stopped, and the files it created since then in its own state, cache,
    # configuration and log directories are removed. Whatever else is new in the system's
    # state directories is reported, not removed: it may be the machine owner's.
    since = (STATE / "installed-epoch").read_text().strip()
    journal = run(
        "journalctl", "-o", "cat", "--no-pager", "--since", f"@{since}", "-u", "dbus.service"
    )
    woken = woken_units(journal.stdout, lane_uids, before)
    for name in woken:
        unit = run("systemctl", "show", "-p", "Id", "--value", name).stdout.strip() or name
        if before.get(unit) == "active":
            continue
        shown = run(
            "systemctl", "show", "-p", "StateDirectory", "-p", "CacheDirectory",
            "-p", "ConfigurationDirectory", "-p", "LogsDirectory", "--value", unit,
        ).stdout.split()  # fmt: skip
        if run("systemctl", "stop", unit).returncode == 0:
            done.append(f"stopped {unit} (woken by a Lane)")
        run("systemctl", "reset-failed", unit)
        for directory in shown:
            for base in ("/var/lib", "/var/cache", "/etc", "/var/log"):
                top = Path(base) / directory
                if os.path.lexists(top):
                    done.extend(
                        f"removed {path} (created by {unit})" for path in remove_new(top, manifest)
                    )
    # The crash pipeline (apport, then whoopsie) woken by a Lane's crash reports: whoopsie
    # keeps an id it makes on its first run.
    reports = STATE / "lane-crash-reports"
    if reports.exists() and reports.read_text().strip():
        for path in ("/var/lib/whoopsie/whoopsie-id", "/run/lock/whoopsie"):
            if path not in manifest and os.path.lexists(path):
                remove_tree(Path(path))
                done.append(f"removed {path} (made for a Lane's crash report)")
    # Units that were active when the framework was installed and are not now.
    for unit, state in before.items():
        if state != "active" or re.match(r"(session-.*\.scope|user@.*|user-.*|run-.*)$", unit):
            continue
        now = run("systemctl", "show", "-p", "ActiveState", "--value", "--", unit).stdout.strip()
        if now == "active":
            continue
        run("systemctl", "reset-failed", "--", unit)
        if run("systemctl", "start", "--", unit).returncode == 0:
            done.append(f"restarted {unit} (was {now}, active before the Run)")
    for unit, state in units():
        if state == "failed" and unit == "whoopsie.service":
            run("systemctl", "reset-failed", unit)
            done.append(f"cleared failed {unit} (was {before.get(unit, 'not loaded')})")
    # Every Lane's per-uid journal file, once for the whole Run: journald rotates its journals
    # when it notices one deleted, so doing it per Lane would rotate the machine's logs once
    # per Lane.
    for uid in sorted(lane_uids):
        for top in ("/var/log/journal", "/run/log/journal"):
            for path in Path(top).glob(f"*/user-{uid}*.journal*") if os.path.isdir(top) else []:
                if re.fullmatch(rf"user-{uid}(@.*)?\.journal~?", path.name):
                    path.unlink(missing_ok=True)
                    done.append(f"removed {path}")
    # at's job counter, when no job is queued; lastlog's length, when what grew is zeros.
    seq = Path("/var/spool/cron/atjobs/.SEQ")
    saved = STATE / "at.SEQ"
    queued = run("atq").stdout.strip() if shutil.which("atq") else ""
    if saved.exists() and seq.exists() and saved.read_bytes() != seq.read_bytes() and not queued:
        shutil.copy2(saved, seq)
        done.append("restored at's job counter")
    size_file, lastlog = STATE / "lastlog.size", Path("/var/log/lastlog")
    if size_file.exists() and lastlog.exists():
        size = int(size_file.read_text())
        if lastlog.stat().st_size > size:
            with open(lastlog, "rb+") as handle:
                handle.seek(size)
                grown = handle.read()
                if not grown.strip(b"\0"):
                    handle.truncate(size)
                    done.append("truncated /var/log/lastlog to its length before the Run")
    etc = STATE / "etc"
    for name in ACCOUNT_FILES:
        digest = etc / f"{name}.sha256"
        if not digest.exists():
            continue
        if sha256(Path("/etc") / name) != digest.read_text().strip():
            done.append(f"/etc/{name} changed during the Run beyond the Lanes; /etc/{name}- left")
            continue
        backup = Path("/etc") / f"{name}-"
        if (etc / f"{name}-").exists():
            shutil.copy2(etc / f"{name}-", backup)
            done.append(f"restored {backup}")
        elif (etc / f"{name}-.absent").exists() and os.path.lexists(backup):
            backup.unlink()
            done.append(f"removed {backup} (absent before the Run)")
    for path in read_json(STATE / "runtime-dirs"):
        with contextlib.suppress(OSError):
            os.rmdir(path)
            done.append(f"removed {path}")
    for path in read_json(STATE / "runtime-locks"):
        if remove_unheld_lock(path):
            done.append(f"removed {path} (absent before the Run)")
    done.extend(
        f"NEW SINCE INSTALL (left): {path}" for path in state_dir_names() if path not in manifest
    )
    return done


def woken_units(journal: str, lane_uids: set[str], before: dict[str, str]) -> list[str]:
    """The units the system bus started at a Lane's request, as it logs each activation with
    the uid that asked, that were not running when the framework was installed."""
    woken: list[str] = []
    for line in journal.splitlines():
        found = re.search(r"unit=.([^ ]+?). requested by .* \(uid=(\d+) ", line)
        if (
            found
            and found.group(2) in lane_uids
            and before.get(found.group(1)) != "active"
            and found.group(1) not in woken
        ):
            woken.append(found.group(1))
    return woken


def units() -> list[tuple[str, str]]:
    """Every unit systemd has loaded and whether it is active."""
    listed = run("systemctl", "list-units", "--all", "--plain", "--no-legend").stdout
    found = []
    for line in listed.splitlines():
        words = line.split()
        if len(words) >= 3:
            found.append((words[0], words[2]))
    return sorted(found)


def state_dir_names() -> list[str]:
    """Every path below the system's state directories, on their own filesystems, never
    following a link: what a service a Lane woke would have created."""
    names: list[str] = []
    for top in STATE_DIRS:
        try:
            device = os.lstat(top).st_dev
        except OSError:
            continue
        names.append(top)
        for directory, subdirectories, files in os.walk(top):
            kept = []
            for name in subdirectories + files:
                path = os.path.join(directory, name)
                if any(path.startswith(prefix) for prefix in _UNLISTED):
                    continue
                try:
                    info = os.lstat(path)
                except OSError:
                    continue
                if info.st_dev != device:
                    continue
                names.append(path)
                if stat.S_ISDIR(info.st_mode) and name in subdirectories:
                    kept.append(name)
            subdirectories[:] = kept
    return sorted(names)


def remove_unheld_lock(path: str) -> bool:
    """Remove a lock file no process holds; False where there is none or one holds it."""
    try:
        descriptor = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        fcntl.lockf(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.unlink(path)
        return True
    except OSError:
        return False
    finally:
        os.close(descriptor)


def remove_new(top: Path, manifest: set[str]) -> list[str]:
    """Remove what below ``top`` is not in ``manifest``, deepest first; the paths removed."""
    removed: list[str] = []
    paths = [str(top)]
    for directory, subdirectories, files in os.walk(top):
        paths.extend(os.path.join(directory, name) for name in subdirectories + files)
    for path in sorted(paths, reverse=True):
        if path in manifest:
            continue
        with contextlib.suppress(OSError):
            info = os.lstat(path)
            if stat.S_ISDIR(info.st_mode):
                os.rmdir(path)
            else:
                os.unlink(path)
            removed.append(path)
    return removed


def remove_tree(path: Path) -> None:
    """Remove ``path`` on its own filesystem, never following a link in it."""
    info = os.lstat(path)
    if stat.S_ISDIR(info.st_mode):
        shutil.rmtree(path)
    else:
        path.unlink()


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --- Lanes ---------------------------------------------------------------------------------


def machine() -> tuple[int, int]:
    """The machine's CPUs and memory in MiB, which every Lane's share comes out of."""
    cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count()
    memory = 0
    with open("/proc/meminfo") as handle:
        for line in handle:
            if line.startswith("MemTotal:"):
                memory = int(line.split()[1]) // 1024
    return int(cpus or 1), memory


def admits(
    present: list[dict[str, Any]], *, cpus: int, memory_mb: int, overhead_mb: int, most: int
) -> str | None:
    """Why the machine has no room for one more Lane of ``cpus`` and ``memory_mb``, besides
    the ``present`` ones, the OS's ``overhead_mb`` per Lane included; None when it has."""
    total_cpus, total_mb = machine()
    used_cpus = sum(int(each["cpus"]) for each in present)
    used_mb = sum(int(each["memory_mb"]) + int(each["overhead_mb"]) for each in present)
    if len(present) + 1 > most:
        return f"{len(present)} Lanes are open, the most sandbox.station.lanes allows"
    if used_cpus + cpus > total_cpus:
        return f"{used_cpus} of its {total_cpus} CPUs are the open Lanes'; this one needs {cpus}"
    if used_mb + memory_mb + overhead_mb > total_mb:
        return (
            f"{used_mb} of its {total_mb} MiB are the open Lanes'; this one needs "
            f"{memory_mb + overhead_mb}"
        )
    return None


def fresh_uid(taken: list[int]) -> int:
    """The uid after every account of the Lane range and every earlier Lane of this install:
    a Lane's uid is never reused, so nothing an earlier one left is ever a later one's."""
    uid = max([FIRST_UID - 1, *(each for each in taken if FIRST_UID <= each <= LAST_UID)]) + 1
    if uid > LAST_UID:
        raise Refused("no Lane uid is left; uninstall the framework to start the range again")
    return uid


def gateway_address(uid: int) -> str:
    """The Lane's own loopback address, where its Gateway is: Lanes share the machine's
    network, so each takes the Gateway's port on an address of its own."""
    offset = uid - FIRST_UID
    return f"127.79.{offset // 254}.{offset % 254 + 1}"


def free_display(taken: set[int]) -> int:
    """The first display number from ``FIRST_DISPLAY`` that no X server, lock or Lane holds."""
    try:
        sockets = Path("/proc/net/unix").read_text()
    except OSError:
        sockets = ""
    for number in range(FIRST_DISPLAY, 1000):
        if number in taken:
            continue
        if os.path.lexists(f"/tmp/.X{number}-lock") or os.path.lexists(f"/tmp/.X11-unix/X{number}"):
            continue
        if re.search(rf"@/tmp/\.X11-unix/X{number}$", sockets, re.MULTILINE):
            continue
        return number
    raise Refused("no X display number is free")


def create(
    lane_id: str,
    *,
    token: str,
    episode: str,
    cpus: int,
    memory_mb: int,
    overhead_mb: int,
    most: int,
    tasks_max: int,
    held: bool,
) -> dict[str, Any]:
    """Admit and create one Lane; ``BUSY`` while the machine has no room for it."""
    if not _ID.fullmatch(lane_id):
        raise Refused(f"{lane_id!r} is not a Lane id")
    with machine_lock(held):
        if not (RUNS / token).exists():
            raise Refused(f"Run {token} is not registered on this machine")
        present = lanes()
        if why := admits(
            present, cpus=cpus, memory_mb=memory_mb, overhead_mb=overhead_mb, most=most
        ):
            print(json.dumps({"busy": why}), flush=True)
            raise SystemExit(BUSY)
        record = create_linux(lane_id, present)
        record.update(
            run=token,
            episode=episode,
            kept=False,
            cpus=cpus,
            memory_mb=memory_mb,
            overhead_mb=overhead_mb,
            created=time.time(),
        )
        write_json(LANES / f"{lane_id}.json", record)
    try:
        prepare_linux(record, tasks_max=tasks_max)
    except BaseException:
        teardown(lane_id)
        raise
    return record


def create_linux(lane_id: str, present: list[dict[str, Any]]) -> dict[str, Any]:
    """The account, under the machine lock: account databases and display numbers are
    every Lane's."""
    name = f"orbit_{lane_id}"
    if pwd_entry(name) is not None:
        raise Refused(f"an account {name} exists already")
    earlier = [int(uid) for uid in (STATE / "lane-uids").read_text().split()]
    accounts = [entry.pw_uid for entry in pwd.getpwall()]
    uid = fresh_uid(accounts + earlier)
    added = run(
        "useradd", "--create-home", "--user-group", "--uid", str(uid), "--shell", "/bin/bash",
        "--comment", "Orbit Lane", name,
    )  # fmt: skip
    if added.returncode:
        raise Refused(f"useradd {name}: {added.stderr.strip()}")
    with open(STATE / "lane-uids", "a") as handle:
        handle.write(f"{uid}\n")
    # Expired at once, so PAM refuses it everywhere (sshd, cron, at, su, sudo); its commands
    # still run, as guestd only changes the uid.
    run("usermod", "--expiredate", "1", name, check=True)
    entry = pwd.getpwnam(name)
    return {
        "id": lane_id,
        "user": name,
        "uid": entry.pw_uid,
        "gid": entry.pw_gid,
        "home": entry.pw_dir,
        "display": free_display({int(each["display"]) for each in present}),
        "slice": f"orbit-{lane_id}.slice",
        "address": gateway_address(entry.pw_uid),
    }


def prepare_linux(record: dict[str, Any], *, tasks_max: int) -> None:
    """What a Lane has besides its account: its private runtime directory and X cookie,
    made as the Lane so nothing in them is root's, its directories of the framework's paths,
    and its cgroup slice, which every process its guestd starts lands in."""
    child = os.fork()
    if child == 0:
        try:
            os.setgid(record["gid"])
            os.initgroups(record["user"], record["gid"])
            os.setuid(record["uid"])
            os.umask(0o077)
            home = Path(record["home"])
            for directory in (home / ".orbit" / "run", home / ".orbit" / "log"):
                directory.mkdir(parents=True, exist_ok=True)
            write_cookie(home / ".orbit" / "Xauthority", record["display"])
            os._exit(0)
        except BaseException as error:
            print(f"preparing the Lane's home: {error}", file=sys.stderr, flush=True)
            os._exit(1)
    _, status_code = os.waitpid(child, 0)
    if status_code:
        raise Refused(f"could not prepare {record['user']}'s home")
    own = LANE_DIRS / record["id"]
    own.mkdir(mode=0o700)
    for target, name in MOUNTPOINTS.items():
        (own / name).mkdir(mode=0o700 if target == "/opt/orbit" else 0o755)
    for name, lower in overlays(record).items():
        upper = own / "overlays" / name / "upper"
        upper.mkdir(parents=True)
        (own / "overlays" / name / "work").mkdir()
        # An overlay's root takes its upper directory's owner and mode: the lower one's.
        info = os.stat(lower)
        os.chown(upper, info.st_uid, info.st_gid)
        os.chmod(upper, stat.S_IMODE(info.st_mode))
    memory_mb = int(record["memory_mb"]) + int(record["overhead_mb"])
    run(
        "systemctl", "set-property", "--runtime", record["slice"], f"MemoryMax={memory_mb}M",
        f"CPUQuota={int(record['cpus']) * 100}%", f"TasksMax={tasks_max}", "MemorySwapMax=0",
        check=True,
    )  # fmt: skip
    unit = namespace_unit(record["id"])
    run(
        "systemd-run", "--quiet", f"--unit={unit}", f"--slice={record['slice']}",
        "-p", "OOMScoreAdjust=-1000", "--", "unshare", "--mount", "--propagation", "slave",
        "--", "/bin/sh", "-c", f"{namespace_script(record)} && exec sleep infinity",
        check=True,
    )  # fmt: skip
    for _ in range(150):
        pid = run("systemctl", "show", "-p", "MainPID", "--value", unit).stdout.strip()
        with contextlib.suppress(OSError):
            if pid not in ("", "0") and Path(f"/proc/{pid}/comm").read_text().strip() == "sleep":
                return
        time.sleep(0.1)
    said = run("journalctl", "--no-pager", "-o", "cat", "-n", "20", "-u", unit).stdout
    raise Refused(f"the Lane's mount namespace did not start: {said.strip()[-1000:]}")


def namespace_unit(lane_id: str) -> str:
    """The unit whose process holds the Lane's mount namespace, which its sessions enter."""
    return f"orbit-{lane_id}-ns.service"


def overlays(record: dict[str, Any]) -> dict[str, str]:
    """The Lane's overlays by name, each on the directory it overlays: the framework's
    Python, and the package directories of the machine's own Pythons."""
    found = {"python": str(ROOT / "python")}
    for index, path in enumerate(read_json(STATE / "overlays")):
        found[f"purelib{index}"] = path
    return found


def namespace_script(record: dict[str, Any]) -> str:
    """The shell commands, run as root in the Lane's new mount namespace, that make the
    engine's paths the Lane's own there."""
    own = LANE_DIRS / record["id"]
    steps = [
        f"mount --bind {shlex.quote(str(own / name))} {shlex.quote(target)}"
        for target, name in MOUNTPOINTS.items()
    ]
    for name, lower in overlays(record).items():
        target = FRAMEWORK_PYTHON if name == "python" else lower
        options = (
            f"lowerdir={lower},upperdir={own}/overlays/{name}/upper,"
            f"workdir={own}/overlays/{name}/work"
        )
        steps.append(f"mount -t overlay orbit -o {shlex.quote(options)} {shlex.quote(target)}")
    return " && ".join(steps)


def write_cookie(path: Path, display: int) -> None:
    """An X authority file of one fresh cookie, which admits the display on any host name
    (FamilyWild), so only the holder of the file connects."""

    def field(data: bytes) -> bytes:
        return struct.pack(">H", len(data)) + data

    entry = (
        struct.pack(">H", 0xFFFF)
        + field(b"")
        + field(str(display).encode())
        + field(b"MIT-MAGIC-COOKIE-1")
        + field(os.urandom(16))
    )
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(entry)


def pwd_entry(name: str) -> pwd.struct_passwd | None:
    try:
        return pwd.getpwnam(name)
    except KeyError:
        return None


def keep(lane_id: str) -> dict[str, Any]:
    """Leave the Lane, its account, session and workspace, for ``discard`` later: it belongs
    to no Run any more."""
    with machine_lock(False):
        record = lane(lane_id)
        if record is None:
            raise Refused(f"no Lane {lane_id} on this machine")
        record.update(kept=True, run=None)
        write_json(LANES / f"{lane_id}.json", record)
        return record


def teardown(lane_id: str) -> list[str]:
    """Remove one Lane and everything it left (``teardown_linux``), then its record."""
    record = lane(lane_id)
    if record is None:
        return [f"no Lane {lane_id} recorded"]
    done = teardown_linux(record) if sys.platform.startswith("linux") else []
    own = LANE_DIRS / lane_id
    if os.path.lexists(own):
        remove_tree(own)
    (LANES / f"{lane_id}.json").unlink(missing_ok=True)
    done.append(f"teardown {lane_id}: done")
    return done


def teardown_linux(record: dict[str, Any]) -> list[str]:
    """Order matters: first stop the account from starting anything new, then end every
    process of it, then remove what schedules work for it, then the account, then whatever
    it still owns anywhere, then the records other programs keep of it by name or uid."""
    name, uid, gid = record["user"], int(record["uid"]), int(record["gid"])
    unit = record["slice"]
    done: list[str] = []
    # 1. No new logins, cron or at runs: PAM refuses an expired account.
    if pwd_entry(name) is not None:
        run("usermod", "--expiredate", "1", "--lock", name)
    # 2. Every process in the Lane's slice at once (cgroup.kill catches a fork in flight),
    #    then every process of its uid anywhere else (cron and at jobs, an SSH login of its
    #    own, its systemd user manager), real or effective, until none is left.
    group = Path("/sys/fs/cgroup/orbit.slice") / unit
    with contextlib.suppress(OSError):
        (group / "cgroup.kill").write_text("1")
    run("loginctl", "disable-linger", name)
    if run("loginctl", "show-user", str(uid)).returncode == 0:
        run("loginctl", "terminate-user", str(uid))
        run("systemctl", "stop", f"user@{uid}.service", f"user-runtime-dir@{uid}.service")
        done.append(f"ended logind user {uid}")
    for _ in range(50):
        if not kill_account(uid, gid):
            break
        time.sleep(0.1)
    if left := account_processes(uid, gid):
        done.append(f"PROCESSES REMAIN: {' '.join(map(str, left))}")
    for _ in range(50):
        if not cgroup_processes(group):
            break
        time.sleep(0.1)
    run("systemctl", "stop", unit)
    run("systemctl", "stop", f"user-{uid}.slice")
    run(
        "systemctl", "reset-failed", f"user@{uid}.service", f"user-runtime-dir@{uid}.service",
        f"user-{uid}.slice",
    )  # fmt: skip
    # System V shared memory, semaphores and message queues the uid owns or created: nothing
    # removes them when their processes end (logind's RemoveIPC acts on logind users alone).
    done.extend(remove_ipc(uid))
    # Mounts the Lane made (FUSE through the setuid fusermount3) outlive their daemon and keep
    # its home from being removed: every FUSE mount of its uid and anything below its home,
    # deepest first.
    for target in lane_mounts(uid, record["home"]):
        if run("umount", "--lazy", "--", target).returncode == 0:
            done.append(f"unmounted {target}")
    # 3. Scheduled work kept by name.
    if run("crontab", "-r", "-u", name).returncode == 0:
        done.append("removed crontab")
    if shutil.which("atq"):
        for line in run("atq").stdout.splitlines():
            words = line.split()
            if words and words[-1] == name and run("atrm", words[0]).returncode == 0:
                done.append(f"removed at job {words[0]}")
    # 4. The login record, which needs the account to read.
    if shutil.which("lastlog"):
        shown = run("lastlog", "--user", name).stdout.splitlines()[1:]
        if any("Never logged in" not in line for line in shown):
            run("lastlog", "--clear", "--user", name)
            done.append("cleared lastlog record")
    # 5. The account, its group, home, mail spool and subordinate ids.
    if pwd_entry(name) is not None:
        run("userdel", "--remove", name)
        done.append(f"deleted account {name}")
    if run("getent", "group", name).returncode == 0:
        run("groupdel", name)
    # 6. Whatever the uid or gid still owns on any local filesystem.
    done.extend(remove_owned(uid, gid))
    # 7. Records other programs keep under the Lane's name or uid, owned by root.
    for pattern in NAMED_RECORDS:
        path = Path(pattern.format(name=name, uid=uid))
        if os.path.lexists(path):
            path.unlink()
            done.append(f"removed {path}")
    # The Lane's journal file stays until the framework goes: deleting one journald has open
    # makes it rotate every journal, the machine's own included. Lane uids are never reused.
    for top in ("/var/lib/systemd/coredump", "/var/lib/apport/coredump"):
        for path in Path(top).glob(f"core.*.{uid}.*") if os.path.isdir(top) else []:
            path.unlink(missing_ok=True)
            done.append(f"removed {path}")
    # 8. The slice's runtime settings, and any transient unit of the Lane systemd remembers.
    run("systemctl", "revert", unit)
    listed = run(
        "systemctl", "list-units", "--all", "--plain", "--no-legend", f"orbit-{record['id']}*"
    )
    for line in listed.stdout.splitlines():
        if words := line.split():
            run("systemctl", "stop", words[0])
            run("systemctl", "reset-failed", words[0])
    return done


def _ids(path: str) -> tuple[list[int], list[int]] | None:
    """A process's uids and gids (real, effective, saved, filesystem)."""
    try:
        with open(path) as handle:
            lines = {line.split(":", 1)[0]: line.split(":", 1)[1] for line in handle if ":" in line}
        return (list(map(int, lines["Uid"].split())), list(map(int, lines["Gid"].split())))
    except (OSError, KeyError, ValueError):
        return None


def account_processes(uid: int, gid: int) -> list[int]:
    """The processes whose real or effective uid, or real gid, is the Lane's."""
    found = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        ids = _ids(f"/proc/{entry}/status")
        if ids and (uid in ids[0][:2] or ids[1][0] == gid):
            found.append(int(entry))
    return found


def kill_account(uid: int, gid: int) -> bool:
    """Kill every process of the Lane's; whether there were any."""
    found = account_processes(uid, gid)
    for pid in found:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
    return bool(found)


def cgroup_processes(group: Path) -> list[str]:
    found: list[str] = []
    if not group.is_dir():
        return found
    for directory, _, files in os.walk(group):
        if "cgroup.procs" in files:
            with contextlib.suppress(OSError):
                found.extend(Path(directory, "cgroup.procs").read_text().split())
    return found


def remove_ipc(uid: int) -> list[str]:
    done = []
    for kind, flag, key in (("shm", "-m", "shmid"), ("sem", "-s", "semid"), ("msg", "-q", "msqid")):
        try:
            rows = Path(f"/proc/sysvipc/{kind}").read_text().splitlines()
        except OSError:
            continue
        if not rows:
            continue
        head = rows[0].split()
        for row in rows[1:]:
            fields = dict(zip(head, row.split(), strict=False))
            if str(uid) in (fields.get("uid"), fields.get("cuid")):
                run("ipcrm", flag, fields[key])
                done.append(f"removed System V {kind} {fields.get('key')}")
    return done


def mounts() -> list[tuple[str, str, str]]:
    """Every mount of this namespace as (target, filesystem type, super options)."""
    found = []
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        left, _, right = line.partition(" - ")
        target = left.split()[4].encode().decode("unicode_escape")
        fields = right.split()
        found.append((target, fields[0], fields[2] if len(fields) > 2 else ""))
    return found


def lane_mounts(uid: int, home: str) -> list[str]:
    targets = [
        target
        for target, kind, options in mounts()
        if (kind.startswith("fuse") and re.search(rf"(^|,)user_id={uid}(,|$)", options))
        or target.startswith(home + "/")
    ]
    return sorted(targets, reverse=True)


def remove_owned(uid: int, gid: int) -> list[str]:
    """Remove every entry ``uid`` or ``gid`` owns on a local filesystem: in /tmp, /var/tmp,
    /dev/shm, /run/lock, /var/crash, cron and at spools ... A directory of the Lane's that
    holds someone else's file is left, and reported. ``fwalk`` hands out directory
    descriptors and never follows a link, so a path swapped for a link mid-walk leads
    nowhere; each filesystem is walked on its own."""
    done: list[str] = []
    seen: set[int] = set()
    directories: list[str] = []
    for top, kind, _ in mounts():
        if kind not in LOCAL_FILESYSTEMS:
            continue
        try:
            device = os.lstat(top).st_dev
        except OSError:
            continue
        if device in seen:
            continue
        seen.add(device)
        for directory, subdirectories, files, descriptor in os.fwalk(top, follow_symlinks=False):
            kept = []
            for name in subdirectories + files:
                try:
                    info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                except OSError:
                    continue
                if info.st_dev != device:
                    continue
                path = os.path.join(directory, name)
                owned = info.st_uid == uid or info.st_gid == gid
                if stat.S_ISDIR(info.st_mode):
                    kept.append(name)
                    if owned:
                        directories.append(path)
                elif owned:
                    try:
                        os.unlink(name, dir_fd=descriptor)
                        done.append(f"removed {path}")
                        if directory == "/var/crash" and name.endswith(".crash"):
                            with open(STATE / "lane-crash-reports", "a") as log:
                                log.write(path + "\n")
                    except OSError as error:
                        done.append(f"LEFT {path} {error}")
            subdirectories[:] = [name for name in subdirectories if name in kept]
    for path in sorted(directories, key=lambda each: each.count("/"), reverse=True):
        try:
            os.rmdir(path)
            done.append(f"removed {path}/")
        except OSError as error:
            done.append(f"LEFT {path}/ {error}")
    return done


# --- requests ------------------------------------------------------------------------------


def status() -> dict[str, Any]:
    cpus, memory_mb = machine()
    return {
        "identity": installed_identity(),
        "root": str(ROOT),
        "lanes": lanes(),
        "runs": live_runs(),
        "cpus": cpus,
        "memory_mb": memory_mb,
    }


def join(identity: str, token: str) -> dict[str, Any]:
    """Join the framework another Run of this engine installed. Another engine's is replaced
    once nothing uses it; until then this Run cannot use the machine."""
    found = installed_identity()
    if found != identity:
        if live_runs() or lanes():
            raise Refused(
                f"another engine's framework ({found or 'unrecorded'}) is installed in {ROOT} "
                "and in use by its Runs or Lanes"
            )
        for line in uninstall():
            say(line)
        print(json.dumps({"reinstall": True}), flush=True)
        raise SystemExit(4)
    register_run(token)
    return status()


def leave(token: str) -> dict[str, Any]:
    """End a Run: its token goes, the Lanes of Runs that ended unannounced and of this one
    that are not kept go, and the framework goes once no Run and no Lane uses it."""
    done: list[str] = []
    with machine_lock(False):
        if not STATE.is_dir():
            return {"uninstalled": True, "done": ["no framework installed"]}
        (RUNS / token).unlink(missing_ok=True)
        alive = set(live_runs())
        for path in RUNS.glob("*"):
            if path.name not in alive:
                path.unlink(missing_ok=True)
        for record in lanes():
            if not record.get("kept") and record.get("run") not in alive:
                done.extend(teardown(record["id"]))
        if alive or lanes():
            return {"uninstalled": False, "done": done}
        done.extend(uninstall(teardown_left=False))
    return {"uninstalled": True, "done": done}


def discard(lane_id: str) -> dict[str, Any]:
    """Tear down a Lane by its id, kept or not; the framework goes once nothing uses it."""
    done = teardown(lane_id)
    with machine_lock(False):
        if STATE.is_dir() and not live_runs() and not lanes():
            done.extend(uninstall(teardown_left=False))
            return {"uninstalled": True, "done": done}
    return {"uninstalled": False, "done": done}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="stationctl", description=__doc__.splitlines()[0])
    parser.add_argument("--locked", action="store_true", help="the caller holds the lock")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("install", "join"):
        command = commands.add_parser(name)
        command.add_argument("--identity", required=True)
        command.add_argument("--run", required=True)
        if name == "install":
            command.add_argument("--made-parent")
    commands.add_parser("hold").add_argument("--run", required=True)
    commands.add_parser("slot")
    commands.add_parser("leave").add_argument("--run", required=True)
    commands.add_parser("status")
    for name in ("lane", "keep", "teardown", "discard"):
        commands.add_parser(name).add_argument("--id", required=True)
    creating = commands.add_parser("create")
    creating.add_argument("--id", required=True)
    creating.add_argument("--run", required=True)
    creating.add_argument("--episode", required=True)
    for option in ("--cpus", "--memory-mb", "--overhead-mb", "--lanes", "--tasks-max"):
        creating.add_argument(option, type=int, required=True)
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        print("stationctl runs as root", file=sys.stderr)
        return 2
    os.umask(0o022)
    try:
        result: object
        if args.command == "install":
            result = install(args.identity, args.run, args.made_parent)
        elif args.command == "join":
            with machine_lock(args.locked):
                result = join(args.identity, args.run)
        elif args.command == "hold":
            hold(args.run)
            return 0
        elif args.command == "slot":
            slot()
            return 0
        elif args.command == "leave":
            result = leave(args.run)
        elif args.command == "status":
            result = status()
        elif args.command == "lane":
            result = lane(args.id)
        elif args.command == "keep":
            result = keep(args.id)
        elif args.command == "teardown":
            result = {"done": teardown(args.id)}
        elif args.command == "discard":
            result = discard(args.id)
        else:
            result = create(
                args.id,
                token=args.run,
                episode=args.episode,
                cpus=args.cpus,
                memory_mb=args.memory_mb,
                overhead_mb=args.overhead_mb,
                most=args.lanes,
                tasks_max=args.tasks_max,
                held=args.locked,
            )
    except Refused as refused:
        print(json.dumps({"refused": str(refused)}), flush=True)
        return 3
    print(json.dumps(result), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
