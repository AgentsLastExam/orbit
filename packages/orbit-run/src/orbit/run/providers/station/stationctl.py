"""Orbit's program on a Station: the framework's record, its Lanes and their removal.

The station Provider runs this file as root, or on Windows as the elevated administrator, on
the framework's own Python, from the framework directory it installed
(``<root>/stationctl.py``); on Windows it is also the launcher service ``OrbitStation``
(``service``). It is standard library only and imports nothing of the engine's, since it runs
on the machine rather than on the Host.

* **Record.** ``install`` notes, in ``<root>/state``, which only the administrator reads,
  everything a Run changes that is not a Lane's alone (``record_linux``, ``record_windows``,
  ``record_macos``): on Linux the account databases' backup copies, the system services that
  run, the names in the system's state directories and the counters a Lane advances; on
  Windows LogonUI's last account, what Remote Desktop makes per session and the services a
  sign-in changes; on macOS the login window's preferences, the first-login marker, the
  console's owner and at's counter.
  ``uninstall`` puts back what the record says and reports what else appeared.
* **Runs.** Every Run that uses the machine registers a token and holds a lock on it for as
  long as it runs (``hold``); a token nobody holds, older than ``RUN_GRACE_SEC``, is a Run
  that ended without saying so. ``leave`` ends a Run, removes the Lanes such Runs left that
  were not kept, and uninstalls the framework once no Run and no Lane is left.
* **Lanes.** ``create`` admits a Lane while the machine and the Run's ``--lanes`` have room
  for it, else exits with ``BUSY``; it makes a fresh account that is never reused and what its
  system's Lanes need beside it: on Linux its runtime directory, X cookie, cgroup slice and
  mount namespace; on Windows Remote Desktop access, a password, a loopback address and a
  guestd port and token; on macOS Screen Sharing access, a password, a Python of its own and
  a loopback alias. ``teardown`` removes one and everything it left, in an order each step of
  which exists because a residue was measured.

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
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

if sys.platform == "win32":
    import msvcrt
    import ntpath
    import threading
    import traceback
    import winreg
    from ctypes import wintypes as w
else:
    import fcntl
    import pwd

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
    directory, which exists before the framework does and outlives it, or on Windows the
    named mutex ``MUTEX``, so taking it leaves nothing behind. ``held`` when the caller took
    it already, as the installer does."""
    if held:
        yield
        return
    if sys.platform == "win32":
        with windows_mutex():
            yield
        return
    descriptor = os.open(ROOT.parent, os.O_RDONLY | os.O_DIRECTORY)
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
        try:
            descriptor = open_lockable(path)
        except OSError:
            continue  # gone meanwhile
        try:
            held = not lock_file(descriptor, exclusive=True, wait=False)
        finally:
            os.close(descriptor)  # and with it the lock it had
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
    """Record the machine as it is before the framework's first Lane; the framework's files
    are unpacked already. Called under the machine lock."""
    for directory in (STATE, LANES, RUNS, STATE / "etc"):
        directory.mkdir(mode=0o700, exist_ok=True)
    if sys.platform == "win32":
        LANE_DIRS.mkdir(mode=0o700, exist_ok=True)
        record_machine()
        install_windows()
    else:
        os.chmod(ROOT, 0o755)
        os.chmod(ROOT / "guestd", 0o700)
        record_machine()
        if sys.platform == "darwin":
            # Each Lane's directory is its group's to enter: its own Python and its screen relay.
            LANE_DIRS.mkdir(mode=0o711, exist_ok=True)
            install_macos()
        else:
            LANE_DIRS.mkdir(mode=0o700, exist_ok=True)
            install_linux()
    if made_parent:
        (STATE / "created-parent").write_text(made_parent + "\n")
    (STATE / "identity").write_text(identity + "\n")
    register_run(token)
    return status()


def install_linux() -> None:
    """The mountpoints of the paths each Lane's mount namespace makes its own."""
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
    """What the Run's Lanes will change that is not theirs alone (``record_linux``,
    ``record_windows``, ``record_macos``)."""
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
    if sys.platform == "win32":
        done.extend(uninstall_windows())
        # This program's own Python is in the framework's directory: all of it but that
        # goes now, and the caller removes the rest once this program has ended.
        for entry in sorted(ROOT.iterdir()):
            if entry.name != "python":
                remove_windows_tree(str(entry))
        (ROOT / "uninstalled").write_text("")
        done.append(f"left {ROOT} for its removal once stationctl has ended")
        return done
    if sys.platform.startswith("linux"):
        done.extend(restore_linux())
    elif sys.platform == "darwin":
        done.extend(restore_macos())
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
    if sys.platform == "win32":
        return machine_windows()
    cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count()
    memory = 0
    if sys.platform == "darwin":
        memory = int(run("sysctl", "-n", "hw.memsize").stdout.strip() or 0) >> 20
    else:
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


def fresh_uid(taken: list[int], first: int = FIRST_UID, last: int = LAST_UID) -> int:
    """The uid after every account of the Lane range and every earlier Lane of this install:
    a Lane's uid is never reused, so nothing an earlier one left is ever a later one's."""
    uid = max([first - 1, *(each for each in taken if first <= each <= last)]) + 1
    if uid > last:
        raise Refused("no Lane uid is left; uninstall the framework to start the range again")
    return uid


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
        if sys.platform == "win32":
            record = create_windows(lane_id, present)
        elif sys.platform == "darwin":
            record = create_macos(lane_id)
        else:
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


# --- Windows: the system's interfaces -------------------------------------------------------
#
# A Windows Lane is a fresh local account allowed to sign in over Remote Desktop, whose desktop
# session the Host opens with its RDP client. Its guestd runs as SYSTEM in that session and its
# Cua Driver as the Lane, each in a job object, which only a SYSTEM process can start and hold:
# the launcher service ``OrbitStation`` (this program's ``service`` mode, LocalSystem, demand
# start), which the administrator's ``stationctl`` reaches over ``PIPE``. Everything else runs
# in the administrator's own elevated session. What the Lanes change outside their accounts,
# Windows' own per-session and per-account records, is recorded at install and put back at the
# end; ``teardown_windows`` says, step by step, what a Lane leaves without each.

#: The launcher service and its pipe, which SYSTEM and Administrators alone may open.
SERVICE = "OrbitStation"
PIPE = r"\\.\pipe\orbit-station"
PIPE_SDDL = "D:P(A;;GA;;;SY)(A;;GA;;;BA)"
#: The machine-wide lock of every change to the framework and its Lanes.
MUTEX = "Global\\OrbitStation"
#: Directories of the framework's own that only SYSTEM and Administrators may enter.
PRIVATE_SDDL = "O:BAD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
#: Directories of the framework's own that every account may also read and run: the Python
#: and Cua Driver the agent's desktop tools run on.
SHARED_SDDL = "O:BAD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;0x1200a9;;;BU)"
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
#: leaves: keys named by the SID (or ``<SID>_...``) below these (HKLM); ``*`` is one level of
#: any name (Winlogon's per-session keys).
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
)
#: Values named by the SID.
SID_NAMED_VALUES = (
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\NetCache\PurgeAtNextLogoff",
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\Authentication\LogonUI\UserTileRemote",
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\Appx\PackageRepair",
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
    for parent in SID_NAMED_KEYS:
        parents = (
            [parent[:-2] + "\\" + child for child in _key_names(parent[:-2])]
            if parent.endswith("\\*")
            else [parent]
        )
        for each in parents:
            for child in _key_names(each):
                name, mine = child.casefold(), sid.casefold()
                if name == mine or name.startswith(mine + "_") or name.endswith("_" + mine):
                    delete_key_tree(each + "\\" + child)
                    removed.append(each + "\\" + child)
    for path in SID_NAMED_VALUES:
        for name, _, _ in _key_values(path):
            if name.casefold() == sid.casefold():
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
                "Orbit Station launcher",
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


def start_service() -> None:
    """Start the launcher unless it runs, and wait for its pipe."""
    if service_state(SERVICE) != 4:
        with service_handle(SERVICE, 0x10) as service:  # START
            if service is None:
                raise Refused(f"the service {SERVICE} is not installed")
            started = win().advapi.StartServiceW(service, 0, None)
            if not started and ctypes.get_last_error() != 1056:  # ALREADY_RUNNING
                raise ctypes.WinError(ctypes.get_last_error())
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if os.path.exists(PIPE):
            return
        time.sleep(0.2)
    raise Refused(f"the service {SERVICE} did not open {PIPE}")


def delete_service() -> list[str]:
    done = []
    if stop_service(SERVICE):
        done.append(f"stopped {SERVICE}")
    with service_handle(SERVICE) as service:
        if service is not None and win().advapi.DeleteService(service):
            done.append(f"deleted service {SERVICE}")
    deadline = time.monotonic() + 30
    while service_state(SERVICE) is not None and time.monotonic() < deadline:
        time.sleep(0.25)
    return done


def call(request: dict[str, Any], *, start: bool = True) -> dict[str, Any]:
    """One request to the launcher, over its pipe; its answer, or ``Refused``."""
    if start:
        start_service()
    deadline = time.monotonic() + 30
    while True:
        try:
            stream = open(PIPE, "r+b", buffering=0)  # noqa: SIM115 - closed below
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
        raise Refused(f"{SERVICE} {request.get('op')}: {answer.get('error', 'no answer')}")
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
                    str(ROOT),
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


def machine_windows() -> tuple[int, int]:
    status_now = MEMORYSTATUSEX()
    status_now.length = ctypes.sizeof(MEMORYSTATUSEX)
    check(win().kernel.GlobalMemoryStatusEx(ctypes.byref(status_now)))
    return int(os.cpu_count() or 1), int(status_now.total_physical >> 20)


def record_windows() -> None:
    """What Lanes change outside their accounts, as it is before the first one: LogonUI's
    last account, the per-session keys and devices Remote Desktop makes, the start types and
    states of the services a sign-in changes, the lock screen's cached files, and which of
    the engine's directories the machine had."""
    code, said = powershell("pnp-list")
    if code:
        raise Refused(f"could not list the machine's devices: {said[-500:]}")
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
        "absent": [path for path in ENGINE_DIRS if not os.path.lexists(path)],
        "session_values": session_values(),
    }
    write_json(STATE / "windows.json", state)


def restore_windows() -> list[str]:
    """Put back what the Lanes changed outside their accounts, once none is left."""
    state, done = recorded(), []
    if changed := restore_logonui():
        done.append(f"restored LogonUI's {changed}")
    for name, want in (state.get("services") or {}).items():
        have = _start_type(name)
        if want and have != want:
            mode = {2: "delayed-auto" if want[1] else "auto", 3: "demand", 4: "disabled"}
            if want[0] in mode:
                run(
                    os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "sc.exe"),
                    "config",
                    name,
                    "start=",
                    mode[want[0]],
                )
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
    done.extend(f"removed {key}" for key in session_registry_sweep(state))
    done.extend(restore_session_values(state.get("session_values") or {}))
    for name, sid in (
        read_json(STATE / "torn-down.json") if (STATE / "torn-down.json").exists() else []
    ):
        found = registry_residue(sid)
        done.extend(
            f"removed {path} (left by {name} after its teardown)" for path in found["removed"]
        )
    for path in state.get("absent") or []:
        if os.path.lexists(path):
            remove_windows_tree(path)
            done.append(f"removed {path}")
    return done


def install_windows() -> None:
    """The framework's own directories, the launcher service and the record."""
    make_private(str(ROOT))
    for directory in (STATE, LANES, RUNS, LANE_DIRS, ROOT / "guestd"):
        make_private(str(directory))
    for directory in (ROOT / "python", ROOT / "cua-driver"):
        make_private(str(directory), SHARED_SDDL)
    record_windows()
    if service_state(SERVICE) is not None:
        raise Refused(f"a service {SERVICE} exists already")
    install_service()
    start_service()


def uninstall_windows() -> list[str]:
    """The launcher goes, and the record is put back. The framework's directory goes last,
    once nothing runs from it: the caller removes it (``uninstalled``), since this program's
    own Python is in it."""
    done = delete_service()
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        left = [
            each
            for each in processes()
            if image_of(each["pid"]).casefold().startswith(str(ROOT).casefold() + "\\")
            and each["pid"] != os.getpid()
        ]
        if not left:
            break
        for each in left:
            kill(each["pid"])
        time.sleep(0.5)
    done.extend(restore_windows())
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


def stage_root_windows(lane_id: str) -> str:
    return str(LANE_DIRS / lane_id / "stage")


def start_windows(lane_id: str, wait_sec: float) -> dict[str, Any]:
    """Once the Host's client has signed the Lane in, its guestd and Cua Driver in its
    session, unless they run there already: guestd as SYSTEM on the Lane's own loopback
    address and port, with the Lane's token, its framework's variables naming the Lane's own
    directories, held with its desktop's shell to the Lane's memory and CPUs."""
    record = lane(lane_id)
    if record is None:
        raise Refused(f"no Lane {lane_id} on this machine")
    deadline = time.monotonic() + wait_sec
    while session_of(record["user"]) is None:
        if time.monotonic() > deadline:
            raise Refused(f"{record['user']} has no desktop session after {wait_sec:g}s")
        time.sleep(0.5)
    own = LANE_DIRS / lane_id
    python = str(ROOT / "python" / "python.exe")
    command = subprocess.list2cmdline([
        python, "-I", "-S", str(ROOT / "guestd" / "main.py"),
        "--tcp", f"{record['address']}:{record['port']}", "--token-file", str(own / "token"),
    ])  # fmt: skip
    pipe = rf"\\.\pipe\orbit-cua-driver-{record['user']}"
    total_cpus, _ = machine_windows()
    env = {
        "ORBIT_AGENT_USER": record["user"],
        "ORBIT_AGENT_SUDO": "0",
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
            "memory_mb": int(record["memory_mb"]) + int(record["overhead_mb"]),
            "cpu_percent": 100.0 * int(record["cpus"]) / total_cpus,
        }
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

    step(
        "ended its guestd and Cua Driver",
        lambda: call({"op": "stop", "id": record["id"]})["stopped"],
    )
    step("deleted its stored credentials", lambda: call({"op": "purge", "user": name})["deleted"])
    disabled = ctypes.c_ulong(0x2 | 0x1)  # ACCOUNTDISABLE | SCRIPT
    api.netapi.NetUserSetInfo(None, name, 1008, ctypes.byref(disabled), None)
    signed_out = step("signed out of sessions", sign_out, name) or []
    if sid:
        step("ended its processes", end_processes, sid)
        step("its registry hive", wait_for_unload, sid)
    try:
        seen = call({"op": "seen", "sid": sid}, start=False)["seen"] if sid else {}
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
        write_json(STATE / "torn-down.json", [*torn, [name, sid]])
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
#: Station a link to the framework's own, made at install where nothing is.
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
#: How long after an account's removal system daemons were measured to bring back its
#: background domain and launchd's file of it (``distnoted``, ``mds``): the uninstall's last
#: pass over every Lane uid waits that long after the last teardown.
SETTLE_SEC = 120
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


def install_macos() -> None:
    """The framework's Python where the engine names it, unless something is there, and the
    verifier directory's parents where they are absent."""
    made: list[str] = []
    if not os.path.lexists(MACOS_FRAMEWORK_PYTHON):
        os.symlink(ROOT / "python", MACOS_FRAMEWORK_PYTHON)
        made.append(MACOS_FRAMEWORK_PYTHON)
    elif os.path.realpath(MACOS_FRAMEWORK_PYTHON) != str(ROOT / "python"):
        raise Refused(f"{MACOS_FRAMEWORK_PYTHON} exists and is not this framework's Python")
    write_json(STATE / "links", made)
    created = []
    for path in (Path(MACOS_VERIFIER_PARENT).parent, Path(MACOS_VERIFIER_PARENT)):
        if not os.path.lexists(path):
            path.mkdir(mode=0o755)
            created.append(str(path))
    write_json(STATE / "mountpoints", created)


def record_macos() -> None:
    """What a Lane changes outside the Lane: the login window's last user and its count of
    sessions, the first-login marker, the console's owner, ``at``'s counter and lock."""
    exported = STATE / "loginwindow.plist"
    system("defaults", "export", _LOGINWINDOW, str(exported))
    seq = Path(_AT_JOBS) / ".SEQ"
    if seq.exists():
        shutil.copy2(seq, STATE / "at.SEQ")
    write_json(
        STATE / "macos",
        {
            "mini_setup": os.path.lexists(_MINI_SETUP),
            "console_owner": os.stat("/dev/console").st_uid,
            "at_files": [name for name in _AT_FILES if os.path.lexists(f"{_AT_JOBS}/{name}")],
        },
    )


def restore_macos() -> list[str]:
    done: list[str] = []
    torn = torn_lanes()
    if torn:
        # Daemons bring back what they keep of a removed account a minute or two later.
        last = max(when for _, when in torn)
        time.sleep(max(0.0, last + SETTLE_SEC - time.time()))
        uids = sorted({uid for uid, _ in torn})
        for uid in uids:
            done.extend(end_account_macos(uid))
        done.extend(sweep_uids(uids))
    done.extend(restore_loginwindow())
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
    for path in read_json(STATE / "links"):
        if os.path.islink(path):
            os.unlink(path)
            done.append(f"removed {path}")
    aliases = re.findall(r"inet (127\.79\.\d+\.\d+)", system("ifconfig", "lo0").stdout)
    for address in aliases:
        system("ifconfig", "lo0", "-alias", address)
        done.append(f"removed loopback address {address}")
    return done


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


def create_macos(lane_id: str) -> dict[str, Any]:
    """The account, under the machine lock: the directory's uids and groups are every Lane's.
    A standard account with a private group and a random password only root keeps."""
    name = f"orbit_{lane_id}"
    if dscl_value(f"/Users/{name}", "UniqueID") is not None:
        raise Refused(f"an account {name} exists already")
    earlier = [int(uid) for uid in (STATE / "lane-uids").read_text().split()]
    listed = system("dscl", ".", "-list", "/Users", "UniqueID").stdout.split()
    listed += system("dscl", ".", "-list", "/Groups", "PrimaryGroupID").stdout.split()
    taken = [int(word) for word in listed if word.lstrip("-").isdigit()]
    uid = fresh_uid(taken + earlier, MACOS_FIRST_UID, MACOS_LAST_UID)
    with open(STATE / "lane-uids", "a") as handle:
        handle.write(f"{uid}\n")
    password = "".join(
        secrets.choice("abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789")
        for _ in range(28)
    )
    record = {
        "id": lane_id,
        "user": name,
        "uid": uid,
        "gid": uid,
        "home": f"/Users/{name}",
        "display": 0,
        "slice": "",
        "address": gateway_address(uid, MACOS_FIRST_UID),
    }
    own = LANE_DIRS / lane_id
    own.mkdir(mode=0o750)
    try:
        (own / "stage").mkdir(mode=0o700)
        descriptor = os.open(own / "password", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            handle.write(password + "\n")
        system("dseditgroup", "-o", "create", "-i", str(uid), "-r", f"Orbit Lane {name}", name,
               check=True)  # fmt: skip
        add_user_macos(name, uid, password)
        if dscl_value(f"/Users/{name}", "UniqueID") != str(uid):
            raise Refused(f"sysadminctl did not make {name} with uid {uid}")
        if dscl_value(f"/Users/{name}", "PrimaryGroupID") != str(uid):
            system("dscl", ".", "-create", f"/Users/{name}", "PrimaryGroupID", str(uid),
                   check=True)  # fmt: skip
        os.chown(own, 0, uid)
    except BaseException:
        for line in teardown_macos(record):
            say(line)
        remove_tree(own)
        raise
    return record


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


def prepare_macos(record: dict[str, Any]) -> None:
    """What a Lane has besides its account: its home, private and ready for a first login
    without most of Setup Assistant; access to Screen Sharing; its own copy of the
    framework's Python, an APFS clone; and its own loopback address."""
    name, uid, gid, home = record["user"], int(record["uid"]), int(record["gid"]), record["home"]
    if not os.path.isdir(home):
        system("createhomedir", "-c", "-u", name)
    if os.path.islink(home) or not os.path.isdir(home):
        raise Refused(f"{name}'s home {home} is not a directory")
    system("chown", "-R", f"{uid}:{gid}", home, check=True)
    os.chmod(home, 0o700)
    system("dseditgroup", "-o", "edit", "-a", name, "-t", "user", "com.apple.access_screensharing",
           check=True)  # fmt: skip
    version = system("sw_vers", "-productVersion").stdout.strip()
    build = system("sw_vers", "-buildVersion").stdout.strip()
    platform = system("ioreg", "-rd1", "-c", "IOPlatformExpertDevice").stdout
    hardware = re.search(r'"IOPlatformUUID" = "([^"]+)"', platform)
    own = LANE_DIRS / record["id"]
    child = os.fork()
    if child == 0:
        try:
            os.setgid(gid)
            os.initgroups(name, gid)
            os.setuid(uid)
            os.umask(0o077)
            preferences = Path(home) / "Library" / "Preferences"
            (preferences / "ByHost").mkdir(parents=True, exist_ok=True)
            setup = {key: True for key in _SEEN}
            setup.update({key: version for key in _SEEN_VERSIONS})
            setup.update(LastSeenBuddyBuildVersion=build, MiniBuddyShouldLaunchToResumeSetup=False)
            (preferences / "com.apple.SetupAssistant.plist").write_bytes(plistlib.dumps(setup))
            # No screen saver and no password to wake: nobody could unlock the Lane.
            if hardware:
                byhost = preferences / "ByHost" / f"com.apple.screensaver.{hardware[1]}.plist"
                byhost.write_bytes(plistlib.dumps({"idleTime": 0}))
            saver = preferences / "com.apple.screensaver.plist"
            saver.write_bytes(plistlib.dumps({"askForPassword": 0}))
            for directory in (Path(home) / ".orbit" / "run", Path(home) / ".orbit" / "log"):
                directory.mkdir(parents=True, exist_ok=True)
            os.symlink(own / "screen.sock", Path(home) / ".orbit" / "run" / "screen.sock")
            os._exit(0)
        except BaseException as error:
            print(f"preparing the Lane's home: {error}", file=sys.stderr, flush=True)
            os._exit(1)
    _, status_code = os.waitpid(child, 0)
    if status_code:
        raise Refused(f"could not prepare {name}'s home")
    system("dsmemberutil", "flushcache")
    # The framework's Python as the Lane's own, whose packages its verification may add to
    # without another Lane seeing them: on APFS a clone, which copies no data.
    system("cp", "-c", "-R", str(ROOT / "python"), str(own / "python"), check=True)
    (own / "bin").mkdir()
    for alias in ("python3", "python3.12"):
        os.symlink("../python/bin/python3", own / "bin" / alias)
    system("ifconfig", "lo0", "alias", record["address"], "up", check=True)


def teardown_macos(record: dict[str, Any]) -> list[str]:
    """Order matters: first the screen relay, whose reconnection would sign the Lane in
    again; then the account's sessions, which loginwindow ends, and every process of its uid;
    then its crontab, and its group memberships while it still resolves; then the account, its
    home and group, what loginwindow keeps of it and its loopback alias; then whatever its uid
    still owns anywhere; then, once daemons have brought them back, its processes and
    launchd's records again, its login records and the console's owner."""
    name, uid = record["user"], int(record["uid"])
    own = LANE_DIRS / record["id"]
    done: list[str] = []
    try:
        relay = int((own / "screen.pid").read_text().strip())
        shown = system("ps", "-p", str(relay), "-o", "command=").stdout
        if "screen.py" in shown and str(own) in shown:
            os.kill(relay, signal.SIGKILL)
            done.append("stopped the screen relay")
    except (OSError, ValueError):
        pass
    done.extend(end_account_macos(uid))
    if left := uid_processes(uid):
        done.append(f"PROCESSES REMAIN: {' '.join(map(str, left))}")
    # Scheduled work kept by name, which needs the account to read.
    if system("crontab", "-r", "-u", name).returncode == 0:
        done.append("removed crontab")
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
    home = record["home"]
    if os.path.lexists(home) and home == f"/Users/{name}":
        remove_tree(Path(home))
        done.append(f"removed {home}")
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
    system("ifconfig", "lo0", "-alias", record["address"])
    with open(STATE / "torn-lanes", "a") as handle:
        handle.write(f"{uid} {time.time():.0f}\n")
    done.extend(sweep_uids([uid]))
    with contextlib.suppress(OSError):
        os.rmdir(f"/private/var/db/mds/messages/{uid}")
    # Daemons bring the background domain and launchd's file back moments later.
    time.sleep(2)
    done.extend(end_account_macos(uid))
    done.extend(end_login_records([name]))
    done.extend(console_back(None))
    return done


def end_account_macos(uid: int) -> list[str]:
    """End every session and process of ``uid`` and remove what launchd keeps of it."""
    done = []
    if system("launchctl", "bootout", f"gui/{uid}").returncode == 0:
        done.append(f"logged out gui/{uid}")
    for _ in range(40):
        if "loginwindow" not in uid_process_names(uid):
            break
        time.sleep(0.5)
    system("launchctl", "bootout", f"user/{uid}")
    killed = 0
    for _ in range(30):
        found = uid_processes(uid)
        if not found:
            break
        for pid in found:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
        killed += len(found)
        time.sleep(0.3)
    if killed:
        done.append(f"killed {killed} processes of {uid}")
    for kind in ("disabled", "loginitems"):
        path = Path(_LAUNCHD_DB) / f"{kind}.{uid}.plist"
        if os.path.lexists(path):
            path.unlink()
            done.append(f"removed {path}")
    return done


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


def sweep_uids(uids: list[int]) -> list[str]:
    """Remove every entry the ``uids`` own on the Data volume, deepest first, each by
    ``lstat`` and owner, a link removed and never followed. A directory holding another
    account's file is left; Apple's Trial store keeps its assets, given to root; SIP keeps the
    skeletons of the uids' ``/private/var/folders``, which are counted, not listed."""
    if not uids:
        return []
    expression: list[str] = []
    for uid in uids:
        expression += [*(["-o"] if expression else []), "-user", str(uid)]
    found = subprocess.run(
        ["/usr/bin/find", DATA_VOLUME, "-xdev", "-depth", "(", *expression, ")", "-print0"],
        capture_output=True,
        check=False,
    ).stdout.split(b"\0")
    removed, kept, given, folders = 0, [], 0, 0
    owners = set(uids)
    for raw in filter(None, found):
        path = os.fsdecode(raw)
        try:
            info = os.lstat(path)
        except OSError:
            continue
        if info.st_uid not in owners:
            continue
        if path.startswith(_TRIAL):
            os.lchown(path, 0, 0)
            given += 1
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
    if folders:
        done.append(f"kept {folders} entries in /private/var/folders, which SIP protects")
    return done + kept[:40]


def torn_lanes() -> list[tuple[int, float]]:
    """Every Lane uid this install tore down, with when."""
    path = STATE / "torn-lanes"
    if not path.exists():
        return []
    found = []
    for line in path.read_text().splitlines():
        words = line.split()
        if len(words) == 2:
            found.append((int(words[0]), float(words[1])))
    return found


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


def console_back(recorded: int | None) -> list[str]:
    """``/dev/console``, which a Lane's login takes, back to the account on the console when
    its owner is an account that no longer exists: the session there, else ``recorded``."""
    owner = os.stat("/dev/console").st_uid
    if owner == 0 or dscl_uid_exists(owner):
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
    if uid is None or not dscl_uid_exists(uid):
        return [f"LEFT /dev/console owned by removed uid {owner}"]
    group = pwd.getpwuid(uid).pw_gid
    os.chown("/dev/console", uid, group)
    return [f"gave /dev/console back to uid {uid} (it was removed uid {owner}'s)"]


def dscl_uid_exists(uid: int) -> bool:
    return bool(system("dscl", ".", "-search", "/Users", "UniqueID", str(uid)).stdout.strip())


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
    commands.add_parser("service")
    commands.add_parser("secret").add_argument("--id", required=True)
    starting = commands.add_parser("start")
    starting.add_argument("--id", required=True)
    starting.add_argument("--wait-sec", type=float, default=120)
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
