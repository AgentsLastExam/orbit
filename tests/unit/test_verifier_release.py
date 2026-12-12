"""A verifier's budget covers booting it and its tests: releasing the solver before it, and
the verifier after them, spends none of it."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from tests.support import MemoryProvider, MemorySandbox, edit_task_config, provider_registry
from tests.unit.test_runtime_contracts import DIGEST, make_lock

from orbit.core.config import SandboxRetentionConfig
from orbit.core.sandbox import (
    ExecResult,
    PreparedTaskImage,
    ResolvedImage,
    SandboxRequest,
    SandboxRole,
)
from orbit.core.verdict import Status
from orbit.run.episode import run_episode
from orbit.run.harnesses.builtin import OracleHarness
from orbit.run.protocol.episode_protocol import (
    EpisodeProtocol,
    ReverificationProtocol,
    SolverSnapshot,
)
from orbit.run.provenance import ProvenanceInputs
from orbit.run.scaffold import scaffold_task
from orbit.run.tasksets.manifest import ManifestTask, load_tasks

pytestmark = pytest.mark.unit

#: The verifier's budget, its tests' run and a Sandbox's destroy, which alone outlasts the
#: budget, as a cloud VM's that shuts down first can.
BUDGET_SEC = 1.5
TESTS_SEC = 0.3
DESTROY_SEC = 1.6
REWARD = "/logs/verifier/reward.json"
IMAGE = PreparedTaskImage(
    kind="container",
    source="external-ref",
    input_identity=DIGEST,
    runtime_ref="image@" + DIGEST,
    prepared_identity=DIGEST,
    resolved_reference="image@" + DIGEST,
)


class Provider(MemoryProvider):
    """Saves snapshots and notes, in order, each Sandbox it starts and each one destroyed,
    which takes a while (``slow_destroys_and_tests``)."""

    def __init__(self) -> None:
        super().__init__("docker:runc", saves_snapshots=True)
        self.events: list[tuple[str, str]] = []

    async def create(self, request: SandboxRequest) -> MemorySandbox:
        sandbox = await super().create(request)
        assert isinstance(sandbox, MemorySandbox)
        self.events.append(("created", request.role.value))
        return sandbox


@pytest.fixture(autouse=True)
def slow_destroys_and_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    exec_ = MemorySandbox.exec
    destroy = MemorySandbox.destroy

    async def exec(self: MemorySandbox, argv: Any, **options: Any) -> ExecResult:
        if list(argv) == ["bash", "/opt/orbit/tests/test.sh"]:
            await asyncio.sleep(TESTS_SEC)
            self.files[REWARD] = json.dumps({"reward": 1}).encode()
        return await exec_(self, argv, **options)

    async def slow(self: MemorySandbox) -> None:
        await asyncio.sleep(DESTROY_SEC)
        if not self.destroyed:
            assert isinstance(self.provider, Provider)
            self.provider.events.append(("destroyed", self.request.role.value))
        await destroy(self)

    monkeypatch.setattr(MemorySandbox, "exec", exec)
    monkeypatch.setattr(MemorySandbox, "destroy", slow)


def _task(tmp_path: Path, mode: str) -> ManifestTask:
    root = scaffold_task(tmp_path / "task")
    edit_task_config(root, {"verifier": {"environment_mode": mode, "timeout_sec": BUDGET_SEC}})
    task = load_tasks(root)[0]
    task.prepared_image = task.prepared_verifier_image = IMAGE
    return task


async def _run(tmp_path: Path, provider: Provider, task: ManifestTask) -> Any:
    lock = make_lock()
    return await run_episode(
        task,
        EpisodeProtocol(OracleHarness()),
        provider_registry(provider),
        run_dir=tmp_path / "runs",
        provenance=ProvenanceInputs(
            source=lock.task.source,
            agent=lock.agent,
            gateway=lock.gateway,
            config_hash=lock.config_hash,
            framework=lock.framework,
        ),
    )


@pytest.mark.asyncio
async def test_a_separate_verifier_has_its_whole_budget_for_its_tests(tmp_path: Path) -> None:
    """The solver goes before the verifier boots, and the verifier once its tests end, both
    outside the verifier's budget."""
    provider = Provider()
    result = await _run(tmp_path, provider, _task(tmp_path, "separate"))

    assert result.verdict.status is Status.COMPLETED, result.verdict.failure
    assert result.verdict.rewards == {"reward": 1.0}
    assert provider.events == [
        ("created", "solver"),
        ("destroyed", "solver"),
        ("created", "verifier"),
        ("destroyed", "verifier"),
    ]
    assert [(item.roles, item.outcome) for item in result.record.sandboxes] == [
        (("solver",), "destroyed"),
        (("verifier",), "destroyed"),
    ]


@pytest.mark.asyncio
async def test_a_snapshot_verifier_has_its_whole_budget_for_its_tests(tmp_path: Path) -> None:
    provider = Provider()
    result = await _run(tmp_path, provider, _task(tmp_path, "snapshot"))

    assert result.verdict.status is Status.COMPLETED, result.verdict.failure
    assert result.verdict.rewards == {"reward": 1.0}
    assert all(sandbox.destroyed for sandbox in provider.sandboxes)
    assert provider.snapshots == {}


@pytest.mark.asyncio
async def test_a_reverifying_verifier_has_its_whole_budget_for_its_tests(tmp_path: Path) -> None:
    provider = Provider()
    handle = "memory:snapshot:source"
    provider.snapshots[handle] = {"/opt/orbit/agent-episode": b"source"}
    task = _task(tmp_path, "snapshot")
    task.provider = task.verifier_provider = provider.id
    lock = make_lock()
    assert lock.resources is not None
    snapshot = SolverSnapshot(
        handle=handle,
        episode_id="source",
        resolved_image=ResolvedImage(
            kind="container",
            prepared_identity=DIGEST,
            observed_identity=DIGEST,
            observed_ref="snapshot",
        ),
        allocation=lock.resources.effective,
    )
    result = await run_episode(
        task,
        ReverificationProtocol(snapshot, tmp_path, None),
        provider_registry(provider),
        run_dir=tmp_path / "runs",
        sandbox_retention=SandboxRetentionConfig(solver="keep", verifier="destroy"),
    )

    assert result.verdict.status is Status.COMPLETED, result.verdict.failure
    assert result.verdict.rewards == {"reward": 1.0}
    assert provider.events == [("created", "verifier"), ("destroyed", "verifier")]


@pytest.mark.asyncio
async def test_a_verifier_that_cannot_be_destroyed_fails_verify_after_its_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its release is still the verifier's: the episode ends as for any Sandbox that cannot
    be destroyed, with the result of its tests recorded."""
    destroy = MemorySandbox.destroy

    async def fails(self: MemorySandbox) -> None:
        if self.request.role is SandboxRole.VERIFIER:
            raise RuntimeError("the Provider refused")
        await destroy(self)

    monkeypatch.setattr(MemorySandbox, "destroy", fails)
    provider = Provider()
    result = await _run(tmp_path, provider, _task(tmp_path, "separate"))

    failure = result.verdict.failure
    assert result.verdict.status is Status.ENV_ERROR
    assert failure is not None and failure.error_class == "RetentionFinalizationError"
    assert failure.phase == "verify"
    recorded = json.loads((result.run_dir / "verification.json").read_text())
    assert recorded["reward"] == 1
    assert [(item.roles, item.outcome) for item in result.record.sandboxes] == [
        (("solver",), "destroyed"),
        (("verifier",), "not-destroyed"),
    ]
