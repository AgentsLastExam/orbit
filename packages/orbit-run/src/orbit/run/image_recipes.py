"""Shared inputs for Providers that prepare Linux containers in their own store."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from orbit.core.capability import Arch
from orbit.core.ids import content_hash
from orbit.core.sandbox import PreparedTaskImage
from orbit.core.taskspec import BuildSecret
from orbit.run.framework import IMAGE_WORKDIR, KEEP_ALIVE, framework_identity
from orbit.run.oci import Reference, Registry, api, qualified


@dataclass(frozen=True)
class Recipe:
    """What one image is prepared from: a registry ``reference`` pinned by digest, or a build
    ``context`` less its ``exclude`` directories, with the framework for ``user``."""

    key: str
    source: Literal["solver-local", "verifier-local", "validation-local", "external-ref"]
    reference: str | None = None
    context: Path | None = None
    exclude: tuple[str, ...] = ()
    source_identity: str | None = None
    user: str = "user"
    keep_alive: bool = False
    multinode: bool = False
    timeout_sec: float = 3600.0
    build_secrets: tuple[BuildSecret, ...] = ()

    def ignore(self, directory: str, names: list[str]) -> list[str]:
        """copytree filter, including exclusions nested under assets/."""
        assert self.context is not None
        relative = Path(directory).relative_to(self.context)
        return [name for name in names if str(relative / name) in self.exclude]


@runtime_checkable
class RecipeProvider(Protocol):
    """A Provider that prepares Linux container images in its own store."""

    name: str

    @property
    def architecture(self) -> Arch:
        """The architecture the Provider builds and runs containers on."""
        ...

    async def prepare_recipe(self, recipe: Recipe) -> tuple[PreparedTaskImage, bool]:
        """Return the framed image and whether it was reused from the Provider's cache."""
        ...


async def pin(reference: str) -> str:
    """``reference`` pinned by the digest its registry names it by now, read over HTTP, as
    no container runtime runs here to pull it."""
    parsed = Reference.parse(qualified(reference))
    if parsed.digest is not None:
        return parsed.pinned(parsed.digest)
    async with Registry(api(parsed)) as registry:
        data, _ = await registry.manifest(parsed.tag or "latest")
    return parsed.pinned("sha256:" + hashlib.sha256(data).hexdigest())


def key(
    source: str,
    *,
    reference: str | None,
    context: str | None,
    user: str,
    keep_alive: bool,
    multinode: bool,
    arch: Arch = Arch.X86_64,
    build_secrets: tuple[BuildSecret, ...] = (),
) -> str:
    """The key of an image prepared from a pinned ``reference``, or a build context whose
    identity is ``context``, with the framework for ``user``: everything that goes into it."""
    return content_hash(
        {
            "source": source,
            "reference": reference,
            "context": context,
            "framework": framework_identity(user=user, vm=False, multinode=multinode, arch=arch),
            # Only when set, so every other image keeps its key.
            **({"command": KEEP_ALIVE, "workdir": IMAGE_WORKDIR} if keep_alive else {}),
            **({"build_secrets": build_secrets} if build_secrets else {}),
        }
    )
