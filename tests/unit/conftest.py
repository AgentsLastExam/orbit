"""Fixtures the unit tests share."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from tests.support import MemorySandbox, Verifiers

from orbit.core.sandbox import ExecResult


@pytest.fixture(autouse=True, scope="session")
def _cpu_lists(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """The online-CPU lists a Docker runc Sandbox mounts, made in the session's own
    directory rather than the operator's cache."""
    cache = tmp_path_factory.mktemp("cache")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("orbit.run.providers.docker.cpus.cache_root", lambda: cache)
        yield


@pytest.fixture(autouse=True, scope="session")
def _runroot_links(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """The short names of Podman stores' runtime state, made in the session's own directory
    rather than the machine's /tmp."""
    links = tmp_path_factory.mktemp("runroot-links")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("orbit.run.providers.cluster.worker.RUNROOT_LINKS", str(links))
        yield


@pytest.fixture
def verifiers(monkeypatch: pytest.MonkeyPatch) -> Verifiers:
    """``validation/`` and ``tests/`` scored in every :class:`MemorySandbox`, as
    :class:`Verifiers` scores them."""
    scoring = Verifiers()
    exec_ = MemorySandbox.exec

    async def exec(self: MemorySandbox, argv: Any, **options: Any) -> ExecResult:
        if not await scoring(self, argv, options):
            return ExecResult(exit_code=1, stderr="verify failed")
        return await exec_(self, argv, **options)

    monkeypatch.setattr(MemorySandbox, "exec", exec)
    return scoring
