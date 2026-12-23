"""The engine a cluster's compute nodes run each episode with.

The login node publishes one archive per identity: the framework's Python for the
nodes' architecture, with the engine's own packages and every locked dependency in its
``site-packages``, all from wheels, and Orbit's static build of Podman where a job runs it,
so compute nodes need no network, compiler, Python packages or Podman to run an episode,
whatever architecture the login node has.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import tarfile
import tempfile
from importlib import metadata
from pathlib import Path

from orbit.core.capability import Arch
from orbit.core.config import ClusterProviderConfig
from orbit.core.errors import ProviderStartError
from orbit.core.ids import content_hash
from orbit.run.framework import PYTHON_RELEASE, linux_python
from orbit.run.images import acquire_lock
from orbit.run.process import run
from orbit.run.provenance import INSTALLED_COMMIT, framework_provenance
from orbit.run.providers.cluster.job import cache, fetch_podman

#: Below the cache: each engine, by its identity.
ENGINE = "engine"
#: The engine's packages an episode runs with; the Fleet's are no episode's.
PACKAGES = ("orbit-core", "orbit-run", "orbit-verify")
_PLATFORMS = {Arch.X86_64: "x86_64-unknown-linux-gnu", Arch.ARM64: "aarch64-unknown-linux-gnu"}
#: The framework's Python's version, whose ``site-packages`` the engine installs into.
_SITE = Path("lib/python3.12/site-packages")


def _sources() -> tuple[Path, tuple[Path, ...]]:
    """The checkout this engine runs from, the directory of its ``uv.lock``, and the source
    directory of each of its packages, which uv installed from there."""
    directories = []
    for name in PACKAGES:
        url = json.loads(metadata.distribution(name).read_text("direct_url.json") or "{}")
        location = str(url.get("url", ""))
        if not location.startswith("file://"):
            raise ProviderStartError(f"{name} is not installed from a checkout: {location!r}")
        directories.append(Path(location.removeprefix("file://")))
    root = next((p for p in directories[0].parents if (p / "uv.lock").is_file()), None)
    if root is None:
        raise ProviderStartError(f"no uv.lock above {directories[0]}")
    return root, tuple(directories)


def identity(arch: Arch) -> str:
    """What the engine for ``arch`` is installed from: the lock, every file of its packages'
    sources, the Python and the platform."""
    root, directories = _sources()
    digest = hashlib.sha256((root / "uv.lock").read_bytes())
    for directory in directories:
        for path in sorted(directory.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                digest.update(str(path.relative_to(root)).encode() + b"\0" + path.read_bytes())
    return content_hash(
        {"sources": digest.hexdigest(), "python": PYTHON_RELEASE, "platform": _PLATFORMS[arch]}
    )


def publish(destination: Path, trees: dict[str, Path], *, launcher: bool = False) -> None:
    """Publish a complete bundle under its input lock. Only large sequential copies and
    the final rename touch the shared disk. Keep symlinks inside the Python distribution."""
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".publish-") as tmp:
        staged = Path(tmp)
        with tempfile.TemporaryDirectory() as scratch:
            payload = Path(scratch) / "runtime.tar.gz"
            with tarfile.open(payload, "w:gz", compresslevel=1) as archive:
                for name, tree in trees.items():
                    archive.add(tree, arcname=name)
            with payload.open("rb") as file:
                digest = hashlib.file_digest(file, "sha256").hexdigest()
            shutil.copyfile(payload, staged / payload.name)
        (staged / "sha256").write_text(digest)
        if launcher:
            # The submitter and member launcher agree on this executable's path.
            python = staged / "python/bin/python3"
            python.parent.mkdir(parents=True)
            python.write_text('#!/bin/sh\nexec python3 -I worker.py engine "$0" "$@"\n')
            python.chmod(0o700)
        staged.rename(destination)


async def engine(config: ClusterProviderConfig) -> Path:
    """Install locally, then publish one engine for all jobs using this revision."""
    arch = config.architecture
    await asyncio.to_thread(fetch_podman, config)
    key = identity(arch).removeprefix("sha256:")[:16]
    root = cache(config) / ENGINE
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    installed = root / key
    with (root / f"{key}.lock").open("a") as lock:
        await acquire_lock(lock)
        if not installed.is_dir():
            with tempfile.TemporaryDirectory() as tmp:
                python = Path(tmp) / "python"
                await asyncio.to_thread(shutil.copytree, linux_python(arch), python, symlinks=True)
                await _install(python / _SITE, arch)
                await asyncio.to_thread(publish, installed, {"python": python}, launcher=True)
    return installed / "python/bin/python3"


async def _install(site: Path, arch: Arch) -> None:
    uv = os.environ.get("UV") or shutil.which("uv")
    if uv is None:
        raise ProviderStartError("installing the engine for the cluster's nodes needs uv")
    root, directories = _sources()
    platform = ["--python-platform", _PLATFORMS[arch], "--python-version", "3.12"]
    requirements = site.parent / "requirements.txt"
    steps = [
        [uv, "export", "--project", str(root), "--frozen", "--no-dev", "--no-hashes",
         "--no-emit-workspace", "--package", "orbit-run", "--quiet",
         "--output-file", str(requirements)],
        [uv, "pip", "install", "--quiet", "--target", str(site), *platform,
         "--only-binary", ":all:", "--requirement", str(requirements)],
        [uv, "pip", "install", "--quiet", "--target", str(site), *platform, "--no-deps",
         *map(str, directories)],
    ]  # fmt: skip
    for argv in steps:
        code, out, err = await run(*argv, timeout=1800)
        if code:
            raise ProviderStartError(f"installing the engine failed: {err.strip() or out.strip()}")
    requirements.unlink()
    # It has no checkout: it records the one it was installed from.
    commit = site / INSTALLED_COMMIT.relative_to(INSTALLED_COMMIT.parents[2])
    commit.write_text(framework_provenance().commit + "\n")
