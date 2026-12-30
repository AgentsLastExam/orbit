"""Import single-step Harbor folders without rewriting their contents."""

from __future__ import annotations

import asyncio
import re
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from pathspec import GitIgnoreSpec

from orbit.core.errors import TaskDefinitionError
from orbit.run.sources import cache_root

_PUBLISH = "/logs/artifacts"
_CANARY = re.compile(r"(?:<!--.*canary.*-->|#.*canary.*)", re.I)
_SIZE = re.compile(r"(\d+(?:\.\d+)?|\.\d+)([KMG])", re.I)


def is_import(data: dict[str, Any]) -> bool:
    version = data.get("schema_version", data.get("version"))
    return version is None or (isinstance(version, str) and version.startswith("1."))


def _resources(table: dict[str, Any], location: str) -> None:
    for key in ("memory", "storage"):
        if key not in table:
            continue
        size = table.pop(key)
        match = _SIZE.fullmatch(size.strip()) if isinstance(size, str) else None
        if not match:
            raise TaskDefinitionError(f"{location}.{key}: expected a size like 512M or 2G")
        amount, unit = match.groups()
        numerator, _, fraction = amount.partition(".")
        factor = {"K": 1, "M": 1024, "G": 1024**2}[unit.upper()]
        value = int(numerator + fraction) * factor // (1024 * 10 ** len(fraction))
        target = f"{key}_mb"
        if target in table and table[target] != value:
            raise TaskDefinitionError(f"{location}.{key} conflicts with {location}.{target}")
        table.setdefault(target, value)
    cpus = table.get("cpus")
    if isinstance(cpus, float):
        if not cpus.is_integer():
            raise TaskDefinitionError(f"{location}.cpus: Orbit requires whole CPUs")
        table["cpus"] = int(cpus)
    if isinstance(table.get("os"), str):
        table["os"] = table["os"].lower()


def convert(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize a fresh TOML parse. Leave unknown fields for strict Task validation."""
    if not is_import(data):
        return data
    if isinstance(data.get("source"), str) and isinstance(data.setdefault("metadata", {}), dict):
        metadata = data["metadata"]
        if "source" in metadata and metadata["source"] != data["source"]:
            raise TaskDefinitionError("source conflicts with metadata.source")
        metadata["source"] = data.pop("source")
    if data.get("steps") == []:
        del data["steps"]
    env = data.get("environment")
    if isinstance(env, dict):
        _resources(env, "environment")
        if env.get("os", "linux") != "linux":
            raise TaskDefinitionError(
                "Harbor import requires Linux containers. Convert VM Tasks to Orbit format."
            )
    verifier = data.get("verifier")
    own = verifier.get("environment") if isinstance(verifier, dict) else None
    if isinstance(own, dict):
        _resources(own, "verifier.environment")
        if own.get("mcp_servers") == []:
            del own["mcp_servers"]
        if own.get("os") == "linux":
            del own["os"]
    agent = data.get("agent")
    if isinstance(agent, dict):
        user = agent.get("user")
        if type(user) is int or (isinstance(user, str) and user.isdecimal()):
            if user not in (0, "0"):
                raise TaskDefinitionError("agent.user: provide the account name for this UID")
            agent["user"] = "root"
    artifacts = data.setdefault("artifacts", [])
    if isinstance(artifacts, list):
        outputs = []
        convention = False
        for artifact in artifacts:
            item = {"source": artifact} if isinstance(artifact, str) else artifact
            if isinstance(item, dict):
                if item.get("service") == "main":
                    del item["service"]
                source = item.get("source")
                if isinstance(source, str):
                    convention |= source.rstrip("/") == _PUBLISH
                    if not any(c in source for c in "*?["):
                        item.setdefault("destination", source.lstrip("/").rstrip("/"))
            outputs.append(item)
        if not convention:
            outputs.insert(0, {"source": _PUBLISH, "destination": _PUBLISH.lstrip("/")})
        data["artifacts"] = outputs
    return data


def instruction(text: str) -> str:
    lines = text.split("\n")
    first = 0
    while first < len(lines) and _CANARY.fullmatch(lines[first].strip()):
        first += 1
    while first < len(lines) and not lines[first].strip():
        first += 1
    return "\n".join(lines[first:])


# Detect the common shell wrapper that records a grade, then returns the
# test process's status. A command failing *before* grading is legitimate.
_STATUS = re.compile(r'([a-zA-Z_]\w*)=["\']?\$\?["\']?')
_WRITE = re.compile(r"""(?:>>?|\btee(?:\s+-a)?)\s*["']?[^\s<>;|]*\breward\.(?:json|txt)\b""")
_EXIT = re.compile(r'exit\s+"?(?:\$\{?(\w+)\}?|([1-9]\d*))"?\s*;?')


def _check_exit(entry: Path) -> None:
    statuses: set[str] = set()
    written = False
    for number, line in enumerate(entry.read_text(errors="replace").splitlines(), 1):
        code = line.split(" #", 1)[0].strip()
        if not code or code.startswith("#"):
            continue
        # Split a trailing exit without treating a semicolon inside a quoted
        # echo or a conditional write failure as a second command.
        prefix, separator, tail = code.rpartition(";")
        if separator and _EXIT.fullmatch(tail.strip()) and _WRITE.search(prefix):
            written = True
            code = tail.strip()
        if status := _STATUS.fullmatch(code.rstrip(";")):
            statuses.add(status[1])
        elif assignment := re.match(r"(\w+)=", code):
            statuses.discard(assignment[1])
        if _WRITE.search(code) and not code.startswith(("if ", "elif ", "! ")):
            written = True
        elif written and (end := _EXIT.fullmatch(code)) and (end[2] or end[1] in statuses):
            raise TaskDefinitionError(
                f"tests/test.sh:{number}: possible non-zero exit after writing a reward "
                f"({code}). Orbit requires successful verification. Exit 0 after a completed "
                "grade, including a wrong answer, and fail on grader errors. "
                "See docs/guides/harbor.md."
            )
        elif code.startswith("exit "):
            written = False


def check_files(root: Path, *, bundled: bool) -> None:
    if (root / "trajectory.json").exists():
        raise TaskDefinitionError("trajectory.json: importing prior agent context is unsupported")
    for stage, entry in (("tests", "test.sh"), ("solution", "solve.sh")):
        directory = root / stage
        path = directory / entry
        if directory.is_symlink() or path.is_symlink():
            raise TaskDefinitionError(f"{stage}/{entry}: use a regular directory and file")
        if not path.is_file():
            continue
        if not (stage == "tests" and bundled):
            for current, folders, files in directory.walk():
                ignored = _ignored(current, folders + files, base=directory)
                folders[:] = [name for name in folders if name not in ignored]
                if current == directory and entry in ignored:
                    raise TaskDefinitionError(f"{stage}/{entry} is excluded by .harborignore")
        if stage == "tests":
            _check_exit(path)


def _ignored(directory: Path, names: list[str], *, base: Path) -> set[str]:
    """Apply ancestor rules first, then the closest matching rule, pruning excluded trees."""
    rules = []
    parent = directory
    while parent.is_relative_to(base):
        marker = parent / ".harborignore"
        if marker.is_symlink() or (marker.exists() and not marker.is_file()):
            raise TaskDefinitionError(f"{marker}: expected a regular file")
        if marker.exists():
            try:
                rules.append((parent, GitIgnoreSpec.from_lines(marker.read_text().splitlines())))
            except ValueError as error:
                raise TaskDefinitionError(f"{marker}: invalid ignore file: {error}") from error
        if parent == base:
            break
        parent = parent.parent
    ignored = {".harborignore"}
    for name in names:
        path = directory / name
        for owner, spec in rules:
            relative = path.relative_to(owner).as_posix()
            match = spec.check_file(relative + ("/" if path.is_dir() else ""))
            if match.include is not None:
                if match.include:
                    ignored.add(name)
                break
        if name not in ignored and path.is_symlink():
            raise TaskDefinitionError(f"{path}: use a regular Harbor input instead of a link")
    return ignored


@asynccontextmanager
async def upload_tree(source: Path) -> AsyncIterator[Path]:
    """Materialize only included files."""
    if not await asyncio.to_thread(any, source.rglob(".harborignore")):
        yield source
        return
    cache = cache_root()
    cache.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="orbit-input-", dir=cache) as temp:
        target = Path(temp) / source.name
        await asyncio.to_thread(
            shutil.copytree,
            source,
            target,
            ignore=lambda directory, names: _ignored(Path(directory), names, base=source),
        )
        yield target
