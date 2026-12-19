"""Filesystem Task references, and the operator's cache for everything else."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import os
import shutil
import subprocess
import tempfile
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from orbit.core.errors import ProviderStartError, RegistryError
from orbit.core.lock import TaskSource

__all__ = ["ResolvedSource", "cache_root", "cached", "fetched", "resolve"]


def cache_root() -> Path:
    """Operator cache retained for non-Task assets such as VM disks and GPU locks."""
    base = os.environ.get("ORBIT_CACHE_DIR") or (
        Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "orbit"
    )
    return Path(base)


def cached(root: Path, fill: Callable[[Path], None]) -> Path:
    """``root``, made once: ``fill`` writes a fresh directory, which then takes its name.

    Processes wait on one lock beside ``root``, so each entry is made once, and a fill that
    fails leaves nothing behind. On a cache that machines share over NFS, the lock's next
    holder may not yet see the entry another machine just made, since its client trusts its
    cached lookup; it fills one again, and then keeps the entry it finds in place.
    """
    if root.is_dir():
        return root
    root.parent.mkdir(parents=True, exist_ok=True)
    with (root.parent / f".{root.name}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if root.is_dir():
            return root
        partial = Path(tempfile.mkdtemp(prefix=f".{root.name}-", dir=root.parent))
        try:
            fill(partial)
        except BaseException:
            shutil.rmtree(partial, ignore_errors=True)
            raise
        try:
            partial.rename(root)
        except OSError as exc:
            shutil.rmtree(partial, ignore_errors=True)
            # A directory renamed onto another fails so only where that one holds files,
            # and only complete entries are renamed into place.
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
    return root


def fetched(
    root: Path,
    url: str,
    sha256: str,
    unpack: Callable[[bytes, Path], None],
    *,
    what: str,
) -> Path:
    """``root``, holding a release asset unpacked once after checking its pinned SHA-256."""

    def fill(into: Path) -> None:
        try:
            with urllib.request.urlopen(url, timeout=300) as response:
                payload = response.read()
        except OSError as exc:
            raise ProviderStartError(f"could not download {what}: {exc}") from exc
        if hashlib.sha256(payload).hexdigest() != sha256:
            raise ProviderStartError(f"downloaded {what} does not match its pinned checksum")
        unpack(payload, into)

    return cached(root, fill)


@dataclass(frozen=True)
class ResolvedSource:
    task_dir: Path
    source: TaskSource


def resolve(reference: str) -> ResolvedSource:
    candidate = Path(reference).expanduser()
    if not candidate.exists():
        raise RegistryError(
            f"{reference!r} is not a filesystem Task or collection path; "
            "remote Task registries are not part of the standard contract"
        )
    resolved = candidate.resolve()
    return ResolvedSource(task_dir=resolved, source=_observe(resolved))


def _observe(path: Path) -> TaskSource:
    """Record a Task's git origin, so a clean committed Task can be run again exactly.

    A Task outside any git repository, in one this account may not read (git refuses
    repositories owned by another account), or on a host without git, is recorded as a
    local path.
    """
    directory = path if path.is_dir() else path.parent

    def git(*argv: str, cwd: Path | str = directory) -> str | None:
        try:
            result = subprocess.run(
                ["git", "-C", str(cwd), *argv], capture_output=True, text=True, check=False
            )
        except OSError:
            return None
        return result.stdout.strip() if result.returncode == 0 else None

    root = git("rev-parse", "--show-toplevel")
    commit = git("rev-parse", "HEAD")
    if not root or not commit:
        return TaskSource(kind="local", path=str(path))
    relative = path.relative_to(Path(root).resolve()).as_posix() or "."
    status = git("status", "--porcelain", "--untracked-files=all", "--", relative, cwd=root)
    # Git status is also empty for a Task created under an ignored directory.
    dirty = status != "" or (
        relative != "." and git("cat-file", "-e", f"{commit}:{relative}", cwd=root) is None
    )
    return TaskSource(
        kind="git",
        repo=_without_credentials(git("config", "--get", "remote.origin.url") or root),
        commit=commit,
        path=relative,
        dirty=dirty,
    )


def _without_credentials(url: str) -> str:
    """The origin as recorded: a token embedded in its URL never reaches a RunLock."""
    parts = urlsplit(url)
    if not parts.scheme or "@" not in parts.netloc:
        return url
    return urlunsplit(parts._replace(netloc=parts.netloc.rpartition("@")[2]))
