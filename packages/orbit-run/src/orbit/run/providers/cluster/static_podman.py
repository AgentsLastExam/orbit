"""Orbit's static build of Podman, and Orbit's configuration of any Podman it runs.

The build is mgoltzsche's podman-static release, which carries conmon, crun, pasta, netavark
and catatonit beside Podman, pinned with its published SHA-256 as Orbit pins its other
downloads. A cluster's compute nodes run it from the cache their login node fills, and a
Podman Provider's machine without Podman of its own from Orbit's cache (``providers/podman``).
No machine then needs an administrator for Podman, only for the ID mappers and the
account's subordinate IDs, which no download can give.

Podman reads its configuration from ``/etc/containers``, the account's ``~/.config`` and the
variables its environment names, any of which a site may have set for its own use, as a
cluster's ``storage.conf`` may put the runtime directory where a job cannot write. So every
Podman command Orbit runs reads Orbit's own files (:func:`configuration`) instead.
"""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

from orbit.core.capability import Arch
from orbit.core.errors import ProviderStartError
from orbit.run.sources import fetched

#: podman-static's release, and each architecture's asset with its published SHA-256.
VERSION = "6.2.1"
LEGACY_VERSION = "5.8.11"
_CHECKSUMS = {
    VERSION: {
        Arch.X86_64: "e95435d3ad37be41ec00a6b10ea5063563c9f8b485da47fbb1cbc21eb102464f",
        Arch.ARM64: "8379c337701ec827bc86916478ba8953aca9992d0a08bc6b85a9de72e352f857",
    },
    LEGACY_VERSION: {
        Arch.X86_64: "52803062a9669ac11c2ab4666bc9ec84c53b940e0228c8a651ecf9926ec16486",
        Arch.ARM64: "22cc129e8dc29d0c6b27fe546beb1819d5af7b7f31de94f141c9c8fe74bff5ea",
    },
}
#: Where Podman finds the CDI specs that name the devices a container is given, as the NVIDIA
#: Container Toolkit writes them: Podman's own default, which Orbit's configuration names.
CDI_SPEC_DIRS = ("/etc/cdi", "/var/run/cdi")
#: The configuration's files, which :func:`environment` names to Podman.
FILES = ("containers.conf", "storage.conf", "registries.conf", "policy.json")


def location(directory: Path, arch: Arch, version: str = VERSION) -> Path:
    """Where :func:`build` puts the build for ``arch`` below ``directory``: the directory that
    holds its ``usr``."""
    platform = {Arch.X86_64: "amd64", Arch.ARM64: "arm64"}[arch]
    return directory / version / arch.value / f"podman-linux-{platform}"


def program(tree: Path) -> Path:
    """The build ``tree``'s Podman."""
    return tree / "usr/local/bin/podman"


def build(directory: Path, arch: Arch, version: str = VERSION) -> Path:
    """The build for ``arch``, downloaded once below ``directory`` and checked against its
    published SHA-256: :func:`location`."""
    tree = location(directory, arch, version)
    asset = tree.name + ".tar.gz"

    def unpack(payload: bytes, into: Path) -> None:
        with tarfile.open(fileobj=io.BytesIO(payload)) as bundle:
            bundle.extractall(into, filter="data")
        if not program(into / tree.name).is_file():
            raise ProviderStartError(f"{asset} holds no usr/local/bin/podman")

    fetched(
        tree.parent,
        f"https://github.com/mgoltzsche/podman-static/releases/download/v{version}/{asset}",
        _CHECKSUMS[version][arch],
        unpack,
        what="Podman",
    )
    return tree


def configuration(podman: Path, tree: Path | None) -> dict[str, str]:
    """Orbit's configuration of ``podman``, by file name. No variable or proxy of Podman's own
    reaches a container: a Sandbox gets what its request names. Locks are files of the
    store's own, never Podman's one shared-memory segment per account, and the ``cgroupfs``
    manager and a file events log need no systemd manager of the account. A static build
    ``tree`` runs its own helpers and runtimes, never older ones of the machine's, which
    Podman's default paths find first; its storage takes the store's paths from Podman's
    command line."""
    engine = ['cgroup_manager = "cgroupfs"', 'events_logger = "file"', 'lock_type = "file"']
    if tree is not None:
        helpers = [tree / "usr/local/lib/podman", tree / "usr/local/libexec/podman"]
        engine += [
            f"helper_binaries_dir = {json.dumps([*map(str, helpers), str(podman.parent)])}",
            f"conmon_path = {json.dumps([str(helpers[0] / 'conmon')])}",
            f"init_path = {json.dumps(str(helpers[0] / 'catatonit'))}",
            "[engine.runtimes]",
            *(f"{name} = {json.dumps([str(podman.parent / name)])}" for name in ("crun", "runc")),
        ]
    return {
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
        "storage.conf": '[storage]\ndriver = "overlay"',
        "registries.conf": 'unqualified-search-registries = ["docker.io"]',
        "policy.json": json.dumps({"default": [{"type": "insecureAcceptAnything"}]}),
    }


def environment(directory: Path) -> dict[str, str]:
    """What gives Podman the configuration written to ``directory``, a ``containers``
    directory: no variable names ``policy.json``, which Podman looks for below
    ``XDG_CONFIG_HOME`` before ``/etc/containers``."""
    return {
        "CONTAINERS_CONF": str(directory / "containers.conf"),
        "CONTAINERS_STORAGE_CONF": str(directory / "storage.conf"),
        "CONTAINERS_REGISTRIES_CONF": str(directory / "registries.conf"),
        "XDG_CONFIG_HOME": str(directory.parent),
    }
