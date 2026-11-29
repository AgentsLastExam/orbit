"""Canonical filesystem content identities."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path, PurePath, PurePosixPath

from orbit.core.errors import TaskDefinitionError

__all__ = ["in_bytecode_cache", "tree_digest"]

#: The directory Python writes bytecode to beside the source it runs.
_BYTECODE_CACHE = "__pycache__"


def in_bytecode_cache(relative: PurePath) -> bool:
    """Whether a path in a Task lies in a bytecode cache, which no Task identity covers:
    Python rebuilds it from the source beside it, so a clean checkout of the commit a Task
    records reproduces the identities it records, whatever bytecode running the Task's code
    left in its folder."""
    return _BYTECODE_CACHE in relative.parts


def tree_digest(root: Path, *, exclude: tuple[str, ...] = ()) -> str:
    """Hash one tree independent of its absolute parent path, less its bytecode caches."""
    root = root.resolve()
    if not root.is_dir():
        raise TaskDefinitionError(f"content root is not a directory: {root}")
    digest = hashlib.sha256()
    excluded = tuple(PurePosixPath(item) for item in exclude)
    for path in sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix()):
        relative_path = PurePosixPath(path.relative_to(root).as_posix())
        if in_bytecode_cache(relative_path) or any(
            relative_path == item or item in relative_path.parents for item in excluded
        ):
            continue
        relative = relative_path.as_posix()
        if path.is_symlink():
            target = os.readlink(path)
            resolved = path.resolve()
            if not resolved.is_relative_to(root):
                raise TaskDefinitionError(f"symlink escapes content root: {relative} -> {target}")
            _field(digest, b"symlink")
            _field(digest, relative.encode())
            _field(digest, target.encode())
            continue
        if path.is_dir():
            continue
        if not path.is_file():
            raise TaskDefinitionError(f"unsupported filesystem entry: {path}")
        _field(digest, b"file")
        _field(digest, relative.encode())
        _field(digest, b"1" if path.stat().st_mode & 0o111 else b"0")
        size = path.stat().st_size
        _field(digest, size.to_bytes(8, "big"))
        digest.update(size.to_bytes(8, "big"))
        observed = 0
        with path.open("rb") as stream:
            while block := stream.read(1024 * 1024):
                observed += len(block)
                digest.update(block)
        if observed != size:
            raise TaskDefinitionError(f"content changed while hashing: {path}")
    return f"sha256:{digest.hexdigest()}"


def _field(digest: hashlib._Hash, value: bytes) -> None:
    digest.update(len(value).to_bytes(8, "big"))
    digest.update(value)
