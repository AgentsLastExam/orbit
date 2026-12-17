"""Orbit's program on a Station: the machine's record, its queue, its Lanes and their removal.

The station Provider runs this file as root, or on Windows as the elevated administrator, on
the framework's own Python, from the framework directory it installed
(``<version>/stationctl.py``); on Windows each version is also its launcher service
``OrbitStation-<version>`` (``service``). It is standard library only and imports nothing of
the engine's, since it runs on the machine rather than on the Host.

* **Framework.** It stays installed between Runs. Each engine's framework is a version of its
  own below the machine's directory (``STATION/<version>``), so Runs of different engines
  share the machine; a version no Run and no Lane uses goes when the next Run begins.
  ``uninstall``, which the Host runs for ``orbit station uninstall`` once no Run and no Lane
  is left, removes every version and puts back what the machine's record says.
* **Record.** The first install notes, in ``STATION/state``, which only the administrator
  reads, everything the framework and its Lanes change that is not a Lane's alone
  (``record_linux``, ``record_windows``, ``record_macos``): on Linux the account databases'
  backup copies, the system services that run, the names in the system's state directories
  and the counters a Lane advances; on Windows LogonUI's last account, what Remote Desktop
  makes per session and the services a sign-in changes, and, at the first install alone,
  whether Remote Desktop was on and which of the engine's directories the machine had; on
  macOS the login window's preferences, the first-login marker, the console's owner and at's
  counter, and, at the first install alone, whether Screen Sharing was on. It is taken again
  whenever a Run begins with no Lane on the machine, so it is the machine as its owner last
  left it.
* **Runs.** Every Run that uses the machine registers a token and holds a lock on it for as
  long as it runs (``hold``); a token nobody holds, older than ``RUN_GRACE_SEC``, is a Run
  that ended without saying so. A Run's beginning (``begin``) and end (``leave``) remove the
  Lanes such Runs left that were not kept, and, once no Lane is left, sweep what system
  services wrote for Lanes after them (``sweep``).
* **Lanes.** ``create`` waits in the machine's queue, first come first served, until its
  request is at the head and the machine has room: fewer Lanes than ``--lanes``, its CPUs
  beside the open Lanes', and its memory beside the open Lanes' and what the machine's own
  programs use now (``admits``). It then makes a fresh account, or on macOS takes one of the
  Mac's kept Lane accounts (``claim_macos``), and what its system's Lanes need beside it: on
  Linux its runtime directory, X cookie, cgroup slice and mount namespace; on Windows Remote
  Desktop access, a password, a loopback address and a guestd port and token; on macOS a
  Python of its own and a loopback alias. ``teardown`` removes one and everything it left, or
  on macOS puts its account back as its baseline has it, in an order each step of which
  exists because a residue was measured.

Every deletion goes through a descriptor or ``lstat``, and a link is removed, never followed;
what a Lane may have left where other accounts write is removed only where its uid or SID owns
it. What an operating system does differently lives in the functions named for it
(``*_linux``, ``*_windows``, ``*_macos``), so another system's Station adds its own beside
them.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import errno
import hashlib
import json
import os
import plistlib
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

if sys.platform == "win32":
    import _winapi
    import msvcrt
    import ntpath
    import traceback
    import winreg
    from ctypes import wintypes as w
else:
    import fcntl
    import pwd

#: This framework's directory: this file's own.
ROOT = Path(__file__).resolve().parent
#: The machine's directory of Orbit: its framework versions, its state and the Lanes' own
#: directories, which every version shares.
STATION = ROOT.parent
STATE = STATION / "state"
LANES = STATE / "lanes"
RUNS = STATE / "runs"
#: The requests waiting for a Lane, one file each, which its waiting ``create`` holds.
QUEUE = STATE / "queue"
#: Where each Lane's own copies of the framework's paths are, by Lane id.
LANE_DIRS = STATION / "lanes"
#: This framework's identity.
IDENTITY = ROOT / "identity"
#: How long a waiting ``create`` sleeps before it asks again whether its request may open a
#: Lane.
ADMISSION_RETRY_SEC = 3.0
#: How long a Run's token counts as alive before its Run holds it.
RUN_GRACE_SEC = 300
#: A Linux machine's Lane uids come from systemd's range for dynamic users, which ``useradd``
#: never hands out.
#: journald writes what such a uid logs into the system journal rather than a file of its
#: own, so a Lane leaves no journal file a later account of the same uid could read.
FIRST_UID, LAST_UID = 61184, 65519
#: A Mac's Lane uids: above the accounts macOS hands out from 501, below 1000.
MACOS_FIRST_UID, MACOS_LAST_UID = 600, 999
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
#: Where the engine runs the framework's Python. In a Linux Lane it is an overlay on the
#: framework's own, which the Lane's framework work may add packages to, as the verifier's
#: library, without changing the framework's.
FRAMEWORK_PYTHON = "/opt/orbit-python"
#: The machine's own Pythons that the episode may add the verifier's library to: their
#: package directories are each Lane's own overlay too (``purelibs``).
SYSTEM_PYTHONS = ("python3", "python3.12")
#: The cgroup of every Linux Lane's slice.
LANE_SLICES = Path("/sys/fs/cgroup/orbit.slice")
#: Where X servers make their sockets, which systemd's ``tmpfiles`` makes at boot for root,
#: world-writable and sticky: an X server run as a Lane uses it and does not make it.
X11_SOCKETS = "/tmp/.X11-unix"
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
#: included, though it ignores those as crashes in another mount namespace (Ubuntu 24.04);
#: and exim's retry database's, which it makes at its first delivery, a Lane's mail's
#: included (Debian 12). Removed at the end when it was absent and nothing holds it.
RUNTIME_LOCKS = ("/run/apport.lock", "/var/spool/exim4/db/retry.lockfile")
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
#: A framework version's directory below ``STATION``: its identity's first 16 hex digits.
_VERSION = re.compile(r"[0-9a-f]{16}")


class Refused(Exception):
    """A request this program will not carry out, with why."""


def say(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def run(*argv: str, check: bool = False, quiet: bool = True) -> subprocess.CompletedProcess[str]:
    """``argv`` with the C locale, its output captured; its failure raised with ``check``. A
    program the machine lacks, such as ``crontab`` on Fedora, fails as the shell's would."""
    try:
        done = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            errors="replace",
            env={**os.environ, "LC_ALL": "C"},
            check=False,
        )
    except FileNotFoundError:
        done = subprocess.CompletedProcess(argv, 127, "", f"{argv[0]}: not found")
    if check and done.returncode:
        raise Refused(f"{' '.join(argv)}: {(done.stderr or done.stdout).strip()[-500:]}")
    if not quiet and done.stderr.strip():
        say(done.stderr.strip())
    return done


# --- locking and records ----------------------------------------------------------------


@contextlib.contextmanager
def machine_lock(held: bool) -> Iterator[None]:
    """The lock every change to the framework and its Lanes takes: on the parent of the
    machine's directory, which exists before the framework does and outlives it, or on
    Windows the named mutex ``MUTEX``, so taking it leaves nothing behind. ``held`` when the
    caller took it already, as the installer does."""
    if held:
        yield
        return
    if sys.platform == "win32":
        with windows_mutex():
            yield
        return
    descriptor = os.open(STATION.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


#: Opens a file itself, never a link at its path, where the system can say so.
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def open_lockable(path: Path, *, create: bool = False) -> int:
    """A descriptor of ``path`` to lock; on Windows one that lets another process delete the
    file meanwhile, as ``leave`` deletes a Run's token that a session still holds."""
    if sys.platform != "win32":
        return os.open(path, (os.O_RDWR | os.O_CREAT if create else os.O_RDONLY) | _NOFOLLOW, 0o600)
    handle = win().kernel.CreateFileW(
        str(path),
        0x80000000 | 0x40000000,  # GENERIC_READ | GENERIC_WRITE
        0x7,  # FILE_SHARE_READ | WRITE | DELETE
        None,
        4 if create else 3,  # OPEN_ALWAYS, OPEN_EXISTING
        0x80 | 0x00200000,  # NORMAL | OPEN_REPARSE_POINT
        None,
    )
    if handle in (None, INVALID):
        raise ctypes.WinError(ctypes.get_last_error())
    return msvcrt.open_osfhandle(handle, os.O_RDWR)


def lock_file(descriptor: int, *, exclusive: bool, wait: bool) -> bool:
    """Lock an open file, shared or exclusive, waiting for it or not; whether it was had. The
    lock goes with the process that holds it."""
    if sys.platform == "win32":
        overlapped = (ctypes.c_byte * 32)()
        flags = (0x2 if exclusive else 0) | (0 if wait else 0x1)  # EXCLUSIVE, FAIL_IMMEDIATELY
        handle = msvcrt.get_osfhandle(descriptor)
        return bool(win().kernel.LockFileEx(handle, flags, 0, 1, 0, overlapped))
    try:
        operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(descriptor, operation | (0 if wait else fcntl.LOCK_NB))
        return True
    except BlockingIOError:
        return False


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
        return IDENTITY.read_text().strip()
    except OSError:
        return ""


def version_name(identity: str) -> str:
    """The directory below ``STATION`` of the framework of ``identity``."""
    return identity.removeprefix("sha256:")[:16]


# --- runs ---------------------------------------------------------------------------------


def register_run(token: str, identity: str) -> None:
    if not _TOKEN.fullmatch(token):
        raise Refused(f"{token!r} is not a Run token")
    write_json(RUNS / token, {"since": time.time(), "identity": identity})


def run_identity(token: str) -> str:
    """The framework a Run uses, as it registered it."""
    try:
        return str(read_json(RUNS / token).get("identity") or "")
    except (OSError, ValueError):
        return ""


def live_runs() -> list[str]:
    """The tokens of the Runs still running: held by their Run, or too new to be."""
    alive = []
    for path in sorted(RUNS.glob("*")) if RUNS.is_dir() else []:
        if not _TOKEN.fullmatch(path.name):
            continue
        held = held_by_another(path)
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
    descriptor = open_lockable(path)
    lock_file(descriptor, exclusive=False, wait=True)
    print("held", flush=True)
    while os.read(0, 4096):
        pass


def held_by_another(path: Path) -> bool:
    """Whether some process holds a lock on ``path``, as a Run's session holds its token and
    a waiting ``create`` its request."""
    try:
        descriptor = open_lockable(path)
    except OSError:
        return False  # gone meanwhile
    try:
        return not lock_file(descriptor, exclusive=True, wait=False)
    finally:
        os.close(descriptor)  # and with it the lock it had


def wait_for_end(ended: threading.Event) -> None:
    """Set ``ended`` once standard input closes: the caller's session has ended."""
    with contextlib.suppress(OSError):
        while os.read(0, 4096):
            pass
    ended.set()


def slot() -> None:
    """Hold the machine's verification slot until the caller's session ends, which its
    standard input says: where Lanes share the verifier directory, which Tasks name by a
    fixed path, their verifications take turns."""
    descriptor = open_lockable(STATE / "verification", create=True)
    lock_file(descriptor, exclusive=True, wait=True)
    print("held", flush=True)
    while os.read(0, 4096):
        pass


# --- install and uninstall -----------------------------------------------------------------


def install(identity: str, token: str, made_parent: str | None) -> dict[str, Any]:
    """Set this framework up, its files unpacked already, and begin the Run ``token`` with it.
    The machine's first install records the machine as it is (``record_machine``). Called
    under the machine lock."""
    first = not (STATE / "installed-epoch").exists()
    for directory in (STATE, LANES, RUNS, QUEUE, STATE / "etc"):
        directory.mkdir(mode=0o700, exist_ok=True)
    if first and made_parent:
        (STATE / "created-parent").write_text(made_parent + "\n")
    if sys.platform == "win32":
        LANE_DIRS.mkdir(mode=0o700, exist_ok=True)
        install_windows(first)
    else:
        os.chmod(STATION, 0o755)
        os.chmod(ROOT, 0o755)
        os.chmod(ROOT / "guestd", 0o700)
        if first:
            record_machine()
        if sys.platform == "darwin":
            # Each Lane's directory is its group's to enter: its own Python and its screen relay.
            LANE_DIRS.mkdir(mode=0o711, exist_ok=True)
        else:
            LANE_DIRS.mkdir(mode=0o700, exist_ok=True)
    IDENTITY.write_text(identity + "\n")
    return begin(identity, token)


def begin(identity: str, token: str) -> dict[str, Any]:
    """Begin the Run ``token`` on this framework. The Lanes of Runs that ended without saying
    so go unless kept, and so does a framework version no Run and no Lane uses; with no Lane
    on the machine, what Lanes left is swept and the machine recorded again as its owner left
    it. Called under the machine lock."""
    # Windows' Remote Desktop may refuse the Run, which then never registers.
    done = begin_windows() if sys.platform == "win32" else []
    register_run(token, identity)
    done.extend(end_runs())
    done.extend(remove_unused_versions())
    if sys.platform.startswith("linux"):
        install_linux()
    elif sys.platform == "darwin":
        done.extend(install_macos())
    if not lanes():
        done.extend(sweep())
        if sys.platform.startswith("linux"):
            record_linux()
        elif sys.platform == "win32":
            record_windows()
        elif sys.platform == "darwin":
            record_macos()
    return {**status(), "done": done}


def end_runs() -> list[str]:
    """Forget the Runs that ended, and remove their Lanes that were not kept."""
    alive = set(live_runs())
    for path in RUNS.glob("*"):
        if path.name not in alive:
            path.unlink(missing_ok=True)
    done: list[str] = []
    for record in lanes():
        if not record.get("kept") and record.get("run") not in alive:
            done.extend(teardown(record["id"]))
    return done


def versions() -> list[str]:
    """The framework versions on the machine, by directory."""
    if not STATION.is_dir():
        return []
    return sorted(
        entry.name
        for entry in STATION.iterdir()
        if _VERSION.fullmatch(entry.name) and entry.is_dir() and not entry.is_symlink()
    )


def remove_unused_versions() -> list[str]:
    """Remove each framework version that no live Run registered and no Lane, kept or not,
    was made by, and what an install that stopped left unpacking."""
    used = {ROOT.name, *(version_name(run_identity(token)) for token in live_runs())}
    used.update(version_name(str(record.get("framework") or "")) for record in lanes())
    done: list[str] = []
    for entry in sorted(STATION.iterdir()):
        name = entry.name.removesuffix(".unpacking")
        if name in used or not _VERSION.fullmatch(name) or entry.is_symlink():
            continue
        if sys.platform == "win32":
            remove_version_windows(entry)
        else:
            shutil.rmtree(entry)
        done.append(f"removed framework {entry.name}, which no Run and no Lane uses")
    return done


def install_linux() -> None:
    """The mountpoints of the paths each Lane's mount namespace makes its own, and the
    directory of X's sockets, which an X server run as a Lane cannot make: each made where
    absent, and recorded for the uninstall. The overlays follow the machine's Pythons as they
    are now."""
    overlays = purelibs()
    write_json(STATE / "overlays", overlays)
    made_file = STATE / "mountpoints"
    created: list[str] = read_json(made_file) if made_file.exists() else []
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
    if not os.path.lexists(X11_SOCKETS):
        os.mkdir(X11_SOCKETS, 0o700)
        os.chmod(X11_SOCKETS, 0o1777)
        created.append(X11_SOCKETS)
    write_json(made_file, created)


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
    """What the framework and its Lanes will change that is not a Lane's alone
    (``record_linux``, ``record_windows``, ``record_macos``), at the machine's first install."""
    if sys.platform.startswith("linux"):
        record_linux()
    elif sys.platform == "darwin":
        record_macos()
    elif sys.platform == "win32":
        record_windows()
    (STATE / "installed-epoch").write_text(f"{int(time.time())}\n")
    (STATE / "lane-uids").write_text("")
    (STATE / "lane-numbers").write_text("")


def record_linux() -> None:
    """The machine as Lanes find it, which the sweep puts back: the account databases'
    digests and backup copies, the runtime directories and locks it lacks, its units and their
    states, the names in its state directories, at's counter and lastlog's length. Taken at the
    first install and again whenever a Run begins with no Lane on the machine, so it is the
    machine as its owner last left it."""
    etc = STATE / "etc"
    shutil.rmtree(etc, ignore_errors=True)
    etc.mkdir(mode=0o700)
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
    (STATE / "at.SEQ").unlink(missing_ok=True)
    if os.path.exists("/var/spool/cron/atjobs/.SEQ"):
        shutil.copy2("/var/spool/cron/atjobs/.SEQ", STATE / "at.SEQ")
    (STATE / "lastlog.size").unlink(missing_ok=True)
    if os.path.exists("/var/log/lastlog"):
        (STATE / "lastlog.size").write_text(f"{os.stat('/var/log/lastlog').st_size}\n")
    (STATE / "recorded-epoch").write_text(f"{int(time.time())}\n")


def uninstall(teardown_left: bool = True) -> list[str]:
    """Remove the framework, every version of it, and put back what the machine's record
    says. Called under the machine lock, once no Run and no Lane uses it."""
    done: list[str] = []
    if teardown_left:
        for left in lanes():
            done.append(f"lane {left['id']} still recorded; tearing it down")
            done.extend(teardown(left["id"]))
    if sys.platform == "win32":
        return done + uninstall_windows()
    if sys.platform.startswith("linux"):
        done.extend(sweep_linux())
    elif sys.platform == "darwin":
        done.extend(restore_macos())
    for path in sorted(read_json(STATE / "mountpoints"), key=len, reverse=True):
        with contextlib.suppress(OSError):
            os.rmdir(path)
            done.append(f"removed {path}")
    parent = ""
    with contextlib.suppress(OSError):
        parent = (STATE / "created-parent").read_text().strip()
    shutil.rmtree(STATION)
    done.append(f"removed {STATION}")
    if parent:
        with contextlib.suppress(OSError):
            os.rmdir(parent)
            done.append(f"removed {parent}")
    return done


def sweep() -> list[str]:
    """What system services wrote for Lanes after them, once no Lane is on the machine
    (``sweep_linux``, ``sweep_windows``, ``sweep_macos``)."""
    if sys.platform == "win32":
        return sweep_windows()
    if sys.platform == "darwin":
        return sweep_macos()
    return sweep_linux() if sys.platform.startswith("linux") else []


def sweep_linux() -> list[str]:
    """Put back what the Lanes since the record changed outside their accounts, and what
    system services wrote for them after they were gone; called once no Lane is on the
    machine. Whatever else is new is reported and left: it may be the machine owner's."""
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
    since = (STATE / "recorded-epoch").read_text().strip()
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
    # Services a socket started since the record, as one of a Lane's connections does
    # (measured: Fedora's sssd-kcm, which Kerberos clients reach, kept a Lane's credential
    # cache in /var/lib/sss): stopped, as they start again at their next connection, with
    # what their account made since the record; and slices made since that hold nothing
    # (systemd-coredump's, for a Lane's crash).
    for unit, state in units():
        if before.get(unit) == "active" or state != "active":
            continue
        if unit.endswith(".slice") and unit != "orbit.slice":
            group = run("systemctl", "show", "-p", "ControlGroup", "--value", unit).stdout.strip()
            if group and not cgroup_processes(Path("/sys/fs/cgroup") / group.lstrip("/")):
                run("systemctl", "stop", unit)
                done.append(f"stopped {unit} (made for a Lane, empty)")
            continue
        triggers = run("systemctl", "show", "-p", "TriggeredBy", "--value", unit).stdout.split()
        if not unit.endswith(".service") or not any(t.endswith(".socket") for t in triggers):
            continue
        account = run("systemctl", "show", "-p", "User", "--value", unit).stdout.strip()
        if run("systemctl", "stop", unit).returncode == 0:
            done.append(f"stopped {unit} (a socket started it since the record)")
        owner = pwd_entry(account) if account and account != "root" else None
        for path in state_dir_names() if owner is not None else []:
            if path in manifest:
                continue
            with contextlib.suppress(OSError):
                info = os.lstat(path)
                if info.st_uid == owner.pw_uid and not stat.S_ISDIR(info.st_mode):
                    os.unlink(path)
                    done.append(f"removed {path} (made by {unit})")
    # The crash pipeline (apport, then whoopsie) woken by a Lane's crash reports: whoopsie
    # keeps an id it makes on its first run.
    reports = STATE / "lane-crash-reports"
    if reports.exists() and reports.read_text().strip():
        for path in ("/var/lib/whoopsie/whoopsie-id", "/run/lock/whoopsie"):
            if path not in manifest and os.path.lexists(path):
                remove_tree(Path(path))
                done.append(f"removed {path} (made for a Lane's crash report)")
    # Units that were active at the record and have failed since: one its owner stopped is
    # inactive, not failed, and stays as it is.
    for unit, state in before.items():
        if state != "active" or re.match(r"(session-.*\.scope|user@.*|user-.*|run-.*)$", unit):
            continue
        now = run("systemctl", "show", "-p", "ActiveState", "--value", "--", unit).stdout.strip()
        if now != "failed":
            continue
        run("systemctl", "reset-failed", "--", unit)
        if run("systemctl", "start", "--", unit).returncode == 0:
            done.append(f"restarted {unit} (failed since the record, active before)")
    for unit, state in units():
        if state == "failed" and unit == "whoopsie.service":
            run("systemctl", "reset-failed", unit)
            done.append(f"cleared failed {unit} (was {before.get(unit, 'not loaded')})")
    # Every Lane's per-uid journal file, once for every sweep: journald rotates its journals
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
            if backup.exists() and sha256(backup) == sha256(etc / f"{name}-"):
                continue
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
        f"new since the record (left): {path}" for path in state_dir_names() if path not in manifest
    )
    # The Lanes swept are gone for good: their uids may come round again.
    (STATE / "lane-uids").write_text("")
    (STATE / "lane-crash-reports").unlink(missing_ok=True)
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
    """The machine's CPUs and physical memory in MiB, which every Lane's share comes out of:
    swap never counts as memory."""
    if sys.platform == "win32":
        return machine_windows()
    cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count()
    memory = 0
    if sys.platform == "darwin":
        memory = int(run("sysctl", "-n", "hw.memsize").stdout.strip() or 0) >> 20
    else:
        memory = meminfo()["MemTotal"] >> 10
    return int(cpus or 1), memory


def admits(
    present: list[dict[str, Any]], *, cpus: int, memory_mb: int, desktop_mb: int, most: int
) -> str | None:
    """Why the machine has no room for one more Lane of ``cpus`` and ``memory_mb`` and a
    desktop of ``desktop_mb`` beside the ``present`` ones; None when it has.

    CPUs are held by what each Lane declared. Memory is measured: what is free for a new Lane
    is the machine's physical memory less what its programs outside Lanes use now
    (``outside_lanes_mb``) and what the open Lanes hold, each its Task's memory and its
    desktop's. With no Lane open, a Lane that fits the machine's memory is always admitted,
    so a machine that is short of memory still runs one; with one open, none is while macOS
    reports memory pressure (``pressure_macos``)."""
    total_cpus, total_mb = machine()
    if len(present) >= most:
        return f"the most Lanes it runs at once ({most}) are open"
    held_cpus = sum(int(each["cpus"]) for each in present)
    if held_cpus + cpus > total_cpus:
        return f"the open Lanes hold {held_cpus} of its {total_cpus} CPUs; this one needs {cpus}"
    needed = memory_mb + desktop_mb
    if not present:
        return None if needed <= total_mb else f"it needs {needed} MiB of its {total_mb}"
    if sys.platform == "darwin" and (pressure := pressure_macos()):
        return f"the system reports {pressure} memory pressure"
    held = sum(int(each["memory_mb"]) + int(each["desktop_mb"]) for each in present)
    outside = outside_lanes_mb(present)
    free = total_mb - outside - held
    if needed > free:
        return (
            f"it needs {needed} MiB and {max(free, 0)} are free: of the machine's {total_mb} "
            f"MiB, its own programs use {outside} and the {len(present)} open Lanes hold {held}"
        )
    return None


def outside_lanes_mb(present: list[dict[str, Any]]) -> int:
    """What the machine's programs outside its Lanes use now, in MiB
    (``outside_lanes_mb_linux``, ``outside_lanes_mb_windows``, ``outside_lanes_mb_macos``)."""
    if sys.platform == "win32":
        return outside_lanes_mb_windows(present)
    if sys.platform == "darwin":
        return outside_lanes_mb_macos(present)
    return outside_lanes_mb_linux(present)


def outside_lanes_mb_linux(present: list[dict[str, Any]]) -> int:
    """The machine's used physical memory, as ``MemAvailable`` leaves it, less what the
    Lanes' own slices use (``lane_usage_mb``)."""
    info = meminfo()
    used = (info["MemTotal"] - info["MemAvailable"]) >> 10
    return max(0, used - sum(lane_usage_mb(each) for each in present if each.get("slice")))


def outside_lanes_mb_windows(present: list[dict[str, Any]]) -> int:
    """The machine's physical memory in use (``GlobalMemoryStatusEx``), less what the Lanes'
    own processes hold of it (``lane_usage_mb_windows``)."""
    used = machine_windows()[1] - available_mb_windows()
    return max(0, used - sum(lane_usage_mb_windows(each) for each in present))


def outside_lanes_mb_macos(present: list[dict[str, Any]]) -> int:
    """The memory the Mac's programs use, as Activity Monitor counts it (``memory_used_macos``),
    less the physical footprint of the Lanes' own processes (``uid_footprint_mb``)."""
    lanes_mb = sum(uid_footprint_mb(int(each["uid"])) for each in present)
    return max(0, memory_used_macos() - lanes_mb)


def meminfo() -> dict[str, int]:
    """``/proc/meminfo`` in KiB."""
    found: dict[str, int] = {}
    with open("/proc/meminfo") as handle:
        for line in handle:
            name, _, value = line.partition(":")
            with contextlib.suppress(ValueError, IndexError):
                found[name] = int(value.split()[0])
    return found


def lane_usage_mb(record: dict[str, Any]) -> int:
    """What a Linux Lane's slice uses, in MiB, as ``MemAvailable`` counts use: its memory less
    the file cache the kernel reclaims under pressure."""
    group = LANE_SLICES / record["slice"]
    try:
        current = int((group / "memory.current").read_text())
        fields = dict(line.split() for line in (group / "memory.stat").read_text().splitlines())
    except (OSError, ValueError):
        return 0
    cache = int(fields.get("active_file", 0)) + int(fields.get("inactive_file", 0))
    return -(-max(0, current - cache) >> 20)


def desktop_mb(default_mb: int) -> int:
    """What a Lane's desktop takes on this machine: the most measured here
    (``measure``), or ``default_mb``, its system's, until a Lane was measured."""
    try:
        return int((STATE / "desktop-mb").read_text())
    except (OSError, ValueError):
        return default_mb


def measure(lane_id: str) -> dict[str, Any]:
    """Measure what a Lane takes with its desktop up and before its agent starts, and keep
    the most measured on the machine as its desktop's cost (``desktop_usage_mb``)."""
    record = lane(lane_id)
    if record is None:
        raise Refused(f"no Lane {lane_id} on this machine")
    used = desktop_usage_mb(record)
    with machine_lock(False):
        largest = max(used, desktop_mb(0))
        (STATE / "desktop-mb").write_text(f"{largest}\n")
    return {"desktop_mb": used, "largest": largest}


def desktop_usage_mb(record: dict[str, Any]) -> int:
    """What a Lane uses with its desktop up, in MiB: on Linux its slice's, on Windows its
    processes' commit (``lane_usage_mb_windows``), on macOS its uid's processes' physical
    footprint (``uid_footprint_mb``)."""
    if sys.platform == "win32":
        # Its commit: guestd's job, which the desktop's shell is in, limits commit, so a
        # desktop's cost that is not less than it leaves the Task its memory.
        return lane_usage_mb_windows(record, committed=True)
    if sys.platform == "darwin":
        return uid_footprint_mb(int(record["uid"]))
    return lane_usage_mb(record)


def next_uid(
    taken: set[int], after: int | None, first: int = FIRST_UID, last: int = LAST_UID
) -> int:
    """The first uid of the Lane range after ``after``, going round to its start, that is not
    ``taken``: by an account, or by a Lane since the last sweep. Uids go round the whole range,
    so the one a Lane had comes back only after every other one, its Lane long swept."""
    span = last - first + 1
    start = after - first + 1 if after is not None and first <= after <= last else 0
    for step in range(span):
        uid = first + (start + step) % span
        if uid not in taken:
            return uid
    raise Refused("every Lane uid is an account's or a Lane's not yet swept")


def gateway_address(uid: int, first: int = FIRST_UID) -> str:
    """The Lane's own loopback address, where its Gateway is: Lanes share the machine's
    network, so each takes the Gateway's port on an address of its own."""
    offset = uid - first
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


def tickets() -> list[dict[str, Any]]:
    """The requests waiting for a Lane, first come first: each a file its waiting ``create``
    holds. One that nobody holds, or of a Run that ended, is a request that ended, and goes.
    Called under the machine lock."""
    alive = set(live_runs())
    found: list[dict[str, Any]] = []
    for path in sorted(QUEUE.glob("*")) if QUEUE.is_dir() else []:
        if not _ID.fullmatch(path.name):
            continue
        try:
            ticket = read_json(path)
        except (OSError, ValueError):
            ticket = {}
        if not held_by_another(path) or ticket.get("run") not in alive:
            path.unlink(missing_ok=True)
            continue
        found.append({**ticket, "id": path.name})
    return sorted(found, key=lambda each: (float(each.get("since", 0)), each["id"]))


def create(
    lane_id: str,
    *,
    token: str,
    episode: str,
    cpus: int,
    memory_mb: int,
    desktop_default_mb: int,
    most: int,
    tasks_max: int,
    ended: threading.Event | None = None,
) -> dict[str, Any]:
    """Wait in the machine's queue, then admit and create one Lane.

    Requests are served first come first: only the one at the head of the queue opens a
    Lane, once the machine has room for it (``admits``), so a large request is never passed
    by smaller ones. It says why it waits whenever that changes, and leaves the queue once
    ``ended`` is set, its caller's session having ended, or its Run ends."""
    if not _ID.fullmatch(lane_id):
        raise Refused(f"{lane_id!r} is not a Lane id")
    path = QUEUE / lane_id
    with machine_lock(False):
        if not (RUNS / token).exists():
            raise Refused(f"Run {token} is not registered on this machine")
        QUEUE.mkdir(mode=0o700, exist_ok=True)
        if os.path.lexists(path):
            raise Refused(f"request {lane_id} is in the queue already")
        descriptor = open_lockable(path, create=True)
        asked = {"run": token, "episode": episode, "cpus": cpus, "memory_mb": memory_mb}
        os.write(descriptor, json.dumps({**asked, "since": time.time()}).encode())
        lock_file(descriptor, exclusive=False, wait=True)
    said: str | None = None
    try:
        while True:
            with machine_lock(False):
                if not (RUNS / token).exists():
                    raise Refused(f"Run {token} ended while its request waited")
                waiting = [each["id"] for each in tickets()]
                ahead = waiting.index(lane_id) if lane_id in waiting else 0
                present = lanes()
                cost = desktop_mb(desktop_default_mb)
                why = (
                    f"{ahead} earlier request{'s' if ahead > 1 else ''} in the machine's queue"
                    if ahead
                    else admits(present, cpus=cpus, memory_mb=memory_mb, desktop_mb=cost, most=most)
                )
                made: dict[str, Any] | None = None
                if why is None:
                    if sys.platform == "win32":
                        made = create_windows(lane_id, present)
                    elif sys.platform == "darwin":
                        made = claim_macos(lane_id, most)
                        if made is None:
                            why = "each of the Mac's Lane accounts it may use serves a Lane"
                    else:
                        made = create_linux(lane_id, present)
                if made is not None:
                    record = made
                    record.update(
                        run=token,
                        episode=episode,
                        kept=False,
                        cpus=cpus,
                        memory_mb=memory_mb,
                        desktop_mb=cost,
                        framework=installed_identity(),
                        created=time.time(),
                    )
                    write_json(LANES / f"{lane_id}.json", record)
                    break
            if why != said:
                print(json.dumps({"waiting": why}), flush=True)
                said = why
            if ended is None:
                time.sleep(ADMISSION_RETRY_SEC)
            elif ended.wait(ADMISSION_RETRY_SEC):
                raise Refused("the request was withdrawn before the machine had room for it")
    finally:
        path.unlink(missing_ok=True)
        os.close(descriptor)
    try:
        if sys.platform == "darwin":
            prepare_macos(record)
        elif sys.platform != "win32":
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
    pending = {int(uid) for uid in (STATE / "lane-uids").read_text().split()}
    accounts = {entry.pw_uid for entry in pwd.getpwall()}
    try:
        after: int | None = int((STATE / "uid-cursor").read_text())
    except (OSError, ValueError):
        after = None
    uid = next_uid(accounts | pending, after)
    added = run(
        "useradd", "--create-home", "--user-group", "--uid", str(uid), "--shell", "/bin/bash",
        "--comment", "Orbit Lane", name,
    )  # fmt: skip
    if added.returncode:
        raise Refused(f"useradd {name}: {added.stderr.strip()}")
    # Its home is its own alone: Debian 12's useradd makes it readable by every account.
    os.chmod(pwd.getpwnam(name).pw_dir, 0o700)
    with open(STATE / "lane-uids", "a") as handle:
        handle.write(f"{uid}\n")
    (STATE / "uid-cursor").write_text(f"{uid}\n")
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
    memory_mb = int(record["memory_mb"]) + int(record["desktop_mb"])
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
    """Remove one Lane and everything it left (``teardown_linux``, ``teardown_windows``,
    ``teardown_macos``), then its own directory and its record."""
    record = lane(lane_id)
    if record is None:
        return [f"no Lane {lane_id} recorded"]
    if sys.platform == "win32":
        done = teardown_windows(record)
    elif sys.platform == "darwin":
        done = teardown_macos(record)
    else:
        done = teardown_linux(record)
    own = LANE_DIRS / lane_id
    if os.path.lexists(own):
        remove_windows_tree(str(own)) if sys.platform == "win32" else remove_tree(own)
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
    group = LANE_SLICES / unit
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
    # 3. Scheduled work kept by name, and mail it sent that waits in the machine's queue:
    #    sudo mails root about each refused sudo, which a mail server that cannot deliver it
    #    keeps queued for good (Debian's exim).
    if run("crontab", "-r", "-u", name).returncode == 0:
        done.append("removed crontab")
    if shutil.which("atq"):
        for line in run("atq").stdout.splitlines():
            words = line.split()
            if words and words[-1] == name and run("atrm", words[0]).returncode == 0:
                done.append(f"removed at job {words[0]}")
    done.extend(remove_queued_mail(name))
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


def remove_queued_mail(name: str) -> list[str]:
    """Remove the mail ``name`` sent that waits in the machine's exim or Postfix queue."""
    done: list[str] = []
    exim = shutil.which("exim4", path=_PATH) or shutil.which("exim", path=_PATH)
    if exim:
        for line in run(exim, "-bpr").stdout.splitlines():
            found = re.match(r"\s*\S+\s+\S+\s+(\S+)\s+<([^>@]*)@?[^>]*>", line)
            if not found or found.group(2) != name:
                continue
            if run(exim, "-Mrm", found.group(1)).returncode == 0:
                done.append(f"removed its queued mail {found.group(1)}")
    if postqueue := shutil.which("postqueue", path=_PATH):
        for line in run(postqueue, "-j").stdout.splitlines():
            with contextlib.suppress(ValueError, AttributeError):
                queued = json.loads(line)
                sender = str(queued.get("sender", "")).partition("@")[0]
                if sender == name and run("postsuper", "-d", queued["queue_id"]).returncode == 0:
                    done.append(f"removed its queued mail {queued['queue_id']}")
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


# --- Windows: the system's interfaces -------------------------------------------------------
#
# A Windows Lane is a fresh local account allowed to sign in over Remote Desktop, whose desktop
# session the Host opens with its RDP client. Its guestd runs as SYSTEM in that session and its
# Cua Driver as the Lane, each in a job object, which only a SYSTEM process can start and hold:
# each framework version's launcher service ``SERVICE`` (this program's ``service`` mode,
# LocalSystem, demand start), which the administrator's ``stationctl`` reaches over ``PIPE``.
# Everything else runs in the administrator's own elevated session. What the Lanes change
# outside their accounts, Windows' own per-session and per-account records, is recorded and
# swept once no Lane is open; ``teardown_windows`` says, step by step, what a Lane leaves
# without each.


def launcher(version: str) -> tuple[str, str]:
    """A version's launcher service and its pipe, which SYSTEM and Administrators alone may
    open: one each, so a version's Lanes live and go with its own."""
    return f"OrbitStation-{version}", rf"\\.\pipe\orbit-station-{version}"


SERVICE, PIPE = launcher(ROOT.name)
PIPE_SDDL = "D:P(A;;GA;;;SY)(A;;GA;;;BA)"
#: The machine-wide lock of every change to the framework and its Lanes.
MUTEX = "Global\\OrbitStation"
#: Directories of the framework's own that only SYSTEM and Administrators may enter.
PRIVATE_SDDL = "O:BAD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
#: Directories of the framework's own that every account may also read and run: the Python,
#: Cua Driver and Git the agent's tools and CLIs run on.
SHARED_SDDL = "O:BAD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;0x1200a9;;;BU)"
#: What of a version every account runs, by directory.
SHARED_DIRS = ("python", "cua-driver", "git")
#: The paths the engine names on every Windows Sandbox (``C:\ProgramData\Orbit\python`` and
#: ``cua-driver``): links in the machine's directory to the version of the latest Run to
#: begin, since every Lane shares them.
LINKED_DIRS = ("python", "cua-driver")
#: The verifier directory's parent, which the episode makes on any Windows Sandbox where
#: Tasks name it (``C:\logs\verifier``): removed at the end when it was not there before.
ENGINE_DIRS = ("C:\\logs",)
#: Remote Desktop Users, which a Lane joins to sign in over Remote Desktop.
REMOTE_DESKTOP_USERS = "S-1-5-32-555"
#: Windows Server without the Remote Desktop Session Host role allows two sessions at once.
ADMINISTRATION_SESSIONS = 2

if sys.platform == "win32":
    H, D, B, P, S = w.HANDLE, w.DWORD, w.BOOL, w.LPVOID, w.LPCWSTR
    INVALID = ctypes.c_void_p(-1).value

    class SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("length", D), ("descriptor", P), ("inherit", B)]

    class STARTUPINFO(ctypes.Structure):
        _fields_ = [
            ("cb", D), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR), ("title", w.LPWSTR),
            ("x", D), ("y", D), ("xs", D), ("ys", D), ("xc", D), ("yc", D), ("fill", D),
            ("flags", D), ("show", w.WORD), ("r2", w.WORD), ("r3", w.LPBYTE),
            ("stdin", H), ("stdout", H), ("stderr", H),
        ]  # fmt: skip

    class STARTUPINFOEX(ctypes.Structure):
        _fields_ = [("info", STARTUPINFO), ("attributes", P)]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [("process", H), ("thread", H), ("pid", D), ("tid", D)]

    class WTS_SESSION_INFO(ctypes.Structure):
        _fields_ = [("id", D), ("station", w.LPWSTR), ("state", ctypes.c_int)]

    class WTS_PROCESS_INFO_EX(ctypes.Structure):
        _fields_ = [
            ("session", D), ("pid", D), ("name", w.LPWSTR), ("sid", P), ("threads", D),
            ("handles", D), ("pagefile", D), ("peak_pagefile", D), ("working_set", D),
            ("peak_working_set", D), ("user_time", ctypes.c_longlong),
            ("kernel_time", ctypes.c_longlong),
        ]  # fmt: skip

    class LUID_AND_ATTRIBUTES(ctypes.Structure):
        _pack_ = 4
        _fields_ = [("luid", ctypes.c_longlong), ("attributes", D)]

    class TOKEN_PRIVILEGES1(ctypes.Structure):
        _pack_ = 4
        _fields_ = [("count", D), ("privilege", LUID_AND_ATTRIBUTES)]

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in ("r", "w", "o", "rb", "wb", "ob")]

    class JOB_EXTENDED_LIMITS(ctypes.Structure):
        _fields_ = [
            ("per_process_time", ctypes.c_longlong), ("per_job_time", ctypes.c_longlong),
            ("flags", D), ("min_ws", ctypes.c_size_t), ("max_ws", ctypes.c_size_t),
            ("active", D), ("affinity", ctypes.c_size_t), ("priority", D), ("scheduling", D),
            ("io", IO_COUNTERS), ("process_memory", ctypes.c_size_t),
            ("job_memory", ctypes.c_size_t), ("peak_process_memory", ctypes.c_size_t),
            ("peak_job_memory", ctypes.c_size_t),
        ]  # fmt: skip

    class JOB_CPU_RATE(ctypes.Structure):
        _fields_ = [("flags", D), ("rate", D)]

    class CREDENTIAL(ctypes.Structure):
        _fields_ = [
            ("flags", D), ("type", D), ("target", w.LPWSTR), ("comment", w.LPWSTR),
            ("written", w.FILETIME), ("blob_size", D), ("blob", w.LPBYTE), ("persist", D),
            ("attribute_count", D), ("attributes", P), ("alias", w.LPWSTR), ("user", w.LPWSTR),
        ]  # fmt: skip

    class USER_INFO_1(ctypes.Structure):
        _fields_ = [
            ("name", w.LPWSTR), ("password", w.LPWSTR), ("password_age", D), ("privilege", D),
            ("home_dir", w.LPWSTR), ("comment", w.LPWSTR), ("flags", D), ("script_path", w.LPWSTR),
        ]  # fmt: skip

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("length", D), ("load", D), ("total_physical", ctypes.c_ulonglong),
            ("available_physical", ctypes.c_ulonglong), ("total_page", ctypes.c_ulonglong),
            ("available_page", ctypes.c_ulonglong), ("total_virtual", ctypes.c_ulonglong),
            ("available_virtual", ctypes.c_ulonglong), ("extended", ctypes.c_ulonglong),
        ]  # fmt: skip

    class SERVICE_STATUS(ctypes.Structure):
        _fields_ = [
            (name, D)
            for name in ("type", "state", "accepted", "exit", "specific", "checkpoint", "hint")
        ]

    SERVICE_MAIN = ctypes.WINFUNCTYPE(None, D, ctypes.POINTER(w.LPWSTR))
    HANDLER = ctypes.WINFUNCTYPE(D, D, D, P, P)

    class SERVICE_TABLE_ENTRY(ctypes.Structure):
        _fields_ = [("name", w.LPWSTR), ("proc", SERVICE_MAIN)]


class _Api:
    """The Windows functions this program calls, each declared once."""

    def __init__(self) -> None:
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        self.wts = ctypes.WinDLL("wtsapi32", use_last_error=True)
        self.userenv = ctypes.WinDLL("userenv", use_last_error=True)
        self.netapi = ctypes.WinDLL("netapi32", use_last_error=True)
        self.ntdll = ctypes.WinDLL("ntdll")
        ref = ctypes.POINTER
        size = ctypes.c_size_t
        table = [
            (self.kernel, "CloseHandle", B, [H]),
            (self.kernel, "CreateFileW", H, [S, D, D, P, D, D, H]),
            (self.kernel, "CreateDirectoryW", B, [S, P]),
            (self.kernel, "GetFinalPathNameByHandleW", D, [H, w.LPWSTR, D, D]),
            (self.kernel, "CreateNamedPipeW", H, [S, D, D, D, D, D, D, P]),
            (self.kernel, "ConnectNamedPipe", B, [H, P]),
            (self.kernel, "DisconnectNamedPipe", B, [H]),
            (self.kernel, "ReadFile", B, [H, P, D, ref(D), P]),
            (self.kernel, "WriteFile", B, [H, P, D, ref(D), P]),
            (self.kernel, "FlushFileBuffers", B, [H]),
            (self.kernel, "LockFileEx", B, [H, D, D, D, D, P]),
            (self.kernel, "InitializeProcThreadAttributeList", B, [P, D, D, ref(size)]),
            (self.kernel, "UpdateProcThreadAttribute", B, [P, D, size, P, size, P, P]),
            (self.kernel, "DeleteProcThreadAttributeList", None, [P]),
            (self.kernel, "GetCurrentProcess", H, []),
            (self.kernel, "OpenProcess", H, [D, B, D]),
            (self.kernel, "TerminateProcess", B, [H, w.UINT]),
            (self.kernel, "GetExitCodeProcess", B, [H, ref(D)]),
            (self.kernel, "QueryFullProcessImageNameW", B, [H, D, w.LPWSTR, ref(D)]),
            (self.kernel, "LocalFree", P, [P]),
            (self.kernel, "SetFileInformationByHandle", B, [H, ctypes.c_int, P, D]),
            (self.kernel, "CreateJobObjectW", H, [P, S]),
            (self.kernel, "SetInformationJobObject", B, [H, ctypes.c_int, P, D]),
            (self.kernel, "QueryInformationJobObject", B, [H, ctypes.c_int, P, D, ref(D)]),
            (self.kernel, "TerminateJobObject", B, [H, w.UINT]),
            (self.kernel, "IsProcessInJob", B, [H, H, ref(B)]),
            (self.kernel, "AssignProcessToJobObject", B, [H, H]),
            (self.kernel, "GetDriveTypeW", w.UINT, [S]),
            (self.kernel, "GlobalMemoryStatusEx", B, [P]),
            (self.kernel, "CreateMutexW", H, [P, B, S]),
            (self.kernel, "ReleaseMutex", B, [H]),
            (self.kernel, "WaitForSingleObject", D, [H, D]),
            (self.kernel, "GetDiskFreeSpaceExW", B, [S, P, P, P]),
            (self.advapi, "OpenProcessToken", B, [H, D, ref(H)]),
            (self.advapi, "DuplicateTokenEx", B, [H, D, P, ctypes.c_int, ctypes.c_int, ref(H)]),
            (self.advapi, "SetTokenInformation", B, [H, ctypes.c_int, P, D]),
            (self.advapi, "GetTokenInformation", B, [H, ctypes.c_int, P, D, ref(D)]),
            (self.advapi, "CreateProcessAsUserW", B, [H, S, w.LPWSTR, P, P, B, D, P, S, P, P]),
            (self.advapi, "LookupPrivilegeValueW", B, [S, S, ref(ctypes.c_longlong)]),
            (self.advapi, "AdjustTokenPrivileges", B, [H, B, P, D, P, P]),
            (self.advapi, "ConvertSidToStringSidW", B, [P, ref(w.LPWSTR)]),
            (self.advapi, "ConvertStringSidToSidW", B, [S, ref(P)]),
            (self.advapi, "LookupAccountNameW", B, [S, S, P, ref(D), w.LPWSTR, ref(D), ref(D)]),
            (self.advapi, "LookupAccountSidW", B, [S, P, w.LPWSTR, ref(D), w.LPWSTR, ref(D),
                                                   ref(D)]),
            (self.advapi, "GetSecurityInfo", D, [H, ctypes.c_int, D, ref(P), ref(P), P, P, ref(P)]),
            (self.advapi, "SetKernelObjectSecurity", B, [H, D, P]),
            (self.advapi, "ConvertStringSecurityDescriptorToSecurityDescriptorW", B,
             [S, D, ref(P), P]),
            (self.advapi, "ImpersonateLoggedOnUser", B, [H]),
            (self.advapi, "RevertToSelf", B, []),
            (self.advapi, "CredEnumerateW", B, [S, D, ref(D), ref(P)]),
            (self.advapi, "CredDeleteW", B, [S, D, D]),
            (self.advapi, "CredFree", None, [P]),
            (self.advapi, "RegisterServiceCtrlHandlerExW", H, [S, HANDLER, P]),
            (self.advapi, "SetServiceStatus", B, [H, ref(SERVICE_STATUS)]),
            (self.advapi, "StartServiceCtrlDispatcherW", B, [ref(SERVICE_TABLE_ENTRY)]),
            (self.advapi, "OpenSCManagerW", H, [S, S, D]),
            (self.advapi, "CreateServiceW", H, [H, S, S, D, D, D, D, S, S, P, S, S, S]),
            (self.advapi, "OpenServiceW", H, [H, S, D]),
            (self.advapi, "StartServiceW", B, [H, D, P]),
            (self.advapi, "ControlService", B, [H, D, ref(SERVICE_STATUS)]),
            (self.advapi, "QueryServiceStatus", B, [H, ref(SERVICE_STATUS)]),
            (self.advapi, "DeleteService", B, [H]),
            (self.advapi, "CloseServiceHandle", B, [H]),
            (self.advapi, "RegOpenKeyExW", ctypes.c_long, [H, S, D, D, ref(H)]),
            (self.advapi, "RegEnumKeyExW", ctypes.c_long, [H, D, w.LPWSTR, ref(D), P, P, P, P]),
            (self.advapi, "RegCloseKey", ctypes.c_long, [H]),
            (self.wts, "WTSEnumerateSessionsW", B, [H, D, D, ref(P), ref(D)]),
            (self.wts, "WTSQuerySessionInformationW", B, [H, D, ctypes.c_int, ref(P), ref(D)]),
            (self.wts, "WTSEnumerateProcessesExW", B, [H, ref(D), D, ref(P), ref(D)]),
            (self.wts, "WTSFreeMemoryExW", B, [ctypes.c_int, P, D]),
            (self.wts, "WTSFreeMemory", None, [P]),
            (self.wts, "WTSLogoffSession", B, [H, D, B]),
            (self.wts, "WTSDisconnectSession", B, [H, D, B]),
            (self.wts, "WTSQueryUserToken", B, [w.ULONG, ref(H)]),
            (self.userenv, "CreateEnvironmentBlock", B, [ref(P), H, B]),
            (self.userenv, "DestroyEnvironmentBlock", B, [P]),
            (self.userenv, "DeleteProfileW", B, [S, S, S]),
            (self.netapi, "NetUserAdd", D, [S, D, P, ref(D)]),
            (self.netapi, "NetUserDel", D, [S, S]),
            (self.netapi, "NetUserSetInfo", D, [S, S, D, P, ref(D)]),
            (self.netapi, "NetLocalGroupAddMembers", D, [S, S, D, P, D]),
        ]  # fmt: skip
        for library, name, result, arguments in table:
            function = getattr(library, name)
            function.restype, function.argtypes = result, arguments
        self.ntdll.NtDeleteKey.argtypes = [H]
        self.ntdll.NtDeleteKey.restype = ctypes.c_long
        self.ntdll.NtQuerySystemInformation.argtypes = [ctypes.c_int, P, D, ref(D)]
        self.ntdll.NtQuerySystemInformation.restype = ctypes.c_long


_api: _Api | None = None


def win() -> _Api:
    global _api
    if _api is None:
        _api = _Api()
    return _api


def check(ok: Any) -> Any:
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    return ok


def opened(handle: Any) -> Any:
    if handle in (None, 0, INVALID):
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


@contextlib.contextmanager
def windows_mutex() -> Iterator[None]:
    """The machine-wide lock: a named mutex, released by its holder's thread or its end."""
    handle = opened(win().kernel.CreateMutexW(None, False, MUTEX))
    try:
        if win().kernel.WaitForSingleObject(handle, 0xFFFFFFFF) not in (0, 0x80):  # or abandoned
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield
        finally:
            win().kernel.ReleaseMutex(handle)
    finally:
        win().kernel.CloseHandle(handle)


def sid_string(sid: Any) -> str:
    text = w.LPWSTR()
    check(win().advapi.ConvertSidToStringSidW(sid, ctypes.byref(text)))
    try:
        return str(text.value)
    finally:
        win().kernel.LocalFree(text)


def sid_of(name: str) -> str:
    """The SID of an account or group by its name."""
    size, domain_size, use = D(0), D(0), D()
    win().advapi.LookupAccountNameW(
        None, name, None, ctypes.byref(size), None, ctypes.byref(domain_size), ctypes.byref(use)
    )
    sid = ctypes.create_string_buffer(size.value)
    domain = ctypes.create_unicode_buffer(domain_size.value)
    check(
        win().advapi.LookupAccountNameW(
            None,
            name,
            sid,
            ctypes.byref(size),
            domain,
            ctypes.byref(domain_size),
            ctypes.byref(use),
        )
    )
    return sid_string(sid)


def name_of(sid: str) -> str:
    """The name of an account or group by its SID, as this machine's language has it."""
    binary = P()
    check(win().advapi.ConvertStringSidToSidW(sid, ctypes.byref(binary)))
    try:
        name, domain = ctypes.create_unicode_buffer(256), ctypes.create_unicode_buffer(256)
        size, domain_size, use = D(256), D(256), D()
        check(
            win().advapi.LookupAccountSidW(
                None,
                binary,
                name,
                ctypes.byref(size),
                domain,
                ctypes.byref(domain_size),
                ctypes.byref(use),
            )
        )
        return name.value
    finally:
        win().kernel.LocalFree(binary)


def descriptor(sddl: str) -> Any:
    sd = P()
    check(
        win().advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, ctypes.byref(sd), None
        )
    )
    return sd


#: What the launcher and the administrator's teardown use of their tokens.
PRIVILEGES = (
    "SeTcbPrivilege",
    "SeAssignPrimaryTokenPrivilege",
    "SeIncreaseQuotaPrivilege",
    "SeBackupPrivilege",
    "SeRestorePrivilege",
    "SeTakeOwnershipPrivilege",
    "SeDebugPrivilege",
    "SeSecurityPrivilege",
)


def enable_privileges() -> None:
    """Enable those of ``PRIVILEGES`` this process's token holds: all for SYSTEM; backup,
    restore, ownership and debugging for an elevated administrator."""
    token = H()
    api = win()
    check(api.advapi.OpenProcessToken(api.kernel.GetCurrentProcess(), 0x28, ctypes.byref(token)))
    try:
        for name in PRIVILEGES:
            luid = ctypes.c_longlong()
            if api.advapi.LookupPrivilegeValueW(None, name, ctypes.byref(luid)):
                wanted = TOKEN_PRIVILEGES1(1, LUID_AND_ATTRIBUTES(luid.value, 2))
                api.advapi.AdjustTokenPrivileges(token, False, ctypes.byref(wanted), 0, None, None)
    finally:
        api.kernel.CloseHandle(token)


def own_token() -> Any:
    """A primary copy of this process's token."""
    own, primary = H(), H()
    api = win()
    check(api.advapi.OpenProcessToken(api.kernel.GetCurrentProcess(), 0xF01FF, ctypes.byref(own)))
    try:
        check(api.advapi.DuplicateTokenEx(own, 0x02000000, None, 2, 1, ctypes.byref(primary)))
    finally:
        api.kernel.CloseHandle(own)
    return primary


def user_token(session: int) -> Any:
    """The token of the account signed in to ``session`` (SYSTEM alone may ask)."""
    token = H()
    check(win().wts.WTSQueryUserToken(session, ctypes.byref(token)))
    return token


def environment_of(token: Any) -> dict[str, str]:
    """The environment Windows gives the account of ``token`` as it signs in."""
    block = P()
    check(win().userenv.CreateEnvironmentBlock(ctypes.byref(block), token, False))
    values: dict[str, str] = {}
    try:
        address = block.value or 0
        while entry := ctypes.wstring_at(address):
            key, _, value = entry.partition("=")
            if key:
                values[key] = value
            address += (len(entry) + 1) * 2
    finally:
        win().userenv.DestroyEnvironmentBlock(block)
    return values


def sessions() -> list[dict[str, Any]]:
    """Every session of the machine: its id, station, state (0 active, 4 disconnected) and
    the account signed in to it."""
    table, count, found = P(), D(), []
    api = win()
    check(api.wts.WTSEnumerateSessionsW(None, 0, 1, ctypes.byref(table), ctypes.byref(count)))
    try:
        infos = ctypes.cast(table, ctypes.POINTER(WTS_SESSION_INFO))
        for index in range(count.value):
            info = infos[index]
            buffer, size, user = P(), D(), ""
            if api.wts.WTSQuerySessionInformationW(
                None, info.id, 5, ctypes.byref(buffer), ctypes.byref(size)
            ):
                user = ctypes.wstring_at(buffer.value)
                api.wts.WTSFreeMemory(buffer)
            found.append(
                {"id": info.id, "station": info.station, "state": info.state, "user": user}
            )
    finally:
        api.wts.WTSFreeMemory(table)
    return found


def session_of(account: str, *, active: bool = True) -> int | None:
    for each in sessions():
        if each["user"].casefold() == account.casefold() and (each["state"] == 0 or not active):
            return int(each["id"])
    return None


def processes(sid: str | None = None, session: int | None = None) -> list[dict[str, Any]]:
    """The machine's processes, of ``sid`` or in ``session`` where named."""
    for attempt in range(5):
        try:
            return _processes(sid, session)
        except OSError:
            if attempt == 4:
                raise
            time.sleep(0.2)
    return []


def _processes(sid: str | None, session: int | None) -> list[dict[str, Any]]:
    level, table, count, found = D(1), P(), D(), []
    api = win()
    check(
        api.wts.WTSEnumerateProcessesExW(
            None, ctypes.byref(level), 0xFFFFFFFE, ctypes.byref(table), ctypes.byref(count)
        )
    )
    try:
        infos = ctypes.cast(table, ctypes.POINTER(WTS_PROCESS_INFO_EX))
        for index in range(count.value):
            info = infos[index]
            owner = sid_string(info.sid) if info.sid else ""
            if (sid is not None and owner != sid) or (
                session is not None and info.session != session
            ):
                continue
            found.append(
                {"pid": info.pid, "name": info.name, "session": info.session, "sid": owner}
            )
    finally:
        api.wts.WTSFreeMemoryExW(1, table, count)
    return found


def image_of(pid: int) -> str:
    """The full path of a process's program; empty when it cannot be read."""
    handle = win().kernel.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        size = D(1024)
        buffer = ctypes.create_unicode_buffer(size.value)
        ok = win().kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size))
        return buffer.value if ok else ""
    finally:
        win().kernel.CloseHandle(handle)


def kill(pid: int) -> None:
    handle = win().kernel.OpenProcess(0x1, False, pid)
    if handle:
        win().kernel.TerminateProcess(handle, 1)
        win().kernel.CloseHandle(handle)


class Job:
    """A job object that ends every process in it once closed, with a memory limit on all of
    them together and a hard cap on their share of the CPUs, where given."""

    def __init__(self, memory_mb: int | None = None, cpu_percent: float | None = None) -> None:
        api = win()
        self.handle = opened(api.kernel.CreateJobObjectW(None, None))
        limits = JOB_EXTENDED_LIMITS()
        limits.flags = 0x2000  # KILL_ON_JOB_CLOSE
        if memory_mb:
            limits.flags |= 0x200  # JOB_MEMORY
            limits.job_memory = int(memory_mb) << 20
        check(
            api.kernel.SetInformationJobObject(
                self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)
            )
        )
        if cpu_percent:
            # In hundredths of a percent of all the machine's CPUs; ENABLE | HARD_CAP.
            rate = JOB_CPU_RATE(0x1 | 0x4, max(1, min(10000, round(cpu_percent * 100))))
            check(
                api.kernel.SetInformationJobObject(
                    self.handle, 15, ctypes.byref(rate), ctypes.sizeof(rate)
                )
            )

    def pids(self) -> list[int]:
        buffer = (ctypes.c_size_t * 1026)()
        check(
            win().kernel.QueryInformationJobObject(
                self.handle, 3, buffer, ctypes.sizeof(buffer), None
            )
        )
        count = ctypes.cast(buffer, ctypes.POINTER(D))[1]  # NumberOfProcessIdsInList
        return [int(buffer[1 + index]) for index in range(count)]

    def limits(self) -> dict[str, Any]:
        limits = JOB_EXTENDED_LIMITS()
        check(
            win().kernel.QueryInformationJobObject(
                self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits), None
            )
        )
        rate = JOB_CPU_RATE()
        win().kernel.QueryInformationJobObject(
            self.handle, 15, ctypes.byref(rate), ctypes.sizeof(rate), None
        )
        return {
            "memory_mb": limits.job_memory >> 20,
            "peak_mb": limits.peak_job_memory >> 20,
            "cpu_rate": rate.rate,
            "pids": self.pids(),
        }

    def assign(self, pid: int) -> None:
        process = opened(win().kernel.OpenProcess(0x1 | 0x100, False, pid))  # TERMINATE|SET_QUOTA
        try:
            check(win().kernel.AssignProcessToJobObject(self.handle, process))
        finally:
            win().kernel.CloseHandle(process)

    def close(self) -> None:
        if self.handle:
            win().kernel.TerminateJobObject(self.handle, 1)
            win().kernel.CloseHandle(self.handle)
            self.handle = None


def start_process(
    token: Any, command: str, env: dict[str, str], output: str, job: Job, cwd: str
) -> tuple[Any, int]:
    """Start ``command`` hidden, with ``token``, on the session's interactive desktop, in
    ``job`` from its first instruction, its output appended to ``output``, inheriting only
    those handles."""
    api = win()
    inheritable = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), None, True)
    out = opened(
        api.kernel.CreateFileW(
            output, 0x4 | 0x100000, 0x7, ctypes.byref(inheritable), 4, 0x80, None
        )
    )  # APPEND | SYNCHRONIZE, OPEN_ALWAYS
    null = opened(
        api.kernel.CreateFileW("NUL", 0x80000000, 0x3, ctypes.byref(inheritable), 3, 0, None)
    )
    size = ctypes.c_size_t()
    api.kernel.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(size))
    attributes = ctypes.create_string_buffer(size.value)
    check(api.kernel.InitializeProcThreadAttributeList(attributes, 2, 0, ctypes.byref(size)))
    info = PROCESS_INFORMATION()
    try:
        handles = (H * 2)(null, out)
        check(
            api.kernel.UpdateProcThreadAttribute(
                attributes, 0, 0x20002, handles, ctypes.sizeof(handles), None, None
            )
        )
        jobs = (H * 1)(job.handle)
        check(
            api.kernel.UpdateProcThreadAttribute(
                attributes, 0, 0x2000D, jobs, ctypes.sizeof(jobs), None, None
            )
        )
        startup = STARTUPINFOEX()
        startup.info.cb = ctypes.sizeof(STARTUPINFOEX)
        startup.info.desktop = "winsta0\\default"
        startup.info.flags = 0x1 | 0x100  # USESHOWWINDOW | USESTDHANDLES
        startup.info.show = 0
        startup.info.stdin, startup.info.stdout, startup.info.stderr = null, out, out
        startup.attributes = ctypes.cast(attributes, P)
        ordered = sorted(env.items(), key=lambda item: item[0].upper())
        block = ctypes.create_unicode_buffer("\0".join(f"{k}={v}" for k, v in ordered) + "\0")
        check(
            api.advapi.CreateProcessAsUserW(
                token,
                None,
                ctypes.create_unicode_buffer(command),
                None,
                None,
                True,
                0x400 | 0x10 | 0x80000,  # UNICODE_ENVIRONMENT | NEW_CONSOLE | EXTENDED_STARTUPINFO
                block,
                cwd,
                ctypes.byref(startup),
                ctypes.byref(info),
            )
        )
    finally:
        api.kernel.DeleteProcThreadAttributeList(attributes)
        api.kernel.CloseHandle(out)
        api.kernel.CloseHandle(null)
    api.kernel.CloseHandle(info.thread)
    return info.process, int(info.pid)


def alive(process: Any) -> bool:
    code = D()
    return bool(win().kernel.GetExitCodeProcess(process, ctypes.byref(code))) and code.value == 259


# --- Windows: files, never through a link ---------------------------------------------------


def final_path(handle: Any) -> str:
    size = 512
    while True:
        buffer = ctypes.create_unicode_buffer(size)
        length = win().kernel.GetFinalPathNameByHandleW(handle, buffer, size, 0)
        if not length:
            raise ctypes.WinError(ctypes.get_last_error())
        if length < size:
            break
        size = length + 1
    text = buffer.value
    return ("\\\\" + text[8:]) if text.startswith("\\\\?\\UNC\\") else text.removeprefix("\\\\?\\")


def open_exact(path: str, access: int) -> Any:
    """A handle to ``path`` itself (a link, not its target), with backup semantics, only if no
    directory on its way is a link: the handle's own final path must be ``path``."""
    handle = win().kernel.CreateFileW(path, access, 0x7, None, 3, 0x02000000 | 0x00200000, None)
    if handle in (None, INVALID):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        final = final_path(handle)
        if final.casefold() != ntpath.normpath(path).casefold():
            raise OSError(f"{path} leads to {final} through a link")
    except BaseException:
        win().kernel.CloseHandle(handle)
        raise
    return handle


def owner_of(path: str) -> str:
    handle = open_exact(path, 0x20000)  # READ_CONTROL
    try:
        owner, sd = P(), P()
        error = win().advapi.GetSecurityInfo(
            handle, 1, 0x1, ctypes.byref(owner), None, None, None, ctypes.byref(sd)
        )
        if error:
            raise ctypes.WinError(error)
        try:
            return sid_string(owner)
        finally:
            win().kernel.LocalFree(sd)
    finally:
        win().kernel.CloseHandle(handle)


def is_reparse(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def scan(directory: str) -> list[tuple[str, os.stat_result]]:
    try:
        with os.scandir(directory) as entries:
            return [(entry.path, entry.stat(follow_symlinks=False)) for entry in entries]
    except OSError:
        return []


def delete_one(path: str) -> None:
    try:
        handle = open_exact(path, 0x10000)  # DELETE
    except FileNotFoundError:
        return
    try:
        flags = D(0x1 | 0x2 | 0x10)  # DELETE | POSIX_SEMANTICS | IGNORE_READONLY_ATTRIBUTE
        if not win().kernel.SetFileInformationByHandle(
            handle, 21, ctypes.byref(flags), ctypes.sizeof(flags)
        ):
            one = ctypes.c_ubyte(1)
            check(win().kernel.SetFileInformationByHandle(handle, 4, ctypes.byref(one), 1))
    finally:
        win().kernel.CloseHandle(handle)


def remove_windows_tree(path: str) -> dict[str, Any]:
    """Delete a file, a link (never its target) or a directory tree, whatever its access
    lists say. Every directory is listed before it is deleted; a link is never entered."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return {"entries": 0, "links": []}
    found, links = [path], []
    if is_reparse(info):
        links.append(path)
    pending = [path] if stat.S_ISDIR(info.st_mode) and not is_reparse(info) else []
    while pending:
        for item, entry in scan(pending.pop()):
            found.append(item)
            if is_reparse(entry):
                links.append(item)
            elif stat.S_ISDIR(entry.st_mode):
                pending.append(item)
    for each in reversed(found):
        delete_one(each)
    if os.path.lexists(path):
        raise OSError(f"{path} is still there")
    return {"entries": len(found), "links": links}


def make_private(path: str, sddl: str = PRIVATE_SDDL) -> None:
    """Make a directory, or give one it finds, the access list ``sddl``."""
    sd = descriptor(sddl)
    try:
        attributes = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), sd, False)
        if win().kernel.CreateDirectoryW(path, ctypes.byref(attributes)):
            return
        if ctypes.get_last_error() != 183:  # ALREADY_EXISTS
            raise ctypes.WinError(ctypes.get_last_error())
        handle = open_exact(path, 0x40000 | 0x80000)  # WRITE_DAC | WRITE_OWNER
        try:
            # Owner and access list; protected, so nothing inherited stays beside them.
            check(win().advapi.SetKernelObjectSecurity(handle, 0x1 | 0x4 | 0x80000000, sd))
        finally:
            win().kernel.CloseHandle(handle)
    finally:
        win().kernel.LocalFree(sd)


def owned(root: str, sid: str, below: bool) -> list[str]:
    """Entries under ``root`` that ``sid`` owns; a directory it owns is reported whole. With
    ``below``, directories it does not own are searched too. Links are never entered."""
    found, pending = [], [root]
    while pending:
        for item, info in scan(pending.pop()):
            try:
                owner = owner_of(item)
            except OSError:
                continue
            if owner == sid:
                found.append(item)
            elif below and stat.S_ISDIR(info.st_mode) and not is_reparse(info):
                pending.append(item)
    return found


def fixed_volumes() -> list[str]:
    drives = os.listdrives() if hasattr(os, "listdrives") else ["C:\\"]
    return [drive for drive in drives if win().kernel.GetDriveTypeW(drive) == 3]


def shared_places(sid: str) -> list[tuple[str, bool | None]]:
    """Where a Lane can write outside its profile, as (root, whether to search below it);
    None marks the Lane's own recycle bin, which goes whole."""
    system = os.environ.get("SYSTEMDRIVE", "C:") + "\\"
    places: list[tuple[str, bool | None]] = [
        (os.environ.get("PROGRAMDATA", system + "ProgramData"), True),
        (os.path.join(os.environ.get("SYSTEMROOT", system + "Windows"), "Temp"), True),
        (os.path.join(system, "Users", "Public"), True),
        (system, False),
        *((directory, True) for directory in ENGINE_DIRS if os.path.isdir(directory)),
    ]
    for volume in fixed_volumes():
        recycled = os.path.join(volume, "$Recycle.Bin", sid)
        if os.path.lexists(recycled):
            places.append((recycled, None))
        if volume.casefold() != system.casefold():
            places.append((volume, True))
    return places


# --- Windows: the registry -------------------------------------------------------------------

#: Where Windows keeps a deleted account's traces outside its profile, which DeleteProfileW
#: leaves: keys named by the SID (or ``<SID>_...``, ``{<SID>}``) below these (HKLM); ``*`` is
#: one level of any name (Winlogon's per-session keys).
SID_NAMED_KEYS = (
    r"SYSTEM\CurrentControlSet\Services\bam\State\UserSettings",
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\Group Policy\DataStore",
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\Group Policy\State",
    r"SOFTWARE\Microsoft\Windows Search\UninstalledStoreApps",
    r"SOFTWARE\WOW6432Node\Microsoft\Windows Search\UninstalledStoreApps",
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\TouchKeyboard\Users",
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\AppModel\StateRepository\Cache\User\Index\UserSid",
    r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileService\References",
    r"SOFTWARE\Microsoft\IdentityCRL\NegativeCache",
    r"SOFTWARE\Microsoft\IdentityCRL\NegativeCache\1",
    r"SOFTWARE\Microsoft\IdentityCRL\ThrottleCache",
    r"SOFTWARE\Microsoft\IdentityCRL\StoredIdentities",
    r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon\VolatileUserMgrKey\*",
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\Appx\PackageRepair",
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\SystemProtectedUserData",
    # On a client edition: Windows Search's index of each account's files, and its apps'
    # deployment state.
    r"SOFTWARE\Microsoft\Windows Search\Gather\Windows\SystemIndex\Sites",
    r"SOFTWARE\WOW6432Node\Microsoft\Windows Search\Gather\Windows\SystemIndex\Sites",
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\Appx\PackageState",
)
#: Values named by the SID; ``*`` is one level of any name.
SID_NAMED_VALUES = (
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\NetCache\PurgeAtNextLogoff",
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\Authentication\LogonUI\UserTileRemote",
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\Appx\PackageRepair",
    # Edge's updater, by app, at an account's sign-in.
    r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\ClientStateMedium\*\LastWasDefault",
)
#: Values whose data begins with the SID: the per-account programs (OneDrive's, at a first
#: sign-in on a client edition) that Windows' record of installed programs tracks.
SID_PREFIXED_VALUES = (r"SOFTWARE\Microsoft\Windows\CurrentVersion\UFH\ARP",)
#: Where wlidsvc caches what it asked for which account: what a Lane's sign-in, which starts
#: it, has it write, for the console's account too, is removed once no Lane is open.
IDENTITY_CACHES = (
    r"SOFTWARE\Microsoft\IdentityCRL\NegativeCache",
    r"SOFTWARE\Microsoft\IdentityCRL\NegativeCache\1",
    r"SOFTWARE\Microsoft\IdentityCRL\ThrottleCache",
)
#: Keys (children of these) whose value of the given name is the SID.
SID_VALUED_KEYS = (
    (r"SOFTWARE\Microsoft\UserManager\Users", "Sid"),
    (
        r"SOFTWARE\Microsoft\Windows\CurrentVersion\AppModel\StateRepository\Cache\User\Data",
        "UserSid",
    ),
    (
        r"SOFTWARE\Microsoft\Windows\CurrentVersion\Authentication\LogonUI\SessionData",
        "LoggedOnUserSID",
    ),
)
FIREWALL_POLICY = r"SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters\FirewallPolicy"
BAM = r"SYSTEM\CurrentControlSet\Services\bam\State\UserSettings"
VOLATILE = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon\VolatileUserMgrKey"
VIDEO = r"SYSTEM\CurrentControlSet\Control\Video"
TERM_REASON = r"SOFTWARE\Microsoft\Windows\Windows Error Reporting\TermReason"
PROFILES = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion"
#: Display adapters, keyboards, monitors, mice: removing a session's devices stamps their
#: class's LastDeleteDate.
DEVICE_CLASSES = (
    "{4d36e968-e325-11ce-bfc1-08002be10318}",
    "{4d36e96b-e325-11ce-bfc1-08002be10318}",
    "{4d36e96e-e325-11ce-bfc1-08002be10318}",
    "{4d36e96f-e325-11ce-bfc1-08002be10318}",
)
LOGONUI = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Authentication\LogonUI"
LOGONUI_VALUES = (
    "SelectedUserSID",
    "LastLoggedOnUser",
    "LastLoggedOnSAMUser",
    "LastLoggedOnUserSID",
    "LastLoggedOnDisplayName",
    "LastLoggedOnProvider",
)
#: Services whose start type a Lane's session changes (PcaSvc: demand to automatic, at a
#: program's first launch).
RESTORED_SERVICES = ("PcaSvc",)
#: Demand-start services a Lane's sign-in starts that write its traces after it is gone
#: (wlidsvc writes per-account IdentityCRL entries minutes later).
STOPPED_AT_END = ("wlidsvc",)
#: How long after a Lane's teardown Windows still writes records of it (wlidsvc's, about
#: three minutes): each sweep until then removes them again.
LATE_WRITES_SEC = 600
#: Where Windows says whether Remote Desktop accepts connections (``fDenyTSConnections``),
#: which every Lane's desktop needs.
TERMINAL_SERVER = r"SYSTEM\CurrentControlSet\Control\Terminal Server"
#: The services of Remote Desktop, in the order they stop: a client edition runs none of them
#: while it is off.
REMOTE_DESKTOP_SERVICES = ("UmRdpService", "TermService", "SessionEnv")
#: Orbit's firewall rules where it turned Remote Desktop on: they block its port from the
#: network, which the firewall does not filter loopback by, so the Lanes' clients reach it
#: through their SSH sessions alone.
REMOTE_DESKTOP_RULES = ("OrbitStation-RemoteDesktop-TCP", "OrbitStation-RemoteDesktop-UDP")
#: The port Remote Desktop listens on, which each Lane's SSH session forwards.
REMOTE_DESKTOP_PORT = 3389
_SYSTEM32 = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32")
_SC, _NETSH = os.path.join(_SYSTEM32, "sc.exe"), os.path.join(_SYSTEM32, "netsh.exe")
#: Values Windows writes at each Remote Desktop session or sign-out, whatever its account, by
#: key and name prefix: the desktop window manager's activity id of each session number, and
#: the time of the last sign-out. Put back as recorded.
SESSION_VALUES = (
    (r"SOFTWARE\Microsoft\Windows\Dwm", "DwmInitSessionActivityId_"),
    (r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon", "LastLogOffEndTimePerfCounter"),
)
#: A key Windows makes at the first Remote Desktop session since boot, naming the session's
#: display adapter: put back as recorded, or removed where the record had none.
SESSION_KEYS = (r"SYSTEM\CurrentControlSet\Services\WUDFRd\Video",)


def session_values() -> dict[str, Any]:
    """What ``SESSION_VALUES`` and ``SESSION_KEYS`` hold now: by key, each value's data and
    type; None for a key that is absent."""

    def plain(data: Any, kind: int) -> Any:
        return bytes(data).hex() if kind == winreg.REG_BINARY else data

    found: dict[str, Any] = {}
    for key, prefix in SESSION_VALUES:
        found[key] = {name: [plain(data, kind), kind] for name, data, kind in _key_values(key)
                      if name.startswith(prefix)}  # fmt: skip
    for key in SESSION_KEYS:
        values = _key_values(key)
        found[key] = (
            {name: [plain(data, kind), kind] for name, data, kind in values} if values else None
        )
    return found


def restore_session_values(recorded_values: dict[str, Any]) -> list[str]:
    done = []
    now = session_values()
    for key, want in recorded_values.items():
        have = now.get(key)
        if want is None:
            if have is not None and delete_key_tree(key):
                done.append(f"removed {key}")
            continue
        for name in sorted(set(have or {}) - set(want)):
            _delete_value(key, name)
            done.append(f"removed {key} [{name}]")
        for name, (data, kind) in want.items():
            if (have or {}).get(name) != [data, kind]:
                _set_value(
                    key, name, kind, bytes.fromhex(data) if kind == winreg.REG_BINARY else data
                )
                done.append(f"restored {key} [{name}]")
    return done


def _key_names(path: str) -> list[str]:
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, path, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY
        ) as key:
            found, index = [], 0
            while True:
                try:
                    found.append(winreg.EnumKey(key, index))
                except OSError:
                    return found
                index += 1
    except OSError:
        return []


def _key_values(path: str) -> list[tuple[str, Any, int]]:
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, path, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY
        ) as key:
            found, index = [], 0
            while True:
                try:
                    found.append(winreg.EnumValue(key, index))
                except OSError:
                    return found
                index += 1
    except OSError:
        return []


def _delete_value(path: str, name: str) -> None:
    handle = _open_key_backup(path)
    if handle is None:
        return
    try:
        winreg.DeleteValue(handle.value, name)
    finally:
        win().advapi.RegCloseKey(handle)


def _set_value(path: str, name: str, kind: int, data: Any) -> None:
    handle = _open_key_backup(path)
    if handle is None:
        raise FileNotFoundError(path)
    try:
        winreg.SetValueEx(handle.value, name, 0, kind, data)
    finally:
        win().advapi.RegCloseKey(handle)


def _open_key_backup(path: str) -> Any:
    """HKLM\\path opened with the backup and restore privileges, its access list ignored;
    None where it does not exist."""
    handle = H()
    error = win().advapi.RegOpenKeyExW(
        H(winreg.HKEY_LOCAL_MACHINE), path, 0x4, 0x100, ctypes.byref(handle)
    )  # REG_OPTION_BACKUP_RESTORE
    if error == 2:
        return None
    if error:
        raise ctypes.WinError(error)
    return handle


def delete_key_tree(path: str) -> bool:
    """Delete HKLM\\path and every key below it, whatever their access lists say; whether it
    existed."""
    api = win()
    handle = _open_key_backup(path)
    if handle is None:
        return False
    children = []
    try:
        index = 0
        while True:
            name = ctypes.create_unicode_buffer(256)
            size = D(256)
            if api.advapi.RegEnumKeyExW(
                handle, index, name, ctypes.byref(size), None, None, None, None
            ):
                break
            children.append(name.value)
            index += 1
    finally:
        api.advapi.RegCloseKey(handle)
    for child in children:
        delete_key_tree(path + "\\" + child)
    handle = _open_key_backup(path)
    if handle is None:
        return True
    try:
        status_code = api.ntdll.NtDeleteKey(handle)
        if status_code:
            raise OSError(f"NtDeleteKey {path}: {status_code & 0xFFFFFFFF:#x}")
    finally:
        api.advapi.RegCloseKey(handle)
    return True


def registry_residue(sid: str) -> dict[str, Any]:
    """Remove the keys and values Windows keeps of a deleted account by its SID, and its
    accounts' hidden firewall rules (a Lane's AppContainers each have some)."""
    removed: list[str] = []
    mine = sid.casefold()
    for parent in SID_NAMED_KEYS:
        for each in matching_keys(parent):
            for child in _key_names(each):
                name = child.casefold()
                if (
                    name.strip("{}") == mine
                    or name.startswith(mine + "_")
                    or name.endswith("_" + mine)
                ):
                    delete_key_tree(each + "\\" + child)
                    removed.append(each + "\\" + child)
    for path in SID_NAMED_VALUES:
        for each in matching_keys(path):
            for name, _, _ in _key_values(each):
                if name.casefold() == mine:
                    _delete_value(each, name)
                    removed.append(f"{each} [{name}]")
    for path in SID_PREFIXED_VALUES:
        for name, data, _ in _key_values(path):
            first = data[0] if isinstance(data, list) and data else data
            if str(first).casefold().startswith(mine + "\\"):
                _delete_value(path, name)
                removed.append(f"{path} [{name}]")
    for parent, value_name in SID_VALUED_KEYS:
        for child in _key_names(parent):
            values = {name.casefold(): data for name, data, _ in _key_values(parent + "\\" + child)}
            if str(values.get(value_name.casefold(), "")).casefold() == sid.casefold():
                delete_key_tree(parent + "\\" + child)
                removed.append(parent + "\\" + child)
    rules = 0
    pending = [FIREWALL_POLICY]
    while pending:
        path = pending.pop()
        pending.extend(path + "\\" + child for child in _key_names(path))
        if path.rsplit("\\", 1)[-1].casefold() == "firewallrules":
            for name, data, _ in _key_values(path):
                if f"|LUOwn={sid}|".casefold() in str(data).casefold():
                    _delete_value(path, name)
                    rules += 1
    return {
        "removed": removed,
        "firewall_rule_values": rules,
        "logonui": restore_logonui(only_if_sid=sid),
    }


def matching_keys(pattern: str) -> list[str]:
    """The keys a path names, where ``*`` stands for any one key name."""
    found = [""]
    for part in pattern.split("\\"):
        if part == "*":
            found = [
                f"{each}\\{child}" for each in found for child in _key_names(each.lstrip("\\"))
            ]
        else:
            found = [f"{each}\\{part}" for each in found]
    return [each.lstrip("\\") for each in found]


def session_registry_cleanup(session_ids: list[int]) -> list[str]:
    """The keys Windows makes per Remote Desktop session (its desktop window manager's
    account in BAM, Winlogon's volatile per-session key), unless the record had them."""
    state, removed = recorded(), []
    for number in session_ids:
        dwm = f"S-1-5-90-0-{number}"
        if dwm not in (state.get("bam") or [dwm]) and delete_key_tree(BAM + "\\" + dwm):
            removed.append(BAM + "\\" + dwm)
        key = VOLATILE + "\\" + str(number)
        if (
            str(number) not in (state.get("volatile") or [str(number)])
            and not _key_names(key)
            and delete_key_tree(key)
        ):
            removed.append(key)
    return removed


def session_registry_sweep(state: dict[str, Any]) -> list[str]:
    """At the end: the per-session keys of sessions that are gone, made since the record."""
    removed = []
    live = {str(each["id"]) for each in sessions()}
    for child in _key_names(VOLATILE):
        if (
            child not in (state.get("volatile") or [])
            and child not in live
            and not _key_names(VOLATILE + "\\" + child)
        ):
            delete_key_tree(VOLATILE + "\\" + child)
            removed.append(VOLATILE + "\\" + child)
    for child in _key_names(BAM):
        if (
            child.startswith("S-1-5-90-0-")
            and child not in (state.get("bam") or [])
            and child.rsplit("-", 1)[-1] not in live
        ):
            delete_key_tree(BAM + "\\" + child)
            removed.append(BAM + "\\" + child)
    return removed


def term_reason_cleanup(seen: dict[str, list[float]]) -> list[str]:
    """Windows Error Reporting's records of the Lane's processes that Windows ended at its
    sign-out, by process id, made while that id was the Lane's."""
    removed = []
    for child in _key_names(TERM_REASON):
        if not child.isdigit() or child not in seen:
            continue
        values = {name: data for name, data, _ in _key_values(TERM_REASON + "\\" + child)}
        try:
            made = int(values.get("CreationTime", 0)) / 1e7 - 11644473600
        except (TypeError, ValueError):
            continue
        first, last = seen[child]
        if first - 2 <= made <= last + 30:
            delete_key_tree(TERM_REASON + "\\" + child)
            removed.append(child)
    return removed


def _last_delete(device_class: str) -> str | None:
    for name, data, _ in _key_values(rf"SYSTEM\CurrentControlSet\Control\Class\{device_class}"):
        if name == "LastDeleteDate":
            return bytes(data).hex()
    return None


def restore_last_delete(wanted: dict[str, str | None]) -> list[str]:
    changed = []
    for device_class, value in wanted.items():
        if _last_delete(device_class) == value:
            continue
        path = rf"SYSTEM\CurrentControlSet\Control\Class\{device_class}"
        if value is None:
            _delete_value(path, "LastDeleteDate")
        else:
            _set_value(path, "LastDeleteDate", winreg.REG_BINARY, bytes.fromhex(value))
        changed.append(device_class)
    return changed


def recorded() -> dict[str, Any]:
    try:
        return dict(read_json(STATE / "windows.json"))
    except OSError:
        return {}


def restore_logonui(only_if_sid: str | None = None) -> list[str] | str:
    """LogonUI's selected and last signed-in account, as the record has them; with
    ``only_if_sid``, only where that account is the one LogonUI selects."""
    state = recorded().get("logonui")
    if state is None:
        return "nothing recorded"
    current = {name: (data, kind) for name, data, kind in _key_values(LOGONUI)}
    selected = str(current.get("SelectedUserSID", ("",))[0])
    if only_if_sid and selected.casefold() != only_if_sid.casefold():
        return "unchanged"
    changed = []
    for name in LOGONUI_VALUES:
        want, have = state.get(name), current.get(name)
        if want is None and have is not None:
            _delete_value(LOGONUI, name)
            changed.append(name)
        elif want is not None and (have is None or list(have) != list(want)):
            _set_value(LOGONUI, name, want[1], want[0])
            changed.append(name)
    return changed


def _tree_files(root: str) -> list[str]:
    found, pending = [], [root]
    while pending:
        for item, info in scan(pending.pop()):
            found.append(os.path.relpath(item, root))
            if stat.S_ISDIR(info.st_mode) and not is_reparse(info):
                pending.append(item)
    return sorted(found)


def _start_type(name: str) -> list[int] | None:
    values = {
        key: data for key, data, _ in _key_values(rf"SYSTEM\CurrentControlSet\Services\{name}")
    }
    if "Start" not in values:
        return None
    return [int(values["Start"]), int(values.get("DelayedAutostart", 0))]


def hive_loaded(sid: str) -> bool:
    for key in (sid, f"{sid}_Classes"):
        try:
            winreg.OpenKey(winreg.HKEY_USERS, key).Close()
            return True
        except OSError:
            continue
    return False


def profile_path(sid: str) -> str | None:
    for name, data, _ in _key_values(rf"{PROFILES}\ProfileList\{sid}"):
        if name == "ProfileImagePath":
            return os.path.expandvars(str(data))
    return None


def profile_registry_cleanup(sid: str) -> list[str]:
    """The SID's ProfileList and ProfileGuid entries, where DeleteProfileW left any."""
    removed = []
    if delete_key_tree(rf"{PROFILES}\ProfileList\{sid}"):
        removed.append(f"ProfileList\\{sid}")
    for guid in _key_names(rf"{PROFILES}\ProfileGuid"):
        values = {name: data for name, data, _ in _key_values(rf"{PROFILES}\ProfileGuid\{guid}")}
        if values.get("SidString") == sid:
            delete_key_tree(rf"{PROFILES}\ProfileGuid\{guid}")
            removed.append(f"ProfileGuid\\{guid}")
    return removed


def account_picture_cleanup(name: str) -> str | None:
    path = os.path.join(
        os.environ.get("PROGRAMDATA", r"C:\ProgramData"),
        "Microsoft",
        "User Account Pictures",
        f"{name}.dat",
    )
    if os.path.lexists(path):
        remove_windows_tree(path)
        return path
    return None


def lockscreen() -> str:
    return os.path.join(
        os.environ.get("PROGRAMDATA", r"C:\ProgramData"),
        r"Microsoft\Windows\SystemData\S-1-5-18\ReadOnly",
    )


# --- Windows: services --------------------------------------------------------------------


@contextlib.contextmanager
def service_handle(name: str, access: int = 0xF01FF) -> Iterator[Any]:
    api = win()
    manager = opened(api.advapi.OpenSCManagerW(None, None, 0xF003F))
    try:
        service = api.advapi.OpenServiceW(manager, name, access)
        try:
            yield service or None
        finally:
            if service:
                api.advapi.CloseServiceHandle(service)
    finally:
        api.advapi.CloseServiceHandle(manager)


def service_state(name: str) -> int | None:
    """A service's state (1 stopped, 4 running ...); None where it does not exist."""
    with service_handle(name, 0x4) as service:  # QUERY_STATUS
        if service is None:
            return None
        status_now = SERVICE_STATUS()
        check(win().advapi.QueryServiceStatus(service, ctypes.byref(status_now)))
        return int(status_now.state)


def stop_service(name: str, timeout_sec: float = 30) -> bool:
    """Stop a running service and wait for it; whether it was running."""
    with service_handle(name, 0x20 | 0x4) as service:  # STOP | QUERY_STATUS
        if service is None or service_state(name) in (None, 1):
            return False
        status_now = SERVICE_STATUS()
        win().advapi.ControlService(service, 0x1, ctypes.byref(status_now))
    deadline = time.monotonic() + timeout_sec
    while service_state(name) not in (None, 1) and time.monotonic() < deadline:
        time.sleep(0.25)
    return True


def install_service() -> None:
    """The launcher: this program's ``service`` mode, LocalSystem, started on demand."""
    api = win()
    python = Path(sys.executable).resolve()
    command = subprocess.list2cmdline(
        [str(python), "-I", "-S", str(ROOT / "stationctl.py"), "service"]
    )
    manager = opened(api.advapi.OpenSCManagerW(None, None, 0xF003F))
    try:
        service = opened(
            api.advapi.CreateServiceW(
                manager,
                SERVICE,
                f"Orbit Station launcher {ROOT.name}",
                0xF01FF,
                0x10,
                0x3,
                0x1,  # OWN_PROCESS, DEMAND_START, ERROR_NORMAL
                command,
                None,
                None,
                None,
                None,
                None,
            )
        )  # LocalSystem
        api.advapi.CloseServiceHandle(service)
    finally:
        api.advapi.CloseServiceHandle(manager)


def start_service(version: str) -> None:
    """Start a version's launcher unless it runs, and wait for its pipe."""
    name, pipe = launcher(version)
    if service_state(name) != 4:
        with service_handle(name, 0x10) as service:  # START
            if service is None:
                raise Refused(f"the service {name} is not installed")
            started = win().advapi.StartServiceW(service, 0, None)
            if not started and ctypes.get_last_error() != 1056:  # ALREADY_RUNNING
                raise ctypes.WinError(ctypes.get_last_error())
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if os.path.exists(pipe):
            return
        time.sleep(0.2)
    raise Refused(f"the service {name} did not open {pipe}")


def delete_service(version: str) -> list[str]:
    done = []
    name, _ = launcher(version)
    if stop_service(name):
        done.append(f"stopped {name}")
    with service_handle(name) as service:
        if service is not None and win().advapi.DeleteService(service):
            done.append(f"deleted service {name}")
    deadline = time.monotonic() + 30
    while service_state(name) is not None and time.monotonic() < deadline:
        time.sleep(0.25)
    return done


def call(request: dict[str, Any], *, version: str, start: bool = True) -> dict[str, Any]:
    """One request to a version's launcher, over its pipe; its answer, or ``Refused``."""
    name, pipe = launcher(version)
    if start:
        start_service(version)
    deadline = time.monotonic() + 30
    while True:
        try:
            stream = open(pipe, "r+b", buffering=0)  # noqa: SIM115 - closed below
            break
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.2)
    with stream:
        stream.write(json.dumps(request).encode() + b"\n")
        data = b""
        while not data.endswith(b"\n"):
            chunk = stream.read(65536)
            if not chunk:
                break
            data += chunk
    answer = json.loads(data or b"{}")
    if not answer.get("ok"):
        raise Refused(f"{name} {request.get('op')}: {answer.get('error', 'no answer')}")
    return dict(answer)


# --- Windows: the launcher service ---------------------------------------------------------


class Started:
    """A Lane's guestd and Cua Driver, each in a job of its own, as the launcher holds them."""

    def __init__(self) -> None:
        self.session = -1
        self.guestd_job: Job | None = None
        self.driver_job: Job | None = None
        self.guestd: tuple[Any, int] | None = None
        self.driver: tuple[Any, int] | None = None

    def running(self) -> bool:
        return all(each is not None and alive(each[0]) for each in (self.guestd, self.driver))

    def stop(self) -> None:
        for job in (self.guestd_job, self.driver_job):
            if job is not None:
                job.close()
        for started in (self.guestd, self.driver):
            if started is not None:
                win().kernel.CloseHandle(started[0])
        self.guestd = self.driver = self.guestd_job = self.driver_job = None


class Launcher:
    """The service: starts each Lane's guestd as SYSTEM in the Lane's session (SYSTEM's token
    moved there) and its Cua Driver as the Lane, each in a job; ends them; deletes what the
    Lane stored as itself; and notes which processes ran in each signed-in session, so that
    a teardown knows which of Windows' per-process records are a Lane's."""

    def __init__(self) -> None:
        self.lanes: dict[str, Started] = {}
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        #: account's SID -> process id -> [first seen, last seen]
        self.seen: dict[str, dict[str, list[float]]] = {}

    def sample(self) -> None:
        """Note every process of an account by its SID, ten times a second: a process Windows
        starts and ends within a sign-in's first second, such as its sign-in broker, went
        unnoted when processes were noted by their session's account, and in one Lane of a
        dozen when noted twice a second (measured). One enumeration takes about a
        millisecond."""
        while not self.stopping.wait(0.1):
            try:
                now = time.time()
                for each in processes():
                    if each["sid"].startswith("S-1-5-21-"):
                        times = self.seen.setdefault(each["sid"], {}).setdefault(
                            str(each["pid"]), [now, now]
                        )
                        times[1] = now
            except Exception:
                log(traceback.format_exc())

    def handle(self, request: dict[str, Any]) -> dict[str, Any]:
        method = getattr(self, f"op_{request.get('op')}", None)
        if method is None:
            return {"ok": False, "error": f"unknown op {request.get('op')!r}"}
        try:
            return {"ok": True, **(method(request) or {})}
        except Exception as error:
            log(f"{request.get('op')} failed: {traceback.format_exc()}")
            return {"ok": False, "error": f"{type(error).__name__}: {error}"}

    def op_ping(self, request: dict[str, Any]) -> dict[str, Any]:
        return {"pid": os.getpid(), "lanes": sorted(self.lanes)}

    def op_start(self, request: dict[str, Any]) -> dict[str, Any]:
        """Start the Lane's guestd and Driver in its session, unless they run there."""
        lane_id, user, pipe = request["id"], request["user"], request["pipe"]
        session = session_of(user)
        if session is None:
            raise RuntimeError(f"{user} has no active session")
        with self.lock:
            started = self.lanes.get(lane_id)
            if started is not None and started.running() and started.session == session:
                return {"session": session, "started": False}
            if started is not None:
                started.stop()
            started = self.lanes[lane_id] = Started()
        started.session = session
        own = request["dir"]
        token = user_token(session)
        try:
            # Git for Windows on the Lane's own search path, as its installer puts it on the
            # machine's, before its environment is read for anything the Lane runs.
            add_to_path(request["sid"], str(ROOT / "git" / "cmd"))
            profile = environment_of(token).get("USERPROFILE", "")
            write_as(token, os.path.join(profile, *ACCOUNT_PIPE.split("/")), pipe + "\n")
            started.guestd_job = Job(request.get("memory_mb"), request.get("cpu_percent"))
            started.driver_job = Job()
            system = own_token()
            try:
                moved = D(session)
                check(win().advapi.SetTokenInformation(system, 12, ctypes.byref(moved), 4))
                env = {**environment_of(system), **request["env"], "ORBIT_AGENT_HOME": profile}
                # The framework's Python after the machine's own, as the Python that
                # verification falls back on, which a Task's script names by name.
                path = next((name for name in env if name.casefold() == "path"), "Path")
                env[path] = env.get(path, "").rstrip(";") + ";" + str(ROOT / "python")
                started.guestd = start_process(
                    system,
                    request["command"],
                    env,
                    os.path.join(own, "guestd.log"),
                    started.guestd_job,
                    # Where the agent's commands start unless asked otherwise: its own home.
                    profile or str(ROOT),
                )
            finally:
                win().kernel.CloseHandle(system)
            driver_env = {**environment_of(token), "CUA_TELEMETRY_ENABLED": "false"}
            driver = subprocess.list2cmdline([
                str(ROOT / "cua-driver" / "cua-driver.exe"), "serve", "--socket", pipe,
                "--permission-mode", "unrestricted", "--dangerously-bypass-approvals",
            ])  # fmt: skip
            started.driver = start_process(
                token,
                driver,
                driver_env,
                os.path.join(own, "cua-driver.log"),
                started.driver_job,
                profile or str(ROOT),
            )
        except BaseException:
            started.stop()
            raise
        finally:
            win().kernel.CloseHandle(token)
        # Programs the agent starts from its desktop are the shell's children: with the shell
        # in the job, they are held to the Lane's memory and CPUs too.
        shells = [
            each["pid"]
            for each in processes(sid=request["sid"], session=session)
            if each["name"].casefold() == "explorer.exe"
        ]
        for pid in shells:
            with contextlib.suppress(OSError):
                started.guestd_job.assign(pid)
        return {
            "session": session,
            "profile": profile,
            "started": True,
            "guestd": started.guestd[1],
            "driver": started.driver[1],
            "shells": shells,
        }

    def op_stop(self, request: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            started = self.lanes.pop(request["id"], None)
        if started is None:
            return {"stopped": False}
        started.stop()
        return {"stopped": True}

    def op_job(self, request: dict[str, Any]) -> dict[str, Any]:
        started = self.lanes.get(request["id"])
        if started is None or started.guestd_job is None:
            raise RuntimeError(f"Lane {request['id']} has not started")
        return {"session": started.session, **started.guestd_job.limits()}

    def op_purge(self, request: dict[str, Any]) -> dict[str, Any]:
        """Delete, as the Lane, every credential it stored, while its session holds them."""
        session = session_of(request["user"], active=False)
        if session is None:
            return {"deleted": []}
        token = user_token(session)
        api = win()
        try:
            check(api.advapi.ImpersonateLoggedOnUser(token))
            try:
                count, table = D(), P()
                if not api.advapi.CredEnumerateW(None, 0, ctypes.byref(count), ctypes.byref(table)):
                    if ctypes.get_last_error() == 1168:  # NOT_FOUND
                        return {"deleted": []}
                    raise ctypes.WinError(ctypes.get_last_error())
                try:
                    pointers = ctypes.cast(table, ctypes.POINTER(ctypes.POINTER(CREDENTIAL)))
                    found = [
                        (pointers[index].contents.target, pointers[index].contents.type)
                        for index in range(count.value)
                    ]
                finally:
                    api.advapi.CredFree(table)
                return {
                    "deleted": [
                        target for target, kind in found if api.advapi.CredDeleteW(target, kind, 0)
                    ]
                }
            finally:
                api.advapi.RevertToSelf()
        finally:
            api.kernel.CloseHandle(token)

    def op_seen(self, request: dict[str, Any]) -> dict[str, Any]:
        return {"seen": self.seen.pop(request["sid"], {})}

    def op_shutdown(self, request: dict[str, Any]) -> dict[str, Any]:
        for lane_id in list(self.lanes):
            self.op_stop({"id": lane_id})

        def later() -> None:
            time.sleep(0.5)  # the answer goes out first
            self.stopping.set()
            with contextlib.suppress(OSError), open(PIPE, "r+b", buffering=0) as stream:
                stream.write(b'{"op":"ping"}\n')
                stream.read(1)

        threading.Thread(target=later, daemon=True).start()
        return {"stopping": True}


def add_to_path(sid: str, directory: str) -> None:
    """Add ``directory`` to the end of the signed-in account's own ``Path``, which Windows
    puts after the machine's in the account's environment."""
    with winreg.OpenKey(
        winreg.HKEY_USERS, f"{sid}\\Environment", 0, winreg.KEY_READ | winreg.KEY_SET_VALUE
    ) as key:
        try:
            current, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            current, kind = "", winreg.REG_EXPAND_SZ
        entries = [each for each in str(current).split(";") if each]
        if directory.casefold() not in (each.casefold() for each in entries):
            winreg.SetValueEx(key, "Path", 0, kind, ";".join([*entries, directory]))


def write_as(token: Any, path: str, text: str) -> None:
    """Write ``text`` to ``path`` as the account of ``token``, with its rights alone, so the
    file is its own and nothing it could not write itself is written."""
    api = win()
    check(api.advapi.ImpersonateLoggedOnUser(token))
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as stream:
            stream.write(text)
    finally:
        api.advapi.RevertToSelf()


def log(message: str) -> None:
    with contextlib.suppress(OSError), open(STATE / "service.log", "a", encoding="utf-8") as stream:
        stream.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {message}\n")


def serve(launcher: Launcher) -> None:
    """Answer the pipe's requests, one connection a thread, until the launcher stops."""
    api = win()
    threading.Thread(target=launcher.sample, daemon=True).start()
    sd = descriptor(PIPE_SDDL)
    attributes = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), sd, False)
    first = True
    while not launcher.stopping.is_set():
        mode = 0x3 | (0x00080000 if first else 0)  # DUPLEX | FIRST_PIPE_INSTANCE
        handle = opened(
            api.kernel.CreateNamedPipeW(
                PIPE, mode, 0x8, 255, 65536, 65536, 0, ctypes.byref(attributes)
            )
        )  # REJECT_REMOTE
        first = False
        if not api.kernel.ConnectNamedPipe(handle, None) and ctypes.get_last_error() != 535:
            api.kernel.CloseHandle(handle)
            continue
        threading.Thread(target=answer, args=(launcher, handle), daemon=True).start()
    api.kernel.LocalFree(sd)


def answer(launcher: Launcher, handle: Any) -> None:
    api = win()
    try:
        data, chunk, got = b"", ctypes.create_string_buffer(65536), D()
        while not data.endswith(b"\n"):
            if (
                not api.kernel.ReadFile(handle, chunk, 65536, ctypes.byref(got), None)
                or not got.value
            ):
                break
            data += chunk.raw[: got.value]
        try:
            request = json.loads(data or b"{}")
        except ValueError:
            request = {}
        reply = memoryview(json.dumps(launcher.handle(request)).encode() + b"\n")
        while reply:
            done = D()
            check(
                api.kernel.WriteFile(
                    handle, bytes(reply[:65536]), min(len(reply), 65536), ctypes.byref(done), None
                )
            )
            reply = reply[done.value :]
        api.kernel.FlushFileBuffers(handle)
    except Exception:
        log(traceback.format_exc())
    finally:
        api.kernel.DisconnectNamedPipe(handle)
        api.kernel.CloseHandle(handle)


def run_service() -> int:
    """This program as the launcher service, under the service control manager."""
    api = win()
    launcher = Launcher()
    status_handle = H()

    def report(state: int) -> None:
        accepted = 0x1 | 0x4 if state == 4 else 0  # STOP | SHUTDOWN while running
        api.advapi.SetServiceStatus(
            status_handle, ctypes.byref(SERVICE_STATUS(0x10, state, accepted, 0, 0, 0, 0))
        )

    @HANDLER
    def control(code: int, event: int, data: Any, context: Any) -> int:
        if code in (0x1, 0x5):  # STOP, SHUTDOWN
            report(3)
            launcher.op_shutdown({})
        return 0

    @SERVICE_MAIN
    def service_main(argc: int, argv: Any) -> None:
        status_handle.value = api.advapi.RegisterServiceCtrlHandlerExW(SERVICE, control, None)
        report(4)
        enable_privileges()
        log("service started")
        try:
            serve(launcher)
        except Exception:
            log(traceback.format_exc())
        report(1)

    table = (SERVICE_TABLE_ENTRY * 2)(
        SERVICE_TABLE_ENTRY(SERVICE, service_main), SERVICE_TABLE_ENTRY(None, SERVICE_MAIN())
    )
    check(api.advapi.StartServiceCtrlDispatcherW(table))
    return 0


# --- Windows: what the administrator does -------------------------------------------------

#: Where an account whose desktop is one of several on a machine names its own Cua Driver's
#: pipe, below its profile (guestd's ``gui.ACCOUNT_PIPE``): pipe names are the machine's.
ACCOUNT_PIPE = ".orbit/run/cua-driver.pipe"
#: What Windows' own tools tell about a Lane that this program has no interface for, run by
#: PowerShell as the administrator, one kind at a time. It prints what it found and removed.
CLEANUP_PS1 = r"""param(
  [Parameter(Mandatory)][string]$Account, [Parameter(Mandatory)][string]$Sid,
  [Parameter(Mandatory)][ValidateSet('tasks', 'firewall', 'appx', 'pnp', 'pnp-list')]
  [string]$What, [string]$Sessions = '', [string]$Record = '')
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
if ($Account -notmatch '^[A-Za-z0-9_-]{1,20}$' -or $Sid -notmatch '^S-1-5-21-[0-9-]+$') {
  throw 'bad account or SID'
}
switch ($What) {
  'tasks' {
    # Tasks that run as the account, or that it registered.
    $mine = @(Get-ScheduledTask | Where-Object {
      $user = [string]$_.Principal.UserId
      $author = ([string]$_.Author).Split('\')[-1]
      $user -eq $Sid -or $user.Split('\')[-1] -eq $Account -or $author -eq $Account })
    foreach ($t in $mine) {
      "task $($t.TaskPath)$($t.TaskName)"
      Unregister-ScheduledTask -InputObject $t -Confirm:$false
    }
  }
  'firewall' {
    $mine = @(Get-NetFirewallRule | Where-Object { $_.Owner -eq $Sid })
    foreach ($r in $mine) { "rule $($r.Name)" }
    if ($mine.Count) { $mine | Remove-NetFirewallRule }
  }
  'pnp-list' {
    # Every device instance Windows knows of, present or not: recorded before the first Lane.
    Get-PnpDevice | ForEach-Object InstanceId | Sort-Object
  }
  'pnp' {
    # The devices Remote Desktop made for the given sessions ('all': any), now they are gone:
    # keyboard, mouse, indirect display adapter and its monitor, and the adapter's video
    # key. Never one the record had.
    $state = Get-Content -Raw $Record | ConvertFrom-Json
    $known = @{}
    $state.pnp | ForEach-Object { $known[$_.ToUpperInvariant()] = 1 }
    $ids = if ($Sessions -eq 'all') { '\d+' } else {
      '(' + (($Sessions -split ',' | ForEach-Object { [int]$_ }) -join '|') + ')' }
    $gone = @(Get-PnpDevice | Where-Object {
      -not $_.Present -and -not $known[$_.InstanceId.ToUpperInvariant()] })
    $display = "^SWD\\REMOTEDISPLAYENUM\\RDPIDD_INDIRECTDISPLAY&SESSIONID_0*$ids$"
    $adapters = @($gone | Where-Object { $_.InstanceId -match $display })
    $terminal = "^TERMINPUT_BUS\\UMB\\.*&SESSION$ids(KEYBOARD|MOUSE)\d+$"
    $inputs = @($gone | Where-Object { $_.InstanceId -match $terminal })
    $adapterIds = @($adapters | ForEach-Object { $_.InstanceId.ToUpperInvariant() })
    $monitors = @($gone | Where-Object { $_.InstanceId -like 'DISPLAY\DEFAULT_MONITOR\*' } |
      Where-Object {
        $parent = [string](Get-PnpDeviceProperty -InstanceId $_.InstanceId `
          -KeyName DEVPKEY_Device_Parent -ErrorAction SilentlyContinue).Data
        $parent -and ($adapterIds -contains $parent.ToUpperInvariant() -or
          ($Sessions -eq 'all' -and $parent -match 'RDPIDD_INDIRECTDISPLAY')) })
    $video = @($state.video | ForEach-Object { $_.ToUpperInvariant() })
    $enum = 'HKLM:\SYSTEM\CurrentControlSet\Enum'
    $videoIds = @($adapters | ForEach-Object {
      $parameters = "$enum\$($_.InstanceId)\Device Parameters"
      (Get-ItemProperty $parameters -ErrorAction SilentlyContinue).VideoID } |
      Where-Object { $_ })
    foreach ($d in @($monitors) + @($inputs) + @($adapters)) {
      $said = & pnputil.exe /remove-device "$($d.InstanceId)" 2>&1 | Out-String
      $lines = $said -split "`r?`n" | Where-Object { $_ -match 'removed|fail|error' }
      "device $($d.InstanceId): $($lines -join ' ')"
    }
    foreach ($v in $videoIds) {
      $key = "HKLM:\SYSTEM\CurrentControlSet\Control\Video\$v"
      if (($video -notcontains $v.ToUpperInvariant()) -and (Test-Path $key)) {
        Remove-Item -Recurse -Force $key
        "video key $v"
      }
    }
  }
  'appx' {
    $mine = @(Get-AppxPackage -AllUsers | Where-Object {
      $_.PackageUserInformation | Where-Object { $_.UserSecurityId.Sid -eq $Sid } })
    # The deployment service's own cache of the account, which it clears itself.
    if ($mine.Count) { "Windows still lists $($mine.Count) app packages as installed for it" }
  }
}
"""


def powershell(
    what: str, account: str = "none", sid: str = "S-1-5-21-0-0-0-0", sessions_named: str = ""
) -> tuple[int, str]:
    """``CLEANUP_PS1``'s ``what`` for ``account``, as a script file and never an encoded
    command line: its exit status and what it printed."""
    script = STATE / "cleanup.ps1"
    if not script.exists():
        script.write_text(CLEANUP_PS1, encoding="utf-8")
    argv = [
        os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "WindowsPowerShell",
                     "v1.0", "powershell.exe"),
        "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script),
        "-Account", account, "-Sid", sid, "-What", what, "-Record", str(STATE / "windows.json"),
    ]  # fmt: skip
    if sessions_named:
        argv += ["-Sessions", sessions_named]
    done = subprocess.run(
        argv, capture_output=True, text=True, errors="replace", timeout=600, check=False
    )
    return done.returncode, (done.stdout + done.stderr).strip()


def memory_status() -> Any:
    status_now = MEMORYSTATUSEX()
    status_now.length = ctypes.sizeof(MEMORYSTATUSEX)
    check(win().kernel.GlobalMemoryStatusEx(ctypes.byref(status_now)))
    return status_now


def machine_windows() -> tuple[int, int]:
    return int(os.cpu_count() or 1), int(memory_status().total_physical >> 20)


def available_mb_windows() -> int:
    """Physical memory free for a program now: free, zeroed and standby pages, which the
    file cache's are among."""
    return int(memory_status().available_physical >> 20)


def process_memory() -> dict[int, tuple[int, int]]:
    """Each process's private working set, its physical memory that no other process shares,
    and its private commit, in bytes, from one
    ``NtQuerySystemInformation(SystemProcessInformation)``."""
    size = 1 << 20
    while True:
        buffer = ctypes.create_string_buffer(size)
        needed = D()
        status_code = win().ntdll.NtQuerySystemInformation(5, buffer, size, ctypes.byref(needed))
        if status_code & 0xFFFFFFFF != 0xC0000004:  # INFO_LENGTH_MISMATCH: larger, again
            break
        size = max(size * 2, needed.value + (1 << 16))
    if status_code:
        raise OSError(f"NtQuerySystemInformation: {status_code & 0xFFFFFFFF:#x}")
    found, offset, raw = {}, 0, buffer.raw
    while True:
        (following,) = struct.unpack_from("<I", raw, offset)
        (private,) = struct.unpack_from("<q", raw, offset + 0x08)  # WorkingSetPrivateSize
        (pid,) = struct.unpack_from("<Q", raw, offset + 0x50)  # UniqueProcessId
        (commit,) = struct.unpack_from("<Q", raw, offset + 0xB8)  # PagefileUsage
        found[int(pid)] = (max(0, int(private)), int(commit))
        if not following:
            return found
        offset += following


def lane_usage_mb_windows(record: dict[str, Any], *, committed: bool = False) -> int:
    """What a Windows Lane's processes hold, in MiB: of every process of its account and in
    its sessions, among them its desktop's window manager and session processes, which run
    as other accounts, the physical memory none shares, or with ``committed`` their private
    commit, which the Lane's job limits."""
    name = record["user"].casefold()
    own = {each["id"] for each in sessions() if each["user"].casefold() == name}
    sid = record.get("sid") or ""
    pids = {
        each["pid"]
        for each in processes()
        if (sid and each["sid"] == sid) or (own and each["session"] in own)
    }
    memory = process_memory()
    held = sum(memory.get(pid, (0, 0))[1 if committed else 0] for pid in pids)
    return -(-held >> 20)


def record_windows() -> None:
    """What Lanes change outside their accounts, as the machine's owner left it, which the
    sweep puts back: LogonUI's last account, the per-session keys and devices Remote Desktop
    makes, the start types and states of the services a sign-in changes and the lock screen's
    cached files. Taken at the first install and again whenever a Run begins with no Lane on
    the machine. What the install itself changes, the engine's directories and Remote
    Desktop, which only the uninstall puts back, stays as the first record found it."""
    code, said = powershell("pnp-list")
    if code:
        raise Refused(f"could not list the machine's devices: {said[-500:]}")
    first = recorded()
    state = {
        "logonui": {
            name: [data, kind]
            for name, data, kind in _key_values(LOGONUI)
            if name in LOGONUI_VALUES
        },
        "bam": _key_names(BAM),
        "volatile": _key_names(VOLATILE),
        "video": _key_names(VIDEO),
        "last_delete": {each: _last_delete(each) for each in DEVICE_CLASSES},
        "services": {name: _start_type(name) for name in RESTORED_SERVICES},
        "running": [name for name in STOPPED_AT_END if service_state(name) == 4],
        "lockscreen": _tree_files(lockscreen()),
        "pnp": [line for line in said.splitlines() if line.strip()],
        "session_values": session_values(),
        "identity_caches": {key: _key_names(key) for key in IDENTITY_CACHES},
        "absent": first.get("absent", [path for path in ENGINE_DIRS if not os.path.lexists(path)]),
        "remote_desktop": first.get("remote_desktop") or remote_desktop_now(),
    }
    write_json(STATE / "windows.json", state)


def remote_desktop_now() -> dict[str, Any]:
    """Whether Remote Desktop accepts connections, and which of its services run."""
    values = {name: data for name, data, _ in _key_values(TERMINAL_SERVER)}
    return {
        "deny": values.get("fDenyTSConnections"),
        "running": [name for name in REMOTE_DESKTOP_SERVICES if service_state(name) == 4],
    }


def sweep_windows() -> list[str]:
    """Put back what the Lanes since the record changed outside their accounts, once none is
    left, and remove what Windows wrote of torn-down Lanes after they were gone."""
    state, done = recorded(), []
    if not state:
        return done
    if changed := restore_logonui():
        done.append(f"restored LogonUI's {changed}")
    for name, want in (state.get("services") or {}).items():
        have = _start_type(name)
        if want and have != want:
            mode = {2: "delayed-auto" if want[1] else "auto", 3: "demand", 4: "disabled"}
            if want[0] in mode:
                run(_SC, "config", name, "start=", mode[want[0]])
                done.append(f"restored {name}'s start type")
    known = set(state.get("lockscreen") or [])
    for relative in _tree_files(lockscreen()):
        path = os.path.join(lockscreen(), relative)
        if relative not in known and os.path.lexists(path):
            remove_windows_tree(path)
            done.append(f"removed {path}")
    _, said = powershell("pnp", sessions_named="all")
    done.extend(f"session devices: {line}" for line in said.splitlines() if line.strip())
    done.extend(
        f"restored LastDeleteDate of {each}"
        for each in restore_last_delete(state.get("last_delete") or {})
    )
    for name in STOPPED_AT_END:
        if name not in (state.get("running") or []) and stop_service(name):
            done.append(f"stopped {name} (a Lane's sign-in started it)")
    for key, known in (state.get("identity_caches") or {}).items():
        for child in _key_names(key):
            if child not in known and delete_key_tree(key + "\\" + child):
                done.append(f"removed {key}\\{child}")
    done.extend(f"removed {key}" for key in session_registry_sweep(state))
    done.extend(restore_session_values(state.get("session_values") or {}))
    done.extend(sweep_torn_down(time.time() - LATE_WRITES_SEC))
    return done


def sweep_torn_down(before: float) -> list[str]:
    """Remove again what Windows keeps by SID of each torn-down Lane, which it writes for a
    while after the account is gone; a Lane torn down before ``before`` is done with."""
    path = STATE / "torn-down.json"
    torn = read_json(path) if path.exists() else []
    done, recent = [], []
    for name, sid, *when in torn:
        found = registry_residue(sid)
        done.extend(
            f"removed {key} (left by {name} after its teardown)" for key in found["removed"]
        )
        if when and when[0] >= before:
            recent.append([name, sid, *when])
    write_json(path, recent)
    return done


def install_windows(first: bool) -> None:
    """This version: its own directories, Git, and the launcher service; at the machine's
    first install, the record taken before anything of the framework changes the machine."""
    make_private(str(STATION))
    for directory in (STATE, LANES, RUNS, QUEUE, LANE_DIRS, ROOT, ROOT / "guestd"):
        make_private(str(directory))
    for name in SHARED_DIRS:
        make_private(str(ROOT / name), SHARED_SDDL)
    install_git()
    if first:
        record_machine()
    if service_state(SERVICE) is not None:
        delete_service(ROOT.name)  # of an install of this version that stopped
    install_service()
    start_service(ROOT.name)


def install_git() -> None:
    """Git for Windows, from the self-extracting archive the framework brings
    (``git.7z.exe``), into this version's ``git``, whose access list its files inherit."""
    archive = ROOT / "git.7z.exe"
    if not archive.exists():
        return
    done = subprocess.run(
        [str(archive), f"-o{ROOT / 'git'}", "-y"], capture_output=True, timeout=1800, check=False
    )
    if done.returncode or not (ROOT / "git" / "bin" / "bash.exe").is_file():
        raise Refused(f"could not unpack Git for Windows: exit {done.returncode}")
    archive.unlink()


def begin_windows() -> list[str]:
    """What a Run on this version needs of the machine beside its files: Remote Desktop on,
    and the engine's paths linked to this version."""
    return [*enable_remote_desktop(), *link_paths_windows()]


def link_paths_windows() -> list[str]:
    """The paths the engine names on every Windows Sandbox (``LINKED_DIRS``) as junctions to
    this version's, made or turned to it."""
    done = []
    for name in LINKED_DIRS:
        path, target = STATION / name, ROOT / name
        if os.path.lexists(path):
            if os.path.realpath(path).casefold() == str(target).casefold():
                continue
            remove_windows_tree(str(path))
        _winapi.CreateJunction(str(target), str(path))
        done.append(f"linked {path} to version {ROOT.name}")
    return done


def enable_remote_desktop() -> list[str]:
    """Turn Remote Desktop on where it is off, which it stays with the framework, and block
    its port from the network, so nothing but the Lanes' SSH sessions reaches it."""
    done = []
    if (recorded().get("remote_desktop") or {}).get("deny", 0) != 0:
        for rule, protocol in zip(REMOTE_DESKTOP_RULES, ("TCP", "UDP"), strict=True):
            if run(_NETSH, "advfirewall", "firewall", "show", "rule", f"name={rule}").returncode:
                run(
                    _NETSH, "advfirewall", "firewall", "add", "rule", f"name={rule}", "dir=in",
                    "action=block", f"protocol={protocol}", f"localport={REMOTE_DESKTOP_PORT}",
                    check=True,
                )  # fmt: skip
                done.append(f"blocked Remote Desktop's {protocol} port from the network")
    values = {name: data for name, data, _ in _key_values(TERMINAL_SERVER)}
    if values.get("fDenyTSConnections") != 0:
        _set_value(TERMINAL_SERVER, "fDenyTSConnections", winreg.REG_DWORD, 0)
        done.append("turned Remote Desktop on")
    if service_state("TermService") != 4:
        run(_SC, "start", "TermService")
        done.append("started Remote Desktop Services")
    deadline = time.monotonic() + 60
    while not listening(REMOTE_DESKTOP_PORT):
        if time.monotonic() > deadline:
            raise Refused(
                "Remote Desktop is on but accepts no connections, as Windows does until it "
                "restarts where Remote Desktop was off since it started: restart the machine "
                "once, then run again"
            )
        time.sleep(1)
    return done


def listening(port: int) -> bool:
    """Whether a program accepts connections at ``port`` of the machine's loopback, as the
    Lanes' SSH sessions reach it."""
    with socket.socket() as probe:
        probe.settimeout(2)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def restore_remote_desktop() -> list[str]:
    """Remote Desktop as the first record found it."""
    done, wanted = [], recorded().get("remote_desktop") or {}
    deny = wanted.get("deny")
    values = {name: data for name, data, _ in _key_values(TERMINAL_SERVER)}
    if values.get("fDenyTSConnections") != deny and wanted:
        if deny is None:
            _delete_value(TERMINAL_SERVER, "fDenyTSConnections")
        else:
            _set_value(TERMINAL_SERVER, "fDenyTSConnections", winreg.REG_DWORD, deny)
        done.append("put Remote Desktop back as it was")
    for rule in REMOTE_DESKTOP_RULES:
        if not run(_NETSH, "advfirewall", "firewall", "delete", "rule", f"name={rule}").returncode:
            done.append(f"removed firewall rule {rule}")
    for name in REMOTE_DESKTOP_SERVICES:
        if name not in (wanted.get("running") or []) and stop_service(name):
            done.append(f"stopped {name}")
    return done


def remove_version_windows(directory: Path) -> None:
    """A version no Run and no Lane uses: its launcher, whatever still runs from it, and its
    directory."""
    if _VERSION.fullmatch(directory.name):
        delete_service(directory.name)
    end_programs_of(directory)
    remove_windows_tree(str(directory))


def end_programs_of(directory: Path) -> None:
    """End every process whose program is below ``directory``, but this one."""
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        left = [
            each
            for each in processes()
            if image_of(each["pid"]).casefold().startswith(str(directory).casefold() + "\\")
            and each["pid"] != os.getpid()
        ]
        if not left:
            return
        for each in left:
            kill(each["pid"])
        time.sleep(0.5)


def uninstall_windows() -> list[str]:
    """Every version's launcher goes, then the sweep and what the first record says of the
    install's own changes are put back. The machine's directory goes last, once nothing runs
    from it: all of it but this program's own Python now, the rest by the caller
    (``uninstalled``)."""
    done: list[str] = []
    for version in versions():
        done.extend(delete_service(version))
    for version in versions():
        end_programs_of(STATION / version)
    done.extend(sweep_windows())
    done.extend(sweep_torn_down(float("inf")))
    done.extend(restore_remote_desktop())
    for path in recorded().get("absent") or []:
        if os.path.lexists(path):
            remove_windows_tree(path)
            done.append(f"removed {path}")
    for entry in sorted(STATION.iterdir()):
        if entry != ROOT:
            remove_windows_tree(str(entry))
    for entry in sorted(ROOT.iterdir()):
        if entry.name != "python":
            remove_windows_tree(str(entry))
    (STATION / "uninstalled").write_text("")
    done.append(f"left {STATION} for its removal once stationctl has ended")
    return done


def gateway_address_windows(number: int) -> str:
    return f"127.79.{number // 254}.{number % 254 + 1}"


def free_port(address: str) -> int:
    """A port that nothing listens on at ``address``, from the dynamic range."""
    for _ in range(100):
        port = secrets.randbelow(16000) + 49152
        with socket.socket() as probe:
            try:
                probe.bind((address, port))
            except OSError:
                continue
        return port
    raise Refused(f"no port is free at {address}")


def password() -> str:
    """A fresh password Windows' complexity rules accept, never shown on a command line."""
    alphabet = "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789-_.~+"
    while True:
        chosen = "".join(secrets.choice(alphabet) for _ in range(28))
        if (
            any(c.islower() for c in chosen)
            and any(c.isupper() for c in chosen)
            and any(c.isdigit() for c in chosen)
            and any(c in "-_.~+" for c in chosen)
        ):
            return chosen


def create_windows(lane_id: str, present: list[dict[str, Any]]) -> dict[str, Any]:
    """The account, under the machine lock: a standard user that may sign in over Remote
    Desktop, with a fresh password only the framework and the Host's client hold, and its
    own loopback address and guestd port."""
    api = win()
    name = f"orbit_{lane_id}"
    secret = password()
    info = USER_INFO_1(name, secret, 0, 1, None, "Orbit Lane", 0x1 | 0x10000 | 0x40, None)
    # SCRIPT | DONT_EXPIRE_PASSWD | PASSWD_CANT_CHANGE, as a standard user (USER_PRIV_USER)
    error = api.netapi.NetUserAdd(None, 1, ctypes.byref(info), None)
    if error:
        raise Refused(f"could not create the account {name}: NET error {error}")
    sid = sid_of(name)
    member = P()
    check(api.advapi.ConvertStringSidToSidW(sid, ctypes.byref(member)))
    try:
        members = (P * 1)(member)
        error = api.netapi.NetLocalGroupAddMembers(
            None, name_of(REMOTE_DESKTOP_USERS), 0, members, 1
        )
    finally:
        api.kernel.LocalFree(member)
    if error:
        api.netapi.NetUserDel(None, name)
        raise Refused(f"could not let {name} sign in over Remote Desktop: NET error {error}")
    numbers = [int(each) for each in (STATE / "lane-numbers").read_text().split()]
    number = max([0, *numbers]) + 1
    with open(STATE / "lane-numbers", "a") as handle:
        handle.write(f"{number}\n")
    address = gateway_address_windows(number)
    record = {
        "id": lane_id,
        "user": name,
        "sid": sid,
        "uid": -1,
        "home": "",
        "display": 0,
        "slice": "",
        "address": address,
        "port": free_port(address),
    }
    own = LANE_DIRS / lane_id
    make_private(str(own))
    for directory in ("stage", "temp", "profile", "python"):
        make_private(str(own / directory))
    write_json(own / "secret.json", {"token": secrets.token_hex(32), "password": secret})
    (own / "token").write_text(read_json(own / "secret.json")["token"], encoding="utf-8")
    return record


def free_session_windows(account: str) -> list[str]:
    """Disconnect another account's active session, as the console's, where the edition signs
    one account in at a time: a Lane's sign-in would otherwise ask, in its own session, whether
    to disconnect it, which nobody answers there."""
    options = _key_values_named(r"SYSTEM\CurrentControlSet\Control\ProductOptions")
    if options.get("ProductType") != "WinNT":
        return []
    freed = []
    for each in sessions():
        if each["state"] == 0 and each["user"] and each["user"].casefold() != account.casefold():
            win().wts.WTSDisconnectSession(None, each["id"], True)
            freed.append(each["user"])
    return freed


def _key_values_named(path: str) -> dict[str, Any]:
    return {name: data for name, data, _ in _key_values(path)}


def version_of(record: dict[str, Any]) -> str:
    """The framework version that made a Lane, whose launcher holds it."""
    return version_name(str(record.get("framework") or "")) or ROOT.name


def stage_root_windows(lane_id: str) -> str:
    return str(LANE_DIRS / lane_id / "stage")


def start_windows(lane_id: str, wait_sec: float) -> dict[str, Any]:
    """Free the machine's one session where its edition has one, say so, and once the Host's
    client has signed the Lane in, start its guestd and Cua Driver in its session, unless they
    run there already: guestd as SYSTEM on the Lane's own loopback address and port, with the
    Lane's token, its framework's variables naming the Lane's own directories, held with its
    desktop's shell to the Lane's memory and CPUs."""
    record = lane(lane_id)
    if record is None:
        raise Refused(f"no Lane {lane_id} on this machine")
    freed = free_session_windows(record["user"])
    # The caller signs the Lane in once it reads this, its SSH session connected already: a
    # disconnected session kept Windows 10's SSH server from answering new connections for
    # half a minute (measured).
    print(json.dumps({"waiting": "for the Lane's desktop session", "freed": freed}), flush=True)
    deadline = time.monotonic() + wait_sec
    while session_of(record["user"]) is None:
        if time.monotonic() > deadline:
            raise Refused(f"{record['user']} has no desktop session after {wait_sec:g}s")
        time.sleep(0.5)
    own, version = LANE_DIRS / lane_id, version_of(record)
    framework = STATION / version
    command = subprocess.list2cmdline([
        str(framework / "python" / "python.exe"), "-I", "-S", str(framework / "guestd" / "main.py"),
        "--tcp", f"{record['address']}:{record['port']}", "--token-file", str(own / "token"),
    ])  # fmt: skip
    pipe = rf"\\.\pipe\orbit-cua-driver-{record['user']}"
    total_cpus, _ = machine_windows()
    env = {
        "ORBIT_AGENT_USER": record["user"],
        "ORBIT_AGENT_SUDO": "0",
        "ORBIT_CUA_DRIVER": str(framework / "cua-driver" / "cua-driver.exe"),
        "ORBIT_CUA_DRIVER_SOCKET": pipe,
        # What the framework's commands in the Lane write for themselves, as SYSTEM, goes in
        # the Lane's own directories rather than SYSTEM's profile, the verifier's library
        # included.
        "USERPROFILE": str(own / "profile"),
        "APPDATA": str(own / "profile"),
        "LOCALAPPDATA": str(own / "profile"),
        "TEMP": str(own / "temp"),
        "TMP": str(own / "temp"),
        "PYTHONUSERBASE": str(own / "python"),
    }
    started = call(
        {
            "op": "start",
            "id": lane_id,
            "user": record["user"],
            "sid": record["sid"],
            "pipe": pipe,
            "dir": str(own),
            "command": command,
            "env": env,
            "memory_mb": int(record["memory_mb"]) + int(record["desktop_mb"]),
            "cpu_percent": 100.0 * int(record["cpus"]) / total_cpus,
        },
        version=version,
    )
    if started.get("profile") and started["profile"] != record.get("home"):
        with machine_lock(False):
            record.update(home=started["profile"], session=started["session"])
            write_json(LANES / f"{lane_id}.json", record)
    return {**record, "started": started.get("started")}


def teardown_windows(record: dict[str, Any]) -> list[str]:
    """Order matters, and every step exists because a Lane left something without it: its
    guestd and Driver end with their jobs; what it stored as itself goes while its session
    holds it; the account is disabled and signed out; every process of it ends; its registry
    hive unloads; then Windows' records of its processes, its scheduled tasks and firewall
    rules, the account, its profile and the profile's records, what Windows keeps by its SID
    and of its sessions, its account picture and its sessions' devices, and whatever it owns
    anywhere else. A step that fails is reported (``LEFT``) and the next one runs."""
    api = win()
    name, sid = record["user"], record.get("sid") or ""
    done: list[str] = []

    def step(what: str, action: Any, *args: Any) -> Any:
        """Run one step, noting what it did, or that it failed, and going on."""
        try:
            result = action(*args)
        except Exception as error:
            done.append(f"LEFT {what}: {type(error).__name__}: {error}")
            return None
        if result is True:
            done.append(what)
        elif result not in (None, [], {}, "", 0, False):
            done.append(f"{what}: {result}")
        return result

    version = version_of(record)
    step(
        "ended its guestd and Cua Driver",
        lambda: call({"op": "stop", "id": record["id"]}, version=version)["stopped"],
    )
    step(
        "deleted its stored credentials",
        lambda: call({"op": "purge", "user": name}, version=version)["deleted"],
    )
    disabled = ctypes.c_ulong(0x2 | 0x1)  # ACCOUNTDISABLE | SCRIPT
    api.netapi.NetUserSetInfo(None, name, 1008, ctypes.byref(disabled), None)
    signed_out = step("signed out of sessions", sign_out, name) or []
    if sid:
        step("ended its processes", end_processes, sid)
        step("its registry hive", wait_for_unload, sid)
    try:
        seen = call({"op": "seen", "sid": sid}, version=version, start=False)["seen"] if sid else {}
    except (Refused, OSError) as error:
        seen = {}
        done.append(f"LEFT Windows Error Reporting's records of its processes: {error}")
    step("removed Windows Error Reporting's records of its processes", term_reason_cleanup, seen)
    if sid:
        for kind in ("tasks", "firewall"):
            step(kind, cleaned, kind, name, sid)
    profile = profile_path(sid) if sid else None
    step(f"deleted account {name}", lambda: api.netapi.NetUserDel(None, name) == 0)
    if profile and os.path.lexists(profile):
        step(f"removed {profile}", lambda: remove_windows_tree(profile)["entries"])
    if sid:
        step("DeleteProfileW", delete_profile, sid)
        step("removed its profile's records", profile_registry_cleanup, sid)
        residue = step("removed what Windows keeps by its SID", registry_residue, sid)
        if residue and residue["firewall_rule_values"]:
            done.append(f"removed {residue['firewall_rule_values']} hidden firewall rules of it")
    step("removed its sessions' keys", session_registry_cleanup, signed_out)
    step("removed its account picture", account_picture_cleanup, name)
    if signed_out and sid:
        step("its sessions' devices", cleaned, "pnp", name, sid, ",".join(map(str, signed_out)))
    if sid:
        for root, below in shared_places(sid):
            for target in [root] if below is None else owned(root, sid, below):
                step(
                    f"removed {target}",
                    lambda target=target: remove_windows_tree(target)["entries"],
                )
        step("its app packages", cleaned, "appx", name, sid)
        torn = read_json(STATE / "torn-down.json") if (STATE / "torn-down.json").exists() else []
        write_json(STATE / "torn-down.json", [*torn, [name, sid, time.time()]])
    return done


def sign_out(name: str) -> list[int]:
    """Sign the account out of each of its sessions; their ids."""
    signed_out = []
    for each in sessions():
        if each["user"].casefold() == name.casefold():
            win().wts.WTSLogoffSession(None, each["id"], True)
            signed_out.append(int(each["id"]))
    return signed_out


def end_processes(sid: str) -> list[str]:
    """End every process of ``sid``, until none is left; those it ended."""
    deadline = time.monotonic() + 90
    killed: set[str] = set()
    while left := processes(sid=sid):
        for each in left:
            kill(each["pid"])
            killed.add(f"{each['name']}:{each['pid']}")
        if time.monotonic() > deadline:
            raise RuntimeError(f"PROCESSES REMAIN {[each['name'] for each in left]}")
        time.sleep(0.5)
    return sorted(killed)


def wait_for_unload(sid: str) -> None:
    deadline = time.monotonic() + 120
    while hive_loaded(sid):
        if time.monotonic() > deadline:
            raise RuntimeError("still loaded")
        time.sleep(0.5)


def delete_profile(sid: str) -> None:
    if not win().userenv.DeleteProfileW(sid, None, None) and ctypes.get_last_error() != 2:
        raise ctypes.WinError(ctypes.get_last_error())


def cleaned(kind: str, name: str, sid: str, sessions_named: str = "") -> str:
    code, said = powershell(kind, name, sid, sessions_named)
    if code:
        raise RuntimeError(said[-1000:])
    return said[-1000:]


# --- macOS ------------------------------------------------------------------------------------

#: The macOS programs a Lane's lifecycle runs, by full path: nothing found on ``PATH``.
_SYSTEM = "/usr/bin:/bin:/usr/sbin:/sbin"
#: Where a Mac keeps what a Lane's teardown must remove by uid: everything on the Data volume.
DATA_VOLUME = "/System/Volumes/Data"
#: Where the framework's Python is for every Sandbox, which the engine names on every Mac: on a
#: Station a link to the Python of the version the latest Run began, made where nothing is.
MACOS_FRAMEWORK_PYTHON = "/opt/orbit-python"
#: The parent of the verifier directory Tasks name on a Mac, which the Lanes' verifications
#: share in turn: made at install where it is absent, and removed at uninstall.
MACOS_VERIFIER_PARENT = "/opt/orbit/logs"
#: Apple's Trial store adopts assets a Lane's ``triald`` fetched, under the Lane's uid, and
#: shares them with every account: kept, given to root, never left to a deleted uid.
_TRIAL = f"{DATA_VOLUME}/Library/Trial/"
#: What launchd and loginwindow keep of an account's logins, by uid and by name.
_LAUNCHD_DB = "/private/var/db/com.apple.xpc.launchd"
_LOGINWINDOW = "/Library/Preferences/com.apple.loginwindow"
#: The marker macOS writes at a Mac's first login after setup, which a Lane's may write.
_MINI_SETUP = "/private/tmp/.AppleMiniSetupDidRun"
#: Where ``at`` queues jobs; a Lane's first job there creates its counter and lock.
_AT_JOBS = "/usr/lib/cron/jobs"
_AT_FILES = (".SEQ", ".lockfile")
#: How long after an account's removal system daemons were measured to bring back launchd's file
#: of it and files of its uid (``distnoted``, ``mds``): the uninstall passes over the removed
#: accounts' uids again that long after it removed them.
SETTLE_SEC = 120
#: A Mac's Lane accounts, kept between Sandboxes: ``<name>.json`` for each, beside a directory of
#: its own, root's alone, with its password, its home's baseline and what else teardown puts back.
ACCOUNTS = STATE / "accounts"
#: The display Screen Sharing gives a session of its own, at which a Lane account's first login
#: clicks through Setup Assistant, as the Host's relay serves every later one.
_SESSION_SIZE = (1920, 1080)
#: Where macOS keeps the programs of its own daemons, agents and frameworks: on the sealed system
#: volume, in Apple's cryptexes below it and in ``/Library/Apple``, none of which an account may
#: write. The Data volume's path below ``/System`` is an account's to write.
_APPLE_DAEMONS = ("/System/", "/usr/libexec/", "/usr/sbin/", "/Library/Apple/")
_DATA_PATH = f"{DATA_VOLUME}/"
#: Where macOS keeps each account's temporary and cache folders.
_FOLDERS = "/private/var/folders"
#: containermanagerd's own records of accounts' containers, those of removed accounts among them,
#: which no sweep touches.
_CONTAINER_RECORDS = "/private/var/root/Library/Caches/com.apple.containermanagerd"
#: How an account's commands start outside its desktop, as a process's responsible program: the
#: SSH server, by which guestd and an SSH login of its own run, cron and at.
_ENTRY_POINTS = (
    "/usr/libexec/sshd-keygen-wrapper", "/usr/libexec/sshd-session", "/usr/sbin/sshd",
    "/usr/sbin/cron", "/usr/libexec/atrun",
)  # fmt: skip
#: Screen Sharing's launchd job, which opens each Lane's login session, and its definition,
#: whose ``Disabled`` launchd's own record of the job overrides.
_SCREEN_SHARING = "com.apple.screensharing"
_SCREEN_SHARING_JOB = f"/System/Library/LaunchDaemons/{_SCREEN_SHARING}.plist"
#: The group Screen Sharing admits where its access is "Only these users"; without it, every
#: account may sign in.
_SCREEN_SHARING_GROUP = "com.apple.access_screensharing"
#: macOS's memory pressure, ``kern.memorystatus_vm_pressure_level``: 1 normal, 2 warn, 4
#: critical.
_PRESSURE = {2: "warn", 4: "critical"}
#: Apple's library of the Secure Enclave's key store, which holds a user key bag for each login
#: session from its login until its loginwindow logs it out.
_KEY_STORE = "/System/Library/PrivateFrameworks/AppleKeyStore.framework/Versions/A/AppleKeyStore"
#: ``aks_get_lock_state``'s answer for a uid whose key bag the key store does not hold.
_NO_KEY_BAG = 0xE00002F0
#: The most key bags of sessions that did not log out a Mac may hold before it opens no more
#: Lanes until it restarts: about half of the 42 a Mac held when its Secure Enclave panicked at
#: the next login.
KEY_BAG_LIMIT = 20
#: How long a Lane's loginwindow may take to log its session out.
LOGOUT_SEC = 60
#: After a logout, how long the session's own processes are given to end, and how long none may
#: have ended for them to count as ended: the background domain's daemons stay (measured: 19 to
#: 23 of them until the next login), while the session's apps and helpers ended within 40 s.
SESSION_END_SEC, SESSION_QUIET_SEC = 60.0, 10.0
#: How long the uninstall waits for CoreMediaIO's register assistant to wait on no query before
#: it removes an account (``assistant_waiting``).
ASSISTANT_WAIT_SEC = 300
#: Where securityd keeps, from an account's first login, a key to its login keychain, named
#: by the salt of the keychain's database blob: 20 bytes, 44 bytes past the blob's magic.
_SYSTEM_KEYS = "/private/var/db/SystemKeys"
_DB_BLOB = b"\xfa\xde\x07\x11"
#: Setup Assistant's pages a Lane would otherwise show at its first login, and the versions
#: that say it saw the rest; the Apple Account page shows anyway and is clicked through.
_SEEN = (
    "DidSeeAccessibility", "DidSeeActivationLock", "DidSeeAppearanceSetup", "DidSeeApplePaySetup",
    "DidSeeAppStore", "DidSeeCloudSetup", "DidSeeiCloudLoginForStorageServices",
    "DidSeeLockdownMode", "DidSeePrivacy", "DidSeeScreenTime", "DidSeeSiriSetup",
    "DidSeeSyncSetup", "DidSeeSyncSetup2", "DidSeeTermsOfAddress", "DidSeeTouchIDSetup",
    "DidSeeIntelligence", "GPOnboardingHasShown", "SkipFirstLoginOptimization",
)  # fmt: skip
_SEEN_VERSIONS = (
    "LastSeenAgeRangeSelectionProductVersion", "LastSeenCloudProductVersion",
    "LastSeenDiagnosticsProductVersion", "LastSeeniCloudStorageServicesProductVersion",
    "LastSeenIntelligenceProductVersion", "LastSeenSiriProductVersion",
    "LastSeenSyncProductVersion", "LastSeenGlassTintUpsellProductVersion",
)  # fmt: skip


def system(*argv: str, check: bool = False) -> subprocess.CompletedProcess[str]:
    """A macOS program, by its full path from the system's own directories."""
    program = shutil.which(argv[0], path=_SYSTEM) or argv[0]
    return run(program, *argv[1:], check=check)


class _VmStatistics64(ctypes.Structure):
    """``vm_statistics64``, as ``host_statistics64(HOST_VM_INFO64)`` fills it."""

    _fields_ = [
        *((name, ctypes.c_uint32) for name in ("free", "active", "inactive", "wire")),
        *((name, ctypes.c_uint64) for name in (
            "zero_fill", "reactivations", "pageins", "pageouts", "faults", "cow_faults",
            "lookups", "hits", "purges")),
        *((name, ctypes.c_uint32) for name in ("purgeable", "speculative")),
        *((name, ctypes.c_uint64) for name in (
            "decompressions", "compressions", "swapins", "swapouts")),
        *((name, ctypes.c_uint32) for name in ("compressor", "throttled", "external", "internal")),
        ("uncompressed_in_compressor", ctypes.c_uint64),
    ]  # fmt: skip


def libsystem() -> Any:
    return ctypes.CDLL("/usr/lib/libSystem.B.dylib")


def memory_used_macos() -> int:
    """The Mac's memory in use, in MiB, as Activity Monitor counts "Memory Used": its programs'
    own memory (anonymous pages, less what they let the system purge), the kernel's wired
    memory and what the compressor occupies. File cache, which macOS gives up first, counts
    as free, as ``MemAvailable`` counts it on Linux."""
    libc = libsystem()
    libc.mach_host_self.restype = ctypes.c_uint32
    host = libc.mach_host_self()
    counts = _VmStatistics64()
    size = ctypes.c_uint32(ctypes.sizeof(counts) // 4)
    if libc.host_statistics64(host, 4, ctypes.byref(counts), ctypes.byref(size)) != 0:
        raise Refused("host_statistics64 did not answer")
    page = ctypes.c_size_t()
    libc.host_page_size(host, ctypes.byref(page))
    used = counts.internal - counts.purgeable + counts.wire + counts.compressor
    return used * page.value >> 20


def uid_footprint_mb(uid: int) -> int:
    """The physical footprint of the processes ``uid`` runs, effective or real, in MiB, as
    macOS counts a process's memory: its resident and compressed pages of its own."""
    libc = libsystem()
    libc.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
    libc.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    pids: set[int] = set()
    for kind in (4, 5):  # PROC_UID_ONLY, PROC_RUID_ONLY
        listed = (ctypes.c_int * 8192)()
        size = libc.proc_listpids(kind, uid, listed, ctypes.sizeof(listed))
        pids.update(pid for pid in listed[: max(0, size) // 4] if pid > 0)
    total = 0
    for pid in pids:
        usage = ctypes.create_string_buffer(96)  # struct rusage_info_v0
        if libc.proc_pid_rusage(pid, 0, usage) == 0:
            total += struct.unpack_from("Q", usage.raw, 72)[0]  # ri_phys_footprint
    return -(-total >> 20)


def pressure_macos() -> str | None:
    """The memory pressure macOS reports, "warn" or "critical"; None while it is normal."""
    level = system("sysctl", "-n", "kern.memorystatus_vm_pressure_level").stdout.strip()
    return _PRESSURE.get(int(level)) if level.isdigit() else None


def install_macos() -> list[str]:
    """At every Run's beginning: the framework's Python where the engine names it, a link to
    this version's, unless something else is there; the verifier directory's parents where
    they are absent; and Screen Sharing on (``screen_sharing_on``). What it made is recorded
    for the uninstall."""
    links = STATE / "links"
    made: list[str] = read_json(links) if links.exists() else []
    python = ROOT / "python"
    if not os.path.lexists(MACOS_FRAMEWORK_PYTHON):
        os.symlink(python, MACOS_FRAMEWORK_PYTHON)
        made.append(MACOS_FRAMEWORK_PYTHON)
    elif MACOS_FRAMEWORK_PYTHON not in made or not os.path.islink(MACOS_FRAMEWORK_PYTHON):
        if os.path.realpath(MACOS_FRAMEWORK_PYTHON) != str(python):
            raise Refused(f"{MACOS_FRAMEWORK_PYTHON} exists and is not Orbit's link")
    elif os.readlink(MACOS_FRAMEWORK_PYTHON) != str(python):
        # Another version's: replaced at once, as a Lane's tools may start meanwhile.
        swapped = f"{MACOS_FRAMEWORK_PYTHON}.{os.getpid()}"
        with contextlib.suppress(FileNotFoundError):
            os.unlink(swapped)
        os.symlink(python, swapped)
        os.replace(swapped, MACOS_FRAMEWORK_PYTHON)
    write_json(links, made)
    made_file = STATE / "mountpoints"
    created: list[str] = read_json(made_file) if made_file.exists() else []
    for path in (Path(MACOS_VERIFIER_PARENT).parent, Path(MACOS_VERIFIER_PARENT)):
        if not os.path.lexists(path):
            path.mkdir(mode=0o755)
            created.append(str(path))
    write_json(made_file, created)
    return screen_sharing_on()


def screen_sharing_enabled() -> bool:
    """Whether launchd's own record of Screen Sharing's job says it is on, as System Settings
    sets it; without a record its definition's ``Disabled`` holds, and it is off."""
    listed = system("launchctl", "print-disabled", "system").stdout
    found = re.search(rf'"{re.escape(_SCREEN_SHARING)}" => (\w+)', listed)
    return found is not None and found[1] in ("enabled", "false")


def screen_sharing_on() -> list[str]:
    """Screen Sharing on, which opens each Lane's login session: where it is off, enabled in
    launchd's record and loaded, as System Settings does; whether it was on is recorded once,
    before the first install turns it on, for the uninstall."""
    record = STATE / "screen-sharing"
    enabled = screen_sharing_enabled()
    if not record.exists():
        record.write_text("on\n" if enabled else "off\n")
    loaded = system("launchctl", "print", f"system/{_SCREEN_SHARING}").returncode == 0
    if enabled and loaded:
        return []
    system("launchctl", "enable", f"system/{_SCREEN_SHARING}", check=True)
    if not loaded:
        system("launchctl", "bootstrap", "system", _SCREEN_SHARING_JOB, check=True)
    if not screen_sharing_enabled():
        raise Refused("Screen Sharing stays off after launchctl enabled and loaded it")
    return ["turned Screen Sharing on, which opens each Lane's login session"]


def screen_sharing_back() -> list[str]:
    """Screen Sharing off again where the first install found it off."""
    record = STATE / "screen-sharing"
    if not record.exists() or record.read_text().strip() != "off":
        return []
    system("launchctl", "disable", f"system/{_SCREEN_SHARING}")
    system("launchctl", "bootout", f"system/{_SCREEN_SHARING}")
    return ["turned Screen Sharing off, as it was before Orbit"]


def record_macos() -> None:
    """What a Lane changes outside the Lane: the login window's last user and its count of
    sessions, the first-login marker, the console's owner, ``at``'s counter and lock. Taken at
    the first install and again whenever a Run begins with no Lane on the machine, once the
    sweep has put back what Lanes changed."""
    exported = STATE / "loginwindow.plist"
    system("defaults", "export", _LOGINWINDOW, str(exported))
    seq = Path(_AT_JOBS) / ".SEQ"
    (STATE / "at.SEQ").unlink(missing_ok=True)
    if seq.exists():
        shutil.copy2(seq, STATE / "at.SEQ")
    owner = os.stat("/dev/console").st_uid
    if owner and not dscl_uid_exists(owner) and (STATE / "macos").exists():
        # A removed Lane's, which the sweep could not give back: the record's stays.
        owner = int(read_json(STATE / "macos").get("console_owner", 0))
    write_json(
        STATE / "macos",
        {
            "mini_setup": os.path.lexists(_MINI_SETUP),
            "console_owner": owner,
            "at_files": [name for name in _AT_FILES if os.path.lexists(f"{_AT_JOBS}/{name}")],
        },
    )


def sweep_macos() -> list[str]:
    """Put back what Lanes changed outside their accounts, once no Lane is on the machine: the
    login window's preferences, the first-login marker, the console's owner, at's counter and
    lock as recorded; the verifier directory and Lanes' loopback addresses go."""
    done = restore_loginwindow()
    recorded = read_json(STATE / "macos")
    if not recorded.get("mini_setup") and os.path.lexists(_MINI_SETUP):
        os.unlink(_MINI_SETUP)
        done.append(f"removed {_MINI_SETUP} (absent before the Run)")
    done.extend(console_back(int(recorded.get("console_owner", 0))))
    done.extend(restore_at(recorded.get("at_files", list(_AT_FILES))))
    verifier = Path(MACOS_VERIFIER_PARENT) / "verifier"
    if verifier.is_dir() and not verifier.is_symlink():
        shutil.rmtree(verifier)
        done.append(f"removed {verifier}")
    for address in re.findall(r"inet (127\.79\.\d+\.\d+)", system("ifconfig", "lo0").stdout):
        system("ifconfig", "lo0", "-alias", address)
        done.append(f"removed loopback address {address}")
    return done


def restore_macos() -> list[str]:
    """At the uninstall: every Lane account removed (``remove_account_macos``); once daemons had
    their time to bring back files of the removed accounts (``SETTLE_SEC``), their uids passed
    over again; then the last sweep, the link the install made, and Screen Sharing off where the
    first install found it off."""
    done: list[str] = []
    removed: list[tuple[int, str]] = []
    for account in accounts_macos():
        done.extend(remove_account_macos(account))
        removed.append((int(account["uid"]), account["user"]))
    if removed:
        time.sleep(SETTLE_SEC)
        uids = [uid for uid, _ in removed if not dscl_uid_exists(uid)]
        for uid in uids:
            done.extend(forget_launchd_macos(uid))
        done.extend(sweep_uids(uids))
        done.extend(end_login_records([name for _, name in removed]))
        for uid in uids:
            if left := uid_processes(uid):
                done.append(
                    f"{len(left)} processes of removed uid {uid}, macOS's own, remain until "
                    "they end or the Mac restarts"
                )
    done.extend(sweep_macos())
    for path in read_json(STATE / "links"):
        if os.path.islink(path):
            os.unlink(path)
            done.append(f"removed {path}")
    return done + screen_sharing_back()


def restore_at(present: list[str]) -> list[str]:
    """``at``'s job counter and lock as they were before the Run, once no job is queued."""
    jobs = Path(_AT_JOBS)
    if not jobs.is_dir() or any(not entry.name.startswith(".") for entry in jobs.iterdir()):
        return []
    done: list[str] = []
    for name in _AT_FILES:
        path = jobs / name
        if name not in present and os.path.lexists(path):
            path.unlink()
            done.append(f"removed {path} (absent before the Run)")
    saved, seq = STATE / "at.SEQ", jobs / ".SEQ"
    if saved.exists() and seq.exists() and saved.read_bytes() != seq.read_bytes():
        shutil.copy2(saved, seq)
        done.append("restored at's job counter")
    return done


def restore_loginwindow() -> list[str]:
    """The login window's last user and its count of sessions as they were before the Run,
    which every Lane login changes, through ``defaults`` so its cache agrees."""
    saved = STATE / "loginwindow.plist"
    if not saved.exists():
        return []
    before = plistlib.loads(saved.read_bytes())
    changed = []
    with loginwindow_lock():
        now, write = _loginwindow()
        for path in (("lastUserName",), ("AccountInfo", "MaximumUsers")):
            old, new = _nested(before, path), _nested(now, path)
            if old != new:
                _set_nested(now, path, old)
                changed.append(f"restored loginwindow {':'.join(path)}")
        if changed:
            write(now)
    return changed


@contextlib.contextmanager
def loginwindow_lock() -> Iterator[None]:
    """Held while one teardown or the uninstall reads and writes the login window's
    preferences back, which Lanes torn down at once would otherwise overwrite."""
    descriptor = os.open(STATE / "loginwindow.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def _loginwindow() -> tuple[dict[str, Any], Any]:
    """The login window's preferences, and how to write them back, under
    ``loginwindow_lock``."""
    exported = STATE / f"loginwindow.{os.getpid()}.plist"
    system("defaults", "export", _LOGINWINDOW, str(exported), check=True)
    preferences = plistlib.loads(exported.read_bytes())

    def write(values: dict[str, Any]) -> None:
        exported.write_bytes(plistlib.dumps(values))
        system("defaults", "import", _LOGINWINDOW, str(exported), check=True)
        exported.unlink(missing_ok=True)

    return preferences, write


def _nested(values: dict[str, Any], path: tuple[str, ...]) -> Any:
    for key in path:
        if not isinstance(values, dict) or key not in values:
            return None
        values = values[key]
    return values


def _set_nested(values: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    for key in path[:-1]:
        values = values.setdefault(key, {})
    if value is None:
        values.pop(path[-1], None)
    else:
        values[path[-1]] = value


def dscl_value(path: str, key: str) -> str | None:
    """One value of a local directory record, or None."""
    shown = system("dscl", ".", "-read", path, key)
    if shown.returncode or ":" not in shown.stdout:
        return None
    return shown.stdout.split(":", 1)[1].strip() or None


def accounts_macos() -> list[dict[str, Any]]:
    """The Mac's Lane accounts, which stay between Sandboxes."""
    if not ACCOUNTS.is_dir():
        return []
    return [read_json(path) for path in sorted(ACCOUNTS.glob("*.json"))]


def write_account(account: dict[str, Any]) -> None:
    write_json(ACCOUNTS / f"{account['user']}.json", account)


def claim_macos(lane_id: str, most: int) -> dict[str, Any] | None:
    """The account of a new Lane, under the machine lock: of the Mac's Lane accounts that no Lane
    holds, the one used longest ago, or a new one while the Mac has fewer than ``most`` it may
    use; None while each serves a Lane. An account whose key bag stayed loaded after its logout,
    or that did not log out, serves no Lane again, and no Lane opens while the key store holds
    ``KEY_BAG_LIMIT`` such bags."""
    left = left_key_bags()
    if len(left) >= KEY_BAG_LIMIT:
        raise Refused(
            f"the Secure Enclave holds the key bags of {len(left)} sessions that did not log out "
            f"until this Mac restarts, and it opens no Lane past {KEY_BAG_LIMIT}: one that held "
            "42 panicked at the next login; restart the Mac to open Lanes again"
        )
    held = {str(record.get("user")) for record in lanes()}
    usable = [
        each
        for each in accounts_macos()
        if int(each["uid"]) not in left and not each.get("retired")
    ]
    free = [each for each in usable if each["user"] not in held]
    if free:
        account = min(free, key=lambda each: float(each.get("used") or 0))
    elif len(usable) < most:
        account = new_account_macos(left)
    else:
        return None
    account["used"] = time.time()
    write_account(account)
    uid = int(account["uid"])
    return {
        "id": lane_id,
        "user": account["user"],
        "uid": uid,
        "gid": uid,
        "home": account["home"],
        "display": 0,
        "slice": "",
        "address": gateway_address(uid, MACOS_FIRST_UID),
    }


def new_account_macos(left: list[int]) -> dict[str, Any]:
    """A new Lane account, under the machine lock, as the directory's uids and groups are every
    account's: a standard account of a random name with a private group, in Screen Sharing's
    access group where it has one, a random password only root keeps, and a uid no account or
    group has whose key bag the key store does not hold (a later account of that uid would take
    the bag over), going round the Lane range. Its home and first login come with its first
    Lane (``first_login_macos``)."""
    name = f"orbit_{secrets.token_hex(4)}"
    listed = system("dscl", ".", "-list", "/Users", "UniqueID").stdout.split()
    listed += system("dscl", ".", "-list", "/Groups", "PrimaryGroupID").stdout.split()
    taken = {int(word) for word in listed if word.lstrip("-").isdigit()}
    # A uid an account had before still owns its temporary folders, which SIP keeps, and
    # containermanagerd moves its containers to its Dead directory at the next first login.
    for folder in Path(_FOLDERS).glob("*/*"):
        with contextlib.suppress(OSError):
            taken.add(os.lstat(folder).st_uid)
    try:
        after: int | None = int((STATE / "uid-cursor").read_text())
    except (OSError, ValueError):
        after = None
    while True:
        uid = next_uid(taken | set(left), after, MACOS_FIRST_UID, MACOS_LAST_UID)
        if not key_bag_loaded(uid):
            break
        left = record_key_bag(uid)
    (STATE / "uid-cursor").write_text(f"{uid}\n")
    ACCOUNTS.mkdir(mode=0o700, exist_ok=True)
    own = ACCOUNTS / name
    own.mkdir(mode=0o700)
    password = "".join(
        secrets.choice("abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789")
        for _ in range(28)
    )
    descriptor = os.open(own / "password", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(password + "\n")
    account = {"user": name, "uid": uid, "home": f"/Users/{name}", "created": time.time()}
    try:
        system("dseditgroup", "-o", "create", "-i", str(uid), "-r", f"Orbit Lane {name}", name,
               check=True)  # fmt: skip
        add_user_macos(name, uid, password)
        if dscl_value(f"/Users/{name}", "UniqueID") != str(uid):
            raise Refused(f"sysadminctl did not make {name} with uid {uid}")
        if dscl_value(f"/Users/{name}", "PrimaryGroupID") != str(uid):
            system("dscl", ".", "-create", f"/Users/{name}", "PrimaryGroupID", str(uid),
                   check=True)  # fmt: skip
        if dscl_value(f"/Groups/{_SCREEN_SHARING_GROUP}", "PrimaryGroupID") is not None:
            system("dseditgroup", "-o", "edit", "-a", name, "-t", "user", _SCREEN_SHARING_GROUP,
                   check=True)  # fmt: skip
    except BaseException:
        for line in remove_account_macos(account):
            say(line)
        raise
    write_account(account)
    return account


def add_user_macos(name: str, uid: int, password: str) -> None:
    """``sysadminctl -addUser``, which asks for the password on a terminal only: given to
    it on one of its own, never on a command line."""
    import pty

    argv = [
        "/usr/sbin/sysadminctl", "-addUser", name, "-fullName", f"Orbit Lane {name}",
        "-UID", str(uid), "-GID", str(uid), "-shell", "/bin/zsh", "-home", f"/Users/{name}",
        "-password", "-",
    ]  # fmt: skip
    pid, terminal = pty.fork()
    if pid == 0:
        os.execv(argv[0], argv)
    said = b""
    deadline = time.monotonic() + 120
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([terminal], [], [], 1)
            if not ready:
                continue
            try:
                chunk = os.read(terminal, 4096)
            except OSError:
                break
            if not chunk:
                break
            said += chunk
            if said.lower().rstrip().endswith(b"password:"):
                os.write(terminal, password.encode() + b"\n")
                said = b""
    finally:
        os.close(terminal)
        _, code = os.waitpid(pid, 0)
    if code:
        raise Refused(f"sysadminctl -addUser {name} failed ({code}): {said[-300:]!r}")


def as_account(uid: int, gid: int, name: str, work: Any) -> None:
    """Run ``work`` in a child as the account, with a private umask; refused where it fails."""
    child = os.fork()
    if child == 0:
        try:
            os.setgid(gid)
            os.initgroups(name, gid)
            os.setuid(uid)
            os.umask(0o077)
            work()
            os._exit(0)
        except BaseException as error:
            print(f"as {name}: {error}", file=sys.stderr, flush=True)
            os._exit(1)
    _, status_code = os.waitpid(child, 0)
    if status_code:
        raise Refused(f"could not prepare {name}'s home")


def prepare_macos(record: dict[str, Any]) -> None:
    """What a Lane has besides its account: its own directory, which only root and its account
    enter, with its stage root, the account's password for the screen relay, and an APFS clone of
    the framework's Python, whose packages its verification may add to without another Lane seeing
    them; at the account's first Lane, its home and first login (``first_login_macos``); the
    relay's socket named in its home; and its own loopback address."""
    name, uid, gid, home = record["user"], int(record["uid"]), int(record["gid"]), record["home"]
    account = read_json(ACCOUNTS / f"{name}.json")
    own = LANE_DIRS / record["id"]
    own.mkdir(mode=0o750)
    os.chown(own, 0, gid)
    (own / "stage").mkdir(mode=0o700)
    shutil.copyfile(ACCOUNTS / name / "password", own / "password")
    os.chmod(own / "password", 0o600)
    if not account.get("baseline"):
        make_home_macos(account)
        first_login_macos(account, own)
        account["baseline"] = time.time()
        write_account(account)
    run_dir = Path(home) / ".orbit" / "run"

    def link() -> None:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(run_dir / "screen.sock")
        os.symlink(own / "screen.sock", run_dir / "screen.sock")

    as_account(uid, gid, name, link)
    system("cp", "-c", "-R", str(ROOT / "python"), str(own / "python"), check=True)
    (own / "bin").mkdir()
    for alias in ("python3", "python3.12"):
        os.symlink("../python/bin/python3", own / "bin" / alias)
    system("ifconfig", "lo0", "alias", record["address"], "up", check=True)


def make_home_macos(account: dict[str, Any]) -> None:
    """An account's home, private and ready for a first login without most of Setup Assistant,
    with no screen saver and no password to wake, which nobody could give."""
    name, uid, home = account["user"], int(account["uid"]), account["home"]
    if not os.path.isdir(home):
        system("createhomedir", "-c", "-u", name)
    if os.path.islink(home) or not os.path.isdir(home):
        raise Refused(f"{name}'s home {home} is not a directory")
    system("chown", "-R", f"{uid}:{uid}", home, check=True)
    os.chmod(home, 0o700)
    version = system("sw_vers", "-productVersion").stdout.strip()
    build = system("sw_vers", "-buildVersion").stdout.strip()
    platform = system("ioreg", "-rd1", "-c", "IOPlatformExpertDevice").stdout
    hardware = re.search(r'"IOPlatformUUID" = "([^"]+)"', platform)

    def write() -> None:
        preferences = Path(home) / "Library" / "Preferences"
        (preferences / "ByHost").mkdir(parents=True, exist_ok=True)
        setup = {key: True for key in _SEEN}
        setup.update({key: version for key in _SEEN_VERSIONS})
        setup.update(LastSeenBuddyBuildVersion=build, MiniBuddyShouldLaunchToResumeSetup=False)
        (preferences / "com.apple.SetupAssistant.plist").write_bytes(plistlib.dumps(setup))
        if hardware:
            byhost = preferences / "ByHost" / f"com.apple.screensaver.{hardware[1]}.plist"
            byhost.write_bytes(plistlib.dumps({"idleTime": 0}))
        (preferences / "com.apple.screensaver.plist").write_bytes(
            plistlib.dumps({"askForPassword": 0})
        )
        for directory in (Path(home) / ".orbit" / "run", Path(home) / ".orbit" / "log"):
            directory.mkdir(parents=True, exist_ok=True)

    as_account(uid, uid, name, write)
    system("dsmemberutil", "flushcache")


def first_login_macos(account: dict[str, Any], own: Path) -> None:
    """An account's first login, at which Setup Assistant shows once and is clicked through
    (``guestd/screen.py``), then its logout and, once its session's own processes have ended and
    before any agent ran, its home's baseline (``record_home_macos``)."""
    name, uid = account["user"], int(account["uid"])
    signed = run(
        sys.executable, "-I", str(ROOT / "guestd" / "screen.py"), "up", "--user", name,
        "--uid", str(uid), "--gid", str(uid), "--password-file", str(own / "password"),
        "--socket", str(own / "screen.sock"), "--pid-file", str(own / "screen.pid"),
        "--lock", str(STATE / "login.lock"), "--expect", *map(str, _SESSION_SIZE),
    )  # fmt: skip
    answer = answer_of_line(signed.stdout)
    if signed.returncode or not answer.get("serving"):
        raise Refused(f"the first login of {name} failed: {answer.get('refused') or signed.stderr}")
    stop_relay(own)
    logged = logout_macos(uid)
    if not any(line.startswith("logged out") for line in logged):
        account["retired"] = "its first login did not log out"
        write_account(account)
        raise Refused(f"{name}'s first login did not log out: {logged}")
    if key_bag_loaded(uid):
        record_key_bag(uid)
        raise Refused(f"{name}'s key bag stayed loaded after its first login logged out")
    settle_macos(uid)
    record_home_macos(account)


def answer_of_line(stdout: str) -> dict[str, Any]:
    """The JSON of a program's last line of output, or nothing."""
    lines = stdout.strip().splitlines()
    with contextlib.suppress(ValueError, IndexError):
        found = json.loads(lines[-1])
        if isinstance(found, dict):
            return found
    return {}


def stop_relay(own: Path) -> list[str]:
    """Stop a Lane's screen relay, whose reconnection would sign the Lane in again."""
    try:
        relay = int((own / "screen.pid").read_text().strip())
    except (OSError, ValueError):
        return []
    shown = system("ps", "-p", str(relay), "-o", "command=").stdout
    if "screen.py" not in shown or str(own) not in shown:
        return []
    with contextlib.suppress(ProcessLookupError):
        os.kill(relay, signal.SIGKILL)
    return ["stopped the screen relay"]


def teardown_macos(record: dict[str, Any]) -> list[str]:
    """Put the Lane's account back as its baseline has it, for a later Lane. Order matters: first
    the screen relay, whose reconnection would sign the Lane in again; then the Lane's login
    session, which its own loginwindow logs out, unloading its key bag (``logout_macos``), a bag
    left loaded recorded; then its crontab and at jobs, so they start nothing more, and what its
    agent left running (``agent_processes``); then, once its session's own processes have ended,
    its home, its own temporary folders and launchd's overrides of its services as the baseline has
    them, and whatever its uid owns elsewhere on the Data volume; then loginwindow's records of
    its login, its login records, the console's owner and its loopback alias. macOS's daemons of
    its background domain stay: ending them, or deleting the account, while CoreMediaIO's
    register assistant had a query for it left that assistant waiting for good."""
    name, uid, home = record["user"], int(record["uid"]), record["home"]
    own = LANE_DIRS / record["id"]
    path = ACCOUNTS / f"{name}.json"
    account = read_json(path) if path.exists() else {"user": name, "uid": uid, "home": home}
    done = stop_relay(own)
    logged = logout_macos(uid)
    done.extend(logged)
    if key_bag_loaded(uid):
        left = record_key_bag(uid)
        done.append(
            f"LEFT the key bag of uid {uid} in the Secure Enclave until the Mac restarts "
            f"({len(left)} such since it started; no Lane opens past {KEY_BAG_LIMIT})"
        )
    done.extend(end_scheduled_macos(name, uid))
    if any(line.startswith("LEFT the login session") for line in logged):
        account["retired"] = "its login session did not log out"
        write_account(account)
        done.extend(end_leftovers_macos(uid))
        done.append(f"LEFT {name} signed in; it serves no later Lane")
    else:
        done.extend(end_leftovers_macos(uid))
        done.extend(settle_macos(uid))
        done.extend(end_leftovers_macos(uid))
        if account.get("baseline"):
            done.extend(restore_home_macos(account))
            done.extend(restore_folders_macos(account))
            done.extend(restore_overrides_macos(account))
        done.extend(sweep_uids([uid], keep=[home, str(STATION), *account_folders(account)]))
        done.extend(forget_login_macos(name))
    done.extend(end_login_records([name]))
    done.extend(console_back(None, after=uid))
    system("ifconfig", "lo0", "-alias", record["address"])
    return done


def logout_lane_macos(lane_id: str) -> dict[str, Any]:
    """Log a Lane's session out and give its processes their time to end, its account kept for
    the Lane, which signs in again: as where the session showed nothing."""
    record = lane(lane_id)
    if record is None:
        raise Refused(f"no Lane {lane_id} on this machine")
    uid = int(record["uid"])
    done = stop_relay(LANE_DIRS / lane_id)
    done.extend(logout_macos(uid))
    if key_bag_loaded(uid):
        left = record_key_bag(uid)
        done.append(
            f"LEFT the key bag of uid {uid} in the Secure Enclave until the Mac restarts "
            f"({len(left)} such since it started; no Lane opens past {KEY_BAG_LIMIT})"
        )
    done.extend(settle_macos(uid))
    return {"done": done}


def end_scheduled_macos(name: str, uid: int) -> list[str]:
    """An account's crontab and its at jobs, which cron and atrun would start as it."""
    done = []
    if system("crontab", "-r", "-u", name).returncode == 0:
        done.append("removed crontab")
    jobs = Path(_AT_JOBS)
    for entry in sorted(jobs.iterdir()) if jobs.is_dir() else []:
        with contextlib.suppress(OSError):
            if not entry.name.startswith(".") and os.lstat(entry).st_uid == uid:
                entry.unlink()
                done.append(f"removed at job {entry.name}")
    return done


def agent_processes(uid: int) -> list[tuple[int, str]]:
    """The processes of ``uid`` its agent left, once its login session logged out, and their
    programs. Measured: what stays after a logout is the background domain's daemons, which
    launchd or another of macOS's programs started from the system volume's daemon and framework
    directories, and what the agent started, through guestd, cron or at, which ran from
    anywhere else (``/bin/sleep``, ``caffeinate`` and the like included) or whose responsible
    program is how an account's commands start outside its desktop (``_ENTRY_POINTS``). A
    process whose program or responsible program is not macOS's own is the agent's too."""

    def apple(path: str) -> bool:
        return path.startswith(_APPLE_DAEMONS) and not path.startswith(_DATA_PATH)

    found = []
    for pid in uid_processes(uid):
        program = process_path(pid)
        if not program:
            continue  # gone meanwhile
        responsible = responsible_path(pid)
        if not apple(program) or (
            responsible is not None and (not apple(responsible) or responsible in _ENTRY_POINTS)
        ):
            found.append((pid, program))
    return found


def end_leftovers_macos(uid: int) -> list[str]:
    """End what the agent left running (``agent_processes``), again until none is left, as one
    may start another meanwhile."""
    ended: set[str] = set()
    count = 0
    for _ in range(10):
        found = agent_processes(uid)
        if not found:
            break
        for pid, program in found:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
                count += 1
                ended.add(program.rsplit("/", 1)[-1])
        time.sleep(0.3)
    if not count:
        return []
    return [f"ended {count} processes its agent left: {' '.join(sorted(ended))}"]


def process_path(pid: int) -> str:
    """A process's program, by ``proc_pidpath``; empty once it is gone."""
    libc = libsystem()
    libc.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    buffer = ctypes.create_string_buffer(4096)
    size = libc.proc_pidpath(pid, buffer, 4096)
    return buffer.value.decode(errors="replace") if size > 0 else ""


def responsible_path(pid: int) -> str | None:
    """The program of the process responsible for ``pid``, as launchd shows it; it outlives that
    process. None where launchd does not say."""
    shown = system("launchctl", "procinfo", str(pid)).stdout
    found = re.search(r"^responsible path = (.+)$", shown, re.MULTILINE)
    return found[1].strip() if found else None


def settle_macos(uid: int) -> list[str]:
    """After a logout, wait for the session's own processes to end, until none of ``uid`` ended
    for ``SESSION_QUIET_SEC``, for ``SESSION_END_SEC`` at most; the background domain's daemons
    stay."""
    deadline = time.monotonic() + SESSION_END_SEC
    last, quiet = set(uid_processes(uid)), time.monotonic()
    while time.monotonic() < deadline and time.monotonic() - quiet < SESSION_QUIET_SEC:
        time.sleep(1)
        now = set(uid_processes(uid))
        if last - now:
            quiet = time.monotonic()
        last = now
    return [f"{len(last)} processes of macOS's own stay in the background domain of {uid}"]


# --- a Lane account's baseline --------------------------------------------------------------


def describe(info: os.stat_result) -> list[int]:
    """What the baseline compares of an entry: its kind, mode, owner, group, flags, size, modified
    time and changed time, which only the kernel sets and any change of the entry moves."""
    return [
        stat.S_IFMT(info.st_mode), stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid,
        getattr(info, "st_flags", 0), info.st_size, info.st_mtime_ns, info.st_ctime_ns,
    ]  # fmt: skip


def scan_tree(root: str, skipped: set[str] = frozenset()) -> tuple[dict[str, list[int]], list[str]]:  # type: ignore[assignment]
    """Every entry below ``root`` by its path relative to it (``.`` for ``root``), described
    (``describe``), a link never followed; and the entries root may not read or list, which
    macOS keeps for its own programs, with ``skipped``, left out."""
    entries = {".": describe(os.lstat(root))}
    unlisted: list[str] = []
    stack = ["."]
    while stack:
        rel = stack.pop()
        try:
            names = os.listdir(root if rel == "." else os.path.join(root, rel))
        except (PermissionError, FileNotFoundError):
            unlisted.append(rel)
            continue
        for name in names:
            child = name if rel == "." else f"{rel}/{name}"
            if child in skipped:
                continue
            try:
                info = os.lstat(os.path.join(root, child))
            except PermissionError:
                unlisted.append(child)
                continue
            except OSError:
                continue
            entries[child] = describe(info)
            if stat.S_ISDIR(info.st_mode):
                stack.append(child)
    return entries, unlisted


def copy_tree(source: str, target: str) -> list[str]:
    """A copy of ``source`` at ``target``, made anew: on a Mac APFS clones with their modes,
    owners, flags, ACLs and extended attributes (``cp -c -R -p``), a link copied, never
    followed. The paths below ``source`` it could not read, which macOS protects from root."""
    if sys.platform != "darwin":
        shutil.copytree(source, target, symlinks=True)
        return []
    done = run("/bin/cp", "-c", "-R", "-p", source, target)
    unread = []
    for line in done.stderr.splitlines():
        path = line.removeprefix("cp: ").rsplit(": ", 1)[0]
        if line.startswith("cp: ") and path.startswith(f"{source}/"):
            unread.append(path[len(source) + 1 :])
    return unread


def clone_entry(source: str, target: str) -> None:
    """``target`` made anew as a copy of the file or link ``source``, through a temporary name
    beside it, its owner, mode, flags, ACL and extended attributes as the source's."""
    temporary = f"{target}.orbit-restore"
    with contextlib.suppress(FileNotFoundError):
        os.unlink(temporary)
    if sys.platform == "darwin":
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        # CLONE_NOFOLLOW | CLONE_ACL
        if libc.clonefile(source.encode(), temporary.encode(), 0x1 | 0x4) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), source)
    else:
        info = os.lstat(source)
        if stat.S_ISLNK(info.st_mode):
            os.symlink(os.readlink(source), temporary)
        else:
            shutil.copy2(source, temporary, follow_symlinks=False)
        os.chown(temporary, info.st_uid, info.st_gid, follow_symlinks=False)
    os.replace(temporary, target)


def match_directory(source: str, target: str, want: list[int]) -> None:
    """A directory's owner, mode, flags, ACL and extended attributes made the baseline's."""
    os.chown(target, want[2], want[3], follow_symlinks=False)
    os.chmod(target, want[1], follow_symlinks=False)
    if sys.platform == "darwin":
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        # COPYFILE_ACL | COPYFILE_XATTR | COPYFILE_NOFOLLOW
        libc.copyfile(source.encode(), target.encode(), None, (1 << 0) | (1 << 2) | (3 << 18))
        theirs, ours = xattr_names(source), xattr_names(target)
        for name in ours - theirs:
            libc.removexattr(target.encode(), name, 1)  # XATTR_NOFOLLOW
        os.chflags(target, want[4], follow_symlinks=False)


def xattr_names(path: str) -> set[bytes]:
    """The names of an entry's extended attributes, a link's own."""
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    libc.listxattr.restype = ctypes.c_ssize_t
    size = libc.listxattr(path.encode(), None, 0, 1)
    if size <= 0:
        return set()
    buffer = ctypes.create_string_buffer(size)
    size = libc.listxattr(path.encode(), buffer, size, 1)
    return set(filter(None, buffer.raw[: max(0, size)].split(b"\0")))


def remove_entry(path: str) -> list[str]:
    """Remove an entry, a directory with all below it, never following a link; flags that keep
    an entry from removal, which its owner may set, cleared first. What macOS keeps even from
    root then, the data of its own programs, stays: those paths, and the directories that hold
    them."""
    kept: list[str] = []

    def unflag(function: Any, failed: str, error: BaseException) -> None:
        if isinstance(error, OSError) and error.errno == errno.ENOTEMPTY and kept:
            kept.append(failed)
            return
        if not isinstance(error, PermissionError):
            raise error
        if function in (os.unlink, os.rmdir) and sys.platform == "darwin":
            for each in (failed, os.path.dirname(failed)):
                with contextlib.suppress(OSError):
                    os.chflags(each, 0, follow_symlinks=False)
            try:
                function(failed)
                return
            except PermissionError:
                pass
        kept.append(failed)

    try:
        info = os.lstat(path)
    except PermissionError:
        return [path]
    if stat.S_ISDIR(info.st_mode):
        shutil.rmtree(path, onexc=unflag)
    else:
        try:
            os.unlink(path)
        except PermissionError as error:
            unflag(os.unlink, path, error)
    return kept


def record_home_macos(account: dict[str, Any]) -> None:
    """The baseline of an account's home, taken once its first login logged out and its
    session's processes ended, before any agent ran: each entry described in a manifest
    (``scan_tree``), then a copy of the home (``copy_tree``), what root may not read left out
    of both; the entries of its own temporary folders; and launchd's overrides of its services."""
    name, uid, home = account["user"], int(account["uid"]), account["home"]
    own = ACCOUNTS / name
    baseline = own / "home"
    if os.path.lexists(baseline):
        remove_entry(str(baseline))
    entries, unlisted = scan_tree(home)
    unread = copy_tree(home, str(baseline))
    skipped = sorted({*unlisted, *unread} - {"."})
    for rel in skipped:
        entries.pop(rel, None)
    write_json(own / "home.json", {"entries": entries, "skipped": skipped})
    folders = user_folders(account)
    found, hidden = scan_tree(folders) if folders else ({}, [])
    write_json(own / "folders.json", {"root": folders, "entries": sorted(found), "skipped": hidden})
    write_json(own / "overrides.json", launchd_overrides(uid))


def under(rel: str, roots: set[str]) -> bool:
    return any(rel == each or rel.startswith(f"{each}/") for each in roots)


def restore_home_macos(account: dict[str, Any]) -> list[str]:
    """Put an account's home back as its baseline has it, in place, a link never followed: what
    the baseline lacks goes, what it has and the home lacks, or has changed, comes back from its
    copy, and a directory's owner, mode, flags, ACL and extended attributes become the
    baseline's. An entry counts as changed once its changed time, which only the kernel sets,
    moved; what root may not read, as the baseline left out, stays."""
    name, home = account["user"], account["home"]
    own = ACCOUNTS / name
    baseline = str(own / "home")
    manifest = read_json(own / "home.json")
    entries: dict[str, list[int]] = manifest["entries"]
    skipped = set(manifest["skipped"])
    children: dict[str, set[str]] = {}
    for rel in entries:
        if rel != ".":
            parent, _, leaf = rel.rpartition("/")
            children.setdefault(parent or ".", set()).add(leaf)
    counts = {"removed": 0, "restored": 0}
    left: list[str] = []
    protected: set[str] = set()
    # What the restore itself changed, whose changed times it takes into the manifest after,
    # and the directories it copied back whole.
    touched: set[str] = set()
    copied: set[str] = set()

    def path_of(rel: str) -> str:
        return home if rel == "." else os.path.join(home, rel)

    def base_of(rel: str) -> str:
        return baseline if rel == "." else os.path.join(baseline, rel)

    def put_back(rel: str) -> None:
        source, target = base_of(rel), path_of(rel)
        if stat.S_ISDIR(os.lstat(source).st_mode):
            copy_tree(source, target)
            copied.add(rel)
        else:
            clone_entry(source, target)
        counts["restored"] += 1
        touched.add(rel)

    match_directory(baseline, home, entries["."])
    touched.add(".")
    stack = ["."]
    while stack:
        rel = stack.pop()
        try:
            names = os.listdir(path_of(rel))
        except (PermissionError, FileNotFoundError) as error:
            if not under(rel, skipped):
                left.append(f"{rel} ({error.strerror})")
            continue
        seen: set[str] = set()
        for leaf in names:
            child = leaf if rel == "." else f"{rel}/{leaf}"
            if under(child, skipped):
                seen.add(leaf)
                continue
            target = path_of(child)
            try:
                try:
                    info = os.lstat(target)
                except PermissionError:
                    protected.add(child)
                    seen.add(leaf)
                    continue
                want = entries.get(child)
                if want is None or stat.S_IFMT(info.st_mode) != want[0]:
                    if kept := remove_entry(target):
                        protected.update(each[len(home) + 1 :] for each in kept)
                        continue
                    counts["removed"] += 1
                    touched.add(rel)
                    if want is None:
                        continue
                    put_back(child)
                elif stat.S_ISDIR(info.st_mode):
                    if describe(info)[1:5] != want[1:5] or info.st_ctime_ns != want[7]:
                        match_directory(base_of(child), target, want)
                        touched.add(child)
                    stack.append(child)
                elif describe(info) != want:
                    put_back(child)
            except OSError as error:
                left.append(f"{child} ({error.strerror})")
            seen.add(leaf)
        for leaf in sorted(children.get(rel, set()) - seen):
            child = leaf if rel == "." else f"{rel}/{leaf}"
            try:
                put_back(child)
            except OSError as error:
                left.append(f"{child} ({error.strerror})")
    # What the restore itself put back or set, as its changed times, is the baseline's from now
    # on; nothing else is taken in, so what it could not put back is put back again next time.
    for rel, want in entries.items():
        if rel in touched or (copied and under(rel, copied)):
            with contextlib.suppress(OSError):
                info = os.lstat(path_of(rel))
                if stat.S_IFMT(info.st_mode) == want[0]:
                    entries[rel] = describe(info)
    # What macOS keeps from root, as the data of its own programs, its agent could not write
    # either: it stays, and later restores pass it over.
    manifest["skipped"] = sorted(skipped | protected)
    write_json(own / "home.json", manifest)
    done = [
        f"put {home} back as its baseline: removed {counts['removed']}, "
        f"restored {counts['restored']}"
    ]
    if protected:
        done.append(f"kept {len(protected)} entries in {home} that macOS protects")
    return done + [f"LEFT {home}/{each}" for each in left[:40]]


def user_folders(account: dict[str, Any]) -> str:
    """An account's own temporary and cache folders, below ``/private/var/folders``, as macOS
    names them for it: ``getconf DARWIN_USER_DIR``'s parent, as the account."""
    uid, name = int(account["uid"]), account["user"]
    reader, writer = os.pipe()
    child = os.fork()
    if child == 0:
        os.close(reader)
        os.dup2(writer, 1)
        try:
            os.setgid(uid)
            os.initgroups(name, uid)
            os.setuid(uid)
            os.execv("/usr/bin/getconf", ["getconf", "DARWIN_USER_DIR"])
        finally:
            os._exit(1)
    os.close(writer)
    with os.fdopen(reader) as handle:
        said = handle.read().strip()
    os.waitpid(child, 0)
    folder = os.path.realpath(said.rstrip("/"))
    if not said or not folder.startswith(f"{_FOLDERS}/"):
        return ""
    return os.path.dirname(folder)


def account_folders(account: dict[str, Any]) -> list[str]:
    with contextlib.suppress(OSError, ValueError):
        root = str(read_json(ACCOUNTS / account["user"] / "folders.json").get("root") or "")
        return [root] if root else []
    return []


def restore_folders_macos(account: dict[str, Any]) -> list[str]:
    """Remove what an account's own temporary and cache folders gained since its baseline, as its
    agent's ``TMPDIR`` holds; what was there stays, as the background domain's daemons keep
    their caches there."""
    try:
        recorded = read_json(ACCOUNTS / account["user"] / "folders.json")
    except (OSError, ValueError):
        return []
    root = str(recorded.get("root") or "")
    if not root or not os.path.isdir(root) or os.path.islink(root):
        return []
    known = set(recorded.get("entries", []))
    hidden = set(recorded.get("skipped", []))
    removed, left, protected = 0, [], set()
    stack = ["."]
    while stack:
        rel = stack.pop()
        with contextlib.suppress(PermissionError, FileNotFoundError):
            for leaf in os.listdir(root if rel == "." else os.path.join(root, rel)):
                child = leaf if rel == "." else f"{rel}/{leaf}"
                if under(child, hidden):
                    continue
                target = os.path.join(root, child)
                try:
                    if child not in known:
                        if kept := remove_entry(target):
                            protected.update(each[len(root) + 1 :] for each in kept)
                        else:
                            removed += 1
                    elif stat.S_ISDIR(os.lstat(target).st_mode):
                        stack.append(child)
                except OSError as error:
                    left.append(f"LEFT {target} ({error.strerror})")
    done = [f"removed {removed} entries from {root}"] if removed else []
    if protected:
        # macOS's own, which root may not remove: passed over from now on.
        recorded["skipped"] = sorted(hidden | protected)
        write_json(ACCOUNTS / account["user"] / "folders.json", recorded)
        done.append(f"kept {len(protected)} entries in {root} that macOS protects")
    return done + left[:20]


def launchd_overrides(uid: int) -> dict[str, str]:
    """launchd's overrides of services for ``uid``, enabled or disabled, by label."""
    shown = system("launchctl", "print-disabled", f"user/{uid}").stdout
    return dict(re.findall(r'"([^"]+)" => (enabled|disabled)', shown))


def restore_overrides_macos(account: dict[str, Any]) -> list[str]:
    """launchd's overrides of the account's services as the baseline has them; a service its agent
    overrode that the baseline does not name is enabled, as services are by default. launchd
    keeps such a label in its table until the account's background domain ends, at a restart:
    it offers no way to drop one and did not reread its file of them, edited, while the domain
    ran."""
    uid = int(account["uid"])
    try:
        wanted: dict[str, str] = read_json(ACCOUNTS / account["user"] / "overrides.json")
    except (OSError, ValueError):
        return []
    done = []
    for label, now in sorted(launchd_overrides(uid).items()):
        want = wanted.get(label, "enabled")
        if now != want:
            system("launchctl", want.removesuffix("d"), f"user/{uid}/{label}")
            done.append(f"{want.removesuffix('d')}d {label} again")
    return done


def remove_account_macos(account: dict[str, Any]) -> list[str]:
    """Remove a Lane account, as the uninstall does, in the order measured: its session logged
    out, its session's processes given their time to end, and what its agent left ended; then,
    only once CoreMediaIO's register assistant waits on no query (``assistant_waiting``), since
    one it had for the account would never be answered once the account is gone, and every
    later Lane's screen would wait behind it, the account, its home and group, its keychain's
    key, loginwindow's and launchd's records of it, and what its uid owns on the Data volume.
    Deleting it ends most of its background domain; macOS brings some of it back, which the
    uninstall passes over again (``SETTLE_SEC``)."""
    name, uid, home = account["user"], int(account["uid"]), account["home"]
    done: list[str] = []
    if uid_has_session(uid):
        done.extend(logout_macos(uid))
        if key_bag_loaded(uid):
            record_key_bag(uid)
            done.append(f"LEFT the key bag of uid {uid} until the Mac restarts")
        done.extend(settle_macos(uid))
    done.extend(end_scheduled_macos(name, uid))
    done.extend(end_leftovers_macos(uid))
    deadline = time.monotonic() + ASSISTANT_WAIT_SEC
    while assistant_waiting():
        if time.monotonic() >= deadline:
            raise Refused(
                f"macOS's CoreMediaIO register assistant has waited on a query for "
                f"{ASSISTANT_WAIT_SEC:g} s; removing {name} now could leave it waiting until the "
                "Mac restarts, with every later screen black; run the uninstall again later"
            )
        time.sleep(5)
    done.extend(remove_system_key({"home": home, "created": account.get("created")}))
    guid = dscl_value(f"/Users/{name}", "GeneratedUID")
    listed = system("dscl", ".", "-list", "/Groups", "GroupMembership").stdout
    for line in listed.splitlines():
        words = line.split()
        if words and name in words[1:]:
            system("dseditgroup", "-o", "edit", "-d", name, "-t", "user", words[0])
            done.append(f"left group {words[0]}")
    if dscl_value(f"/Users/{name}", "UniqueID") is not None:
        system("sysadminctl", "-deleteUser", name)
        done.append(f"deleted account {name}")
    if os.path.lexists(home) and home == f"/Users/{name}":
        try:
            kept = remove_entry(home)
            done.append(f"LEFT {len(kept)} entries in {home}" if kept else f"removed {home}")
        except OSError as error:
            done.append(f"LEFT {home} ({error.strerror})")
    if guid:
        for line in system("dscl", ".", "-list", "/Groups", "GroupMembers").stdout.splitlines():
            words = line.split()
            if words and guid in words[1:]:
                system("dscl", ".", "-delete", f"/Groups/{words[0]}", "GroupMembers", guid)
    if dscl_value(f"/Groups/{name}", "PrimaryGroupID") == str(uid):
        system("dseditgroup", "-o", "delete", name)
        done.append(f"deleted group {name}")
    system("dsmemberutil", "flushcache")
    done.extend(forget_login_macos(name))
    done.extend(forget_launchd_macos(uid))
    own = ACCOUNTS / name
    if os.path.lexists(own):
        remove_entry(str(own))
    (ACCOUNTS / f"{name}.json").unlink(missing_ok=True)
    done.extend(sweep_uids([uid]))
    with contextlib.suppress(OSError):
        os.rmdir(f"/private/var/db/mds/messages/{uid}")
    return done


def forget_launchd_macos(uid: int) -> list[str]:
    """launchd's files of a removed account's overrides and login items."""
    done = []
    for kind in ("disabled", "loginitems"):
        path = Path(_LAUNCHD_DB) / f"{kind}.{uid}.plist"
        if os.path.lexists(path):
            path.unlink()
            done.append(f"removed {path}")
    return done


def uid_has_session(uid: int) -> bool:
    """Whether ``uid`` has a login session: a loginwindow of its own."""
    return "loginwindow" in uid_process_names(uid)


def assistant_waiting() -> bool:
    """Whether CoreMediaIO's register assistant waits on a container query, in two samples of its
    threads a few seconds apart. It waits for good on a query for an account that no longer
    exists: its log says nothing then, and every later Lane's screen is black."""
    found = system("pgrep", "-x", "com.apple.cmio.registerassistantservice").stdout.split()
    if not found:
        return False
    report = STATE / "assistant.sample"
    for attempt in range(2):
        if attempt:
            time.sleep(3)
        system("sample", found[0], "1", "-mayDie", "-file", str(report))
        try:
            waiting = "container_xpc_send_sync_message" in report.read_text(errors="replace")
        except OSError:
            waiting = False
        finally:
            report.unlink(missing_ok=True)
        if not waiting:
            return False
    return True


def logout_macos(uid: int) -> list[str]:
    """Log the Lane's login session out through its own loginwindow, the only way measured
    to unload the session's key bag from the Secure Enclave's key store: neither ``launchctl
    bootout``, killing its processes nor deleting the account does, and a key store that held
    42 bags of removed Lanes panicked. The request runs in the Lane's session as the Lane
    (``logout_session``), and only where that session is the Lane's loginwindow's alone;
    then the loginwindow is waited for."""
    listed = system("ps", "-axo", "uid=,pid=,comm=").stdout
    windows = {
        int(words[1]): int(words[0])
        for words in (line.split(None, 2) for line in listed.splitlines())
        if len(words) == 3 and words[2].endswith("/loginwindow")
    }
    own = [pid for pid, owner in windows.items() if owner == uid]
    if not own:
        return []
    shown = system("launchctl", "print", f"gui/{uid}").stdout
    found = re.search(r"^\s*asid = (\d+)", shown, re.MULTILINE)
    session = int(found[1]) if found else None
    others = {audit_session(pid) for pid, owner in windows.items() if owner != uid}
    if (
        len(own) != 1
        or session is None
        or audit_session(own[0]) != session
        or (others & {session, None})
    ):
        return [f"LEFT the login session of uid {uid}: it is not its loginwindow's alone"]
    said = ""
    for fast in (False, True):
        asked = system(
            "launchctl", "asuser", str(uid), str(Path(sys.executable).resolve()), "-I",
            str(Path(__file__).resolve()), "logout-session", "--uid", str(uid),
            "--session", str(session), "--window", str(own[0]), *(["--fast"] if fast else []),
        )  # fmt: skip
        said = (asked.stdout or asked.stderr).strip()[-300:]
        deadline = time.monotonic() + LOGOUT_SEC
        while time.monotonic() < deadline:
            with contextlib.suppress(ProcessLookupError):
                os.kill(own[0], 0)
                time.sleep(0.25)
                continue
            return [f"logged out the Lane's login session{' fast' if fast else ''} {said}".strip()]
    return [f"LEFT the login session of uid {uid}: its loginwindow did not log out ({said})"]


def logout_session(uid: int, session: int, window: int, *, fast: bool) -> int:
    """In the Lane's own login session, run as root by ``launchctl asuser``, refused unless
    this process's audit session is the Lane's, ``session``: as the Lane, ask its loginwindow,
    ``window``, to log out (the Apple event ``aevt/rlgo``, addressed to that process alone),
    as the Apple menu's Log Out does without asking. A loginwindow still at its first login's
    Setup Assistant does not handle it; then, or with ``fast``, ``launchctl reboot logout``,
    which logs out the caller's session at once: measured to unload the key bag of a session
    at Setup Assistant, not that of one at its desktop."""
    libc = libsystem()
    info = ctypes.create_string_buffer(64)  # struct auditinfo_addr
    if libc.getaudit_addr(info, len(info)) != 0:
        raise Refused("getaudit_addr failed")
    auid = struct.unpack_from("<I", info.raw, 0)[0]
    asid = struct.unpack_from("<i", info.raw, 36)[0]
    if not MACOS_FIRST_UID <= uid <= MACOS_LAST_UID or auid != uid or asid != session:
        raise Refused(f"this process is in audit session {asid} of uid {auid}, not the Lane's")
    account = pwd.getpwuid(uid)
    os.setgid(account.pw_gid)
    os.initgroups(account.pw_name, account.pw_gid)
    os.setuid(uid)
    if not fast:
        answer = apple_event(window, "aevt", "rlgo")
        if answer == 0:
            print("(by loginwindow)", flush=True)
            return 0
        print(f"(loginwindow answered {answer}; at once)", flush=True)
    os.execv("/bin/launchctl", ["launchctl", "reboot", "logout"])
    return 1  # not reached


class _AEDesc(ctypes.Structure):
    _fields_ = [("descriptorType", ctypes.c_uint32), ("dataHandle", ctypes.c_void_p)]


def apple_event(pid: int, suite: str, event: str) -> int:
    """Send the Apple event ``suite``/``event`` to the process ``pid`` and wait for its
    answer: 0 once it handled it, else the error it or the Apple Event Manager gave."""

    def code(name: str) -> int:
        return int.from_bytes(name.encode(), "big")

    events = ctypes.CDLL("/System/Library/Frameworks/CoreServices.framework/CoreServices")
    desc = ctypes.POINTER(_AEDesc)
    events.AECreateDesc.argtypes = [ctypes.c_uint32, ctypes.c_void_p, ctypes.c_long, desc]
    events.AECreateAppleEvent.argtypes = [
        ctypes.c_uint32, ctypes.c_uint32, desc, ctypes.c_int16, ctypes.c_int32, desc,
    ]  # fmt: skip
    events.AESendMessage.argtypes = [desc, desc, ctypes.c_int32, ctypes.c_long]
    events.AEGetParamPtr.argtypes = [
        desc, ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_void_p, ctypes.c_long, ctypes.POINTER(ctypes.c_long),
    ]  # fmt: skip
    events.AEDisposeDesc.argtypes = [desc]
    target, message, reply = _AEDesc(), _AEDesc(), _AEDesc()
    process = ctypes.c_int32(pid)
    failed = events.AECreateDesc(code("kpid"), ctypes.byref(process), 4, ctypes.byref(target))
    if failed:
        return int(failed)
    try:
        failed = events.AECreateAppleEvent(
            code(suite), code(event), ctypes.byref(target), -1, 0, ctypes.byref(message)
        )
        if failed:
            return int(failed)
        # kAEWaitReply, for at most 20 s in ticks.
        failed = events.AESendMessage(ctypes.byref(message), ctypes.byref(reply), 3, 20 * 60)
        if failed:
            return int(failed)
        error, kind, size = ctypes.c_int32(0), ctypes.c_uint32(), ctypes.c_long()
        events.AEGetParamPtr(
            ctypes.byref(reply), code("errn"), code("long"), ctypes.byref(kind),
            ctypes.byref(error), 4, ctypes.byref(size),
        )  # fmt: skip
        return int(error.value)
    finally:
        for each in (target, message, reply):
            events.AEDisposeDesc(ctypes.byref(each))


def remove_system_key(record: dict[str, Any]) -> list[str]:
    """The key securityd wrote for the Lane's login keychain at its first login: the file of
    ``_SYSTEM_KEYS`` named by the salt of that keychain's database blob, born since the Lane
    was made. Without Full Disk Access root may not remove it (macOS 27.0), and it stays."""
    home, created = record["home"], float(record.get("created") or 0)
    keychain = Path(home) / "Library" / "Keychains" / "login.keychain-db"
    if not created or not os.path.realpath(keychain).startswith(f"{home}/"):
        return []
    try:
        descriptor = os.open(keychain, os.O_RDONLY | _NOFOLLOW)
        with os.fdopen(descriptor, "rb") as handle:
            data = handle.read(64 << 20)
    except OSError:
        return []
    at = data.find(_DB_BLOB)
    while at >= 0:
        path = f"{_SYSTEM_KEYS}/{data[at + 44 : at + 64].hex().upper()}"
        at = data.find(_DB_BLOB, at + 1)
        try:
            info = os.lstat(path)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and getattr(info, "st_birthtime", 0) >= created:
            try:
                os.unlink(path)
            except OSError as error:
                return [f"kept {path}, its keychain's key ({error.strerror})"]
            return [f"removed {path}, its keychain's key"]
    return []


def audit_session(pid: int) -> int | None:
    """The audit session a process is in, as launchd shows it."""
    shown = system("launchctl", "procinfo", str(pid)).stdout
    found = re.search(r"audit info\s+session id = (\d+)", shown)
    return int(found[1]) if found else None


def key_bag_loaded(uid: int) -> bool:
    """Whether the Secure Enclave's key store holds the user key bag of a Lane's ``uid``, by
    ``aks_get_lock_state`` of its handle ``-uid``, which only reads; an answer other than that
    it holds none counts as held. Never the handle of the caller's own session: outside a
    Lane's session it is another account's."""
    if not MACOS_FIRST_UID <= uid <= MACOS_LAST_UID:
        raise Refused(f"uid {uid} is not a Lane's")
    store = ctypes.CDLL(_KEY_STORE)
    store.aks_get_lock_state.argtypes = [ctypes.c_int32, ctypes.c_void_p]
    store.aks_get_lock_state.restype = ctypes.c_int
    state = ctypes.c_uint32()
    return store.aks_get_lock_state(-uid, ctypes.byref(state)) & 0xFFFFFFFF != _NO_KEY_BAG


def left_key_bags() -> list[int]:
    """The Lane uids whose key bag the key store has held since the Mac started with no session
    of theirs: as each logout that left one records them, and, the first time in a boot, as
    every Lane uid without an account reads, which also finds the bags of accounts removed before
    the record."""
    path, started = STATE / "key-bags", boot_time()
    with contextlib.suppress(OSError, ValueError):
        recorded = read_json(path)
        if recorded.get("boot") == started:
            return [int(uid) for uid in recorded.get("uids", [])]
    accounts = {entry.pw_uid for entry in pwd.getpwall()}
    found = [
        uid
        for uid in range(MACOS_FIRST_UID, MACOS_LAST_UID + 1)
        if uid not in accounts and key_bag_loaded(uid)
    ]
    write_json(path, {"boot": started, "uids": found})
    return found


def record_key_bag(uid: int) -> list[int]:
    """Record that ``uid`` keeps its key bag with no session until the Mac restarts: its account
    serves no later Lane, and no new account takes the uid, which would take the bag over. The
    record, this boot's."""
    left = left_key_bags()
    if uid not in left:
        left.append(uid)
        write_json(STATE / "key-bags", {"boot": boot_time(), "uids": sorted(left)})
    return left


def boot_time() -> int:
    """When the Mac started, ``kern.boottime``'s seconds."""
    shown = system("sysctl", "-n", "kern.boottime").stdout
    found = re.search(r"sec = (\d+)", shown)
    return int(found[1]) if found else 0


def uid_processes(uid: int) -> list[int]:
    """The processes whose effective or real uid is ``uid``."""
    listed = system("ps", "-axo", "uid=,ruid=,pid=").stdout
    return [
        int(words[2])
        for words in (line.split() for line in listed.splitlines())
        if len(words) == 3 and str(uid) in words[:2]
    ]


def uid_process_names(uid: int) -> set[str]:
    listed = system("ps", "-axo", "uid=,comm=").stdout
    names = set()
    for line in listed.splitlines():
        owner, _, command = line.strip().partition(" ")
        if owner == str(uid):
            names.add(command.strip().rsplit("/", 1)[-1])
    return names


def forget_login_macos(name: str) -> list[str]:
    """loginwindow's records of a Lane's login, by name: its recent users, first logins and
    sessions on the console."""
    with loginwindow_lock():
        return _forget_login(name)


def _forget_login(name: str) -> list[str]:
    preferences, write = _loginwindow()
    done = []
    recent = preferences.get("RecentUsers")
    if isinstance(recent, list) and name in recent:
        remaining = [each for each in recent if each != name]
        if remaining:
            preferences["RecentUsers"] = remaining
        else:
            preferences.pop("RecentUsers")
        done.append("removed it from loginwindow's recent users")
    account = preferences.get("AccountInfo")
    for key in ("FirstLogins", "OnConsole"):
        entries = account.get(key) if isinstance(account, dict) else None
        if isinstance(entries, dict) and name in entries:
            entries.pop(name)
            done.append(f"removed loginwindow AccountInfo:{key}:{name}")
    if done:
        write(preferences)
    return done


def sweep_uids(uids: list[int], keep: list[str] | None = None) -> list[str]:
    """Remove every entry the ``uids`` own on the Data volume, deepest first, each by
    ``lstat`` and owner, a link removed and never followed, but below the paths of ``keep`` and
    containermanagerd's own records. A directory holding another account's file is left; SIP
    keeps the skeletons of the uids' ``/private/var/folders``, which are counted, not listed.
    Apple's Trial store keeps its assets, given to root, and its references to them as a Lane,
    links into the Lane's home in directories of the Lane's group, go with that home.
    Elsewhere, another account's entry of a Lane's group, a Lane's group being its uid, is
    given to wheel."""
    if not uids:
        return []
    expression: list[str] = []
    for uid in uids:
        expression += [*(["-o"] if expression else []), "-user", str(uid), "-o", "-group", str(uid)]
    pruned: list[str] = []
    for path in [_CONTAINER_RECORDS, *(keep or [])]:
        pruned += [*(["-o"] if pruned else []), "-path", f"{DATA_VOLUME}{path}"]
    skip = ["(", *pruned, ")", "-prune", "-o"] if pruned else []
    found = subprocess.run(
        ["/usr/bin/find", DATA_VOLUME, "-xdev", *skip, "(", *expression, ")", "-print0"],
        capture_output=True,
        check=False,
    ).stdout.split(b"\0")
    # Deepest first, as -prune rules out find's own -depth.
    found.sort(key=lambda raw: raw.count(b"/"), reverse=True)
    removed, kept, given, folders = 0, [], 0, 0
    grouped: list[str] = []
    owners = set(uids)
    for raw in filter(None, found):
        path = os.fsdecode(raw)
        try:
            info = os.lstat(path)
        except OSError:
            continue
        mine, group = info.st_uid in owners, info.st_gid in owners
        try:
            if path.startswith(_TRIAL) and (mine or group):
                if stat.S_ISLNK(info.st_mode) and not os.path.exists(path):
                    os.unlink(path)  # a reference into the Lane's home, gone with it
                    removed += 1
                else:
                    os.lchown(path, 0, 0)
                    given += 1
                continue
            if not mine:
                if group:
                    # Made by another account where the Lane's group was inherited: a later
                    # Lane of that gid would share it.
                    os.lchown(path, -1, 0)
                    grouped.append(path.removeprefix(DATA_VOLUME))
                continue
        except OSError as error:
            kept.append(f"LEFT {path.removeprefix(DATA_VOLUME)} ({error.strerror})")
            continue
        try:
            if stat.S_ISDIR(info.st_mode):
                os.rmdir(path)
            else:
                os.unlink(path)
            removed += 1
        except OSError as error:
            if path.startswith(f"{DATA_VOLUME}/private/var/folders/"):
                folders += 1
            else:
                kept.append(f"LEFT {path.removeprefix(DATA_VOLUME)} ({error.strerror})")
    done = [f"swept uids {' '.join(map(str, uids))}: removed {removed}"]
    if given:
        done.append(f"gave {given} Trial store entries to root")
    if grouped:
        shown = ", ".join(grouped[:5]) + (" ..." if len(grouped) > 5 else "")
        done.append(f"gave {len(grouped)} entries of the Lanes' groups to wheel: {shown}")
    if folders:
        done.append(f"kept {folders} entries in /private/var/folders, which SIP protects")
    return done + kept[:40]


class _Timeval(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_int32)]


class _Utmpx(ctypes.Structure):
    _fields_ = [
        ("ut_user", ctypes.c_char * 256), ("ut_id", ctypes.c_char * 4),
        ("ut_line", ctypes.c_char * 32), ("ut_pid", ctypes.c_int32), ("ut_type", ctypes.c_short),
        ("ut_tv", _Timeval), ("ut_host", ctypes.c_char * 256), ("ut_pad", ctypes.c_uint32 * 16),
    ]  # fmt: skip


def end_login_records(names: list[str]) -> list[str]:
    """End the login records (utmpx) of these accounts whose process is gone: a session that
    ``launchctl bootout`` ended never writes its own, and ``who`` lists it until a reboot."""
    user_process, dead_process = 7, 8
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    libc.getutxent.restype = ctypes.POINTER(_Utmpx)
    libc.pututxline.restype = ctypes.POINTER(_Utmpx)
    libc.pututxline.argtypes = [ctypes.POINTER(_Utmpx)]
    wanted = {name.encode() for name in names}
    stale = []
    libc.setutxent()
    while entry := libc.getutxent():
        record = entry.contents
        if record.ut_type != user_process or record.ut_user not in wanted:
            continue
        try:
            os.kill(record.ut_pid, 0)
            continue
        except ProcessLookupError:
            pass
        except PermissionError:
            continue
        copy = _Utmpx()
        ctypes.memmove(ctypes.byref(copy), ctypes.byref(record), ctypes.sizeof(_Utmpx))
        stale.append(copy)
    libc.endutxent()
    done = []
    for record in stale:
        record.ut_type = dead_process
        now = time.time()
        record.ut_tv = _Timeval(int(now), int(now % 1 * 1e6))
        libc.setutxent()
        if libc.pututxline(ctypes.byref(record)):
            done.append(
                f"ended {record.ut_user.decode()}'s login record on {record.ut_line.decode()}"
            )
        libc.endutxent()
    return done


def console_back(recorded: int | None, *, after: int | None = None) -> list[str]:
    """``/dev/console``, which a Lane's login takes, back to the account on the console when
    its owner is an account that no longer exists, or ``after``, a Lane account just logged out:
    the session there, else ``recorded``."""
    owner = os.stat("/dev/console").st_uid
    if owner == 0 or (owner != after and dscl_uid_exists(owner)):
        return []
    shown = subprocess.run(
        ["/usr/sbin/scutil"],
        input="show State:/Users/ConsoleUser\n",
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    on_console = None
    for block in shown.split("}"):
        if "kCGSSessionOnConsoleKey : TRUE" in block:
            found = re.search(r"kCGSSessionUserIDKey : (\d+)", block)
            on_console = int(found[1]) if found else None
    uid = on_console if on_console is not None else recorded
    if uid is None or uid == owner or not dscl_uid_exists(uid):
        return [f"LEFT /dev/console owned by uid {owner}"]
    group = pwd.getpwuid(uid).pw_gid
    os.chown("/dev/console", uid, group)
    return [f"gave /dev/console back to uid {uid} (it was uid {owner}'s)"]


def dscl_uid_exists(uid: int) -> bool:
    return bool(system("dscl", ".", "-search", "/Users", "UniqueID", str(uid)).stdout.strip())


# --- requests ------------------------------------------------------------------------------


def status() -> dict[str, Any]:
    cpus, memory_mb = machine()
    return {
        "identity": installed_identity(),
        "root": str(ROOT),
        "versions": versions(),
        "lanes": lanes(),
        "runs": live_runs(),
        "cpus": cpus,
        "memory_mb": memory_mb,
        "desktop_mb": desktop_mb(0) or None,
    }


def join(identity: str, token: str) -> dict[str, Any]:
    """Begin a Run on the framework of ``identity``, installed already."""
    found = installed_identity()
    if found != identity:
        raise Refused(f"{ROOT} holds framework {found or 'unrecorded'}, not {identity}")
    return begin(identity, token)


def leave(token: str) -> dict[str, Any]:
    """End a Run: its token goes, the Lanes of this Run and of Runs that ended unannounced
    go unless kept, and once no Lane is left what Lanes left is swept. The framework stays."""
    done: list[str] = []
    with machine_lock(False):
        if not STATE.is_dir():
            return {"done": ["no framework installed"]}
        (RUNS / token).unlink(missing_ok=True)
        done.extend(end_runs())
        if not lanes():
            done.extend(sweep())
    return {"done": done}


def discard(lane_id: str) -> dict[str, Any]:
    """Tear down a Lane by its id, kept or not; once no Lane is left, what Lanes left is
    swept."""
    done = teardown(lane_id)
    with machine_lock(False):
        if STATE.is_dir() and not lanes():
            done.extend(sweep())
    return {"done": done}


def uninstall_station() -> dict[str, Any]:
    """Remove every framework version and put back what the machine's record says, once no
    live Run and no kept Lane uses the machine. The Lanes of Runs that ended unannounced, as
    when the Host lost the machine, go first."""
    with machine_lock(False):
        if not STATE.is_dir():
            return {"done": ["no framework installed"]}
        if alive := live_runs():
            raise Refused(f"{len(alive)} Runs are using the machine; let them end first")
        done = end_runs()
        if present := lanes():
            raise Refused(
                f"{len(present)} kept Lanes are on the machine; destroy them with "
                "`orbit sandbox destroy` first"
            )
        return {"done": [*done, *uninstall(teardown_left=False)]}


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
    commands.add_parser("service")
    commands.add_parser("secret").add_argument("--id", required=True)
    starting = commands.add_parser("start")
    starting.add_argument("--id", required=True)
    starting.add_argument("--wait-sec", type=float, default=120)
    commands.add_parser("leave").add_argument("--run", required=True)
    commands.add_parser("status")
    commands.add_parser("uninstall")
    logging_out = commands.add_parser("logout-session")
    for option in ("--uid", "--session", "--window"):
        logging_out.add_argument(option, type=int, required=True)
    logging_out.add_argument("--fast", action="store_true")
    for name in ("lane", "keep", "teardown", "discard", "measure", "logout"):
        commands.add_parser(name).add_argument("--id", required=True)
    creating = commands.add_parser("create")
    creating.add_argument("--id", required=True)
    creating.add_argument("--run", required=True)
    creating.add_argument("--episode", required=True)
    for option in ("--cpus", "--memory-mb", "--desktop-mb", "--lanes", "--tasks-max"):
        creating.add_argument(option, type=int, required=True)
    args = parser.parse_args(argv)
    if sys.platform == "win32":
        if args.command == "service":
            return run_service()
        if not ctypes.windll.shell32.IsUserAnAdmin():
            print("stationctl runs as an elevated administrator", file=sys.stderr)
            return 2
        enable_privileges()
    elif os.geteuid() != 0:
        print("stationctl runs as root", file=sys.stderr)
        return 2
    else:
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
        elif args.command == "secret":
            result = read_json(LANE_DIRS / args.id / "secret.json") if lane(args.id) else None
        elif args.command == "start":
            result = start_windows(args.id, args.wait_sec)
        elif args.command == "keep":
            result = keep(args.id)
        elif args.command == "teardown":
            result = {"done": teardown(args.id)}
        elif args.command == "discard":
            result = discard(args.id)
        elif args.command == "measure":
            result = measure(args.id)
        elif args.command == "logout":
            result = logout_lane_macos(args.id)
        elif args.command == "uninstall":
            result = uninstall_station()
        elif args.command == "logout-session":
            return logout_session(args.uid, args.session, args.window, fast=args.fast)
        else:
            # It waits for as long as its caller's session lasts, which its input says.
            ended = threading.Event()
            threading.Thread(target=wait_for_end, args=(ended,), daemon=True).start()
            result = create(
                args.id,
                token=args.run,
                episode=args.episode,
                cpus=args.cpus,
                memory_mb=args.memory_mb,
                desktop_default_mb=args.desktop_mb,
                most=args.lanes,
                tasks_max=args.tasks_max,
                ended=ended,
            )
    except Refused as refused:
        print(json.dumps({"refused": str(refused)}), flush=True)
        return 3
    print(json.dumps(result), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
