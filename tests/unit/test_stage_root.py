"""The stage root and the verification slot are the Sandbox's: one that shares its machine with
other Sandboxes has the framework's directory of its own, and its verifications hold the
machine's slot whenever they write or read the verifier directory, which Tasks name by a
fixed path."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from tests.support import MemoryProvider, MemorySandbox, edit_task_config, provider_registry
from tests.unit.test_runtime_contracts import DIGEST, make_lock

from orbit.core.config import SandboxRetentionConfig
from orbit.core.sandbox import (
    STAGE_ROOTS,
    ExecResult,
    PreparedTaskImage,
    SandboxRequest,
)
from orbit.core.taskspec import NetworkMode, NetworkPolicy, OperatingSystem, Resources
from orbit.core.verdict import Status
from orbit.run.episode import run_episode
from orbit.run.harnesses.builtin import OracleHarness
from orbit.run.protocol.episode_protocol import EpisodeProtocol
from orbit.run.provenance import ProvenanceInputs
from orbit.run.scaffold import scaffold_task
from orbit.run.tasksets.manifest import ManifestTask, load_tasks

pytestmark = pytest.mark.unit

ROOT = "/var/lib/lanes/0a1b2c3d/stage"
VERIFIER = "/logs/verifier"
IMAGE = PreparedTaskImage(
    kind="container",
    source="external-ref",
    input_identity=DIGEST,
    runtime_ref="image@" + DIGEST,
    prepared_identity=DIGEST,
    resolved_reference="image@" + DIGEST,
)


class LaneSandbox(MemorySandbox):
    """A Sandbox of a shared machine: its own stage root, the machine's verifier directory,
    and a slot that notes everything done with that directory while it is held, or not."""

    def __init__(self, provider: MemoryProvider, request: SandboxRequest, *, fails: bool) -> None:
        super().__init__(provider, request)
        self.fails = fails
        self.held = False
        self.slots = 0
        #: What touched the verifier directory, and whether the slot was held meanwhile.
        self.touched: list[tuple[str, bool]] = []

    @property
    def stage_root(self) -> str:
        return ROOT

    @contextlib.asynccontextmanager
    async def _slot(self) -> AsyncIterator[None]:
        assert not self.held, "the slot is taken twice"
        self.held = True
        self.slots += 1
        try:
            yield
        finally:
            self.held = False

    def verification_slot(self) -> contextlib.AbstractAsyncContextManager[None]:
        return self._slot()

    async def exec(self, argv: Any, **options: Any) -> ExecResult:  # type: ignore[override]
        if any(VERIFIER in str(word) for word in argv):
            self.touched.append((" ".join(argv[:2]), self.held))
        if list(argv) == ["bash", "test.sh"]:
            self.touched.append(("tests", self.held))
            if self.fails:
                self.files[f"{VERIFIER}/test.log"] = b"it broke"
                return ExecResult(exit_code=1)
            self.files[f"{VERIFIER}/reward.json"] = json.dumps({"reward": 1}).encode()
            return ExecResult(exit_code=0)
        return await super().exec(argv, **options)

    async def list_files(self, path: Any) -> Any:
        if str(path).startswith(VERIFIER):
            self.touched.append((f"list {path}", self.held))
        return await super().list_files(path)


class LaneProvider(MemoryProvider):
    def __init__(self, *, fails: bool = False) -> None:
        super().__init__("docker:runc")
        self.fails = fails

    async def create(self, request: SandboxRequest) -> LaneSandbox:
        self.requests.append(request)
        sandbox = LaneSandbox(self, request, fails=self.fails)
        self.sandboxes.append(sandbox)
        return sandbox


def _task(tmp_path: Path) -> ManifestTask:
    root = scaffold_task(tmp_path / "task")
    edit_task_config(root, {"verifier": {"environment_mode": "shared"}})
    (root / "environment" / "setup").mkdir(parents=True, exist_ok=True)
    (root / "environment" / "setup" / "setup.sh").write_text("true\n")
    task = load_tasks(root)[0]
    task.prepared_image = task.prepared_verifier_image = IMAGE
    return task


async def _run(tmp_path: Path, provider: LaneProvider, *, keep: bool = False) -> Any:
    lock = make_lock()
    return await run_episode(
        _task(tmp_path),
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
        sandbox_retention=SandboxRetentionConfig(solver="keep" if keep else "destroy"),
    )


@pytest.mark.asyncio
async def test_a_sandbox_of_a_shared_machine_is_staged_in_its_own_root(tmp_path: Path) -> None:
    provider = LaneProvider()
    result = await _run(tmp_path, provider, keep=True)

    assert result.verdict.status is Status.COMPLETED, result.verdict.failure
    assert result.verdict.rewards == {"reward": 1.0}
    sandbox = provider.sandboxes[0]
    assert isinstance(sandbox, LaneSandbox)
    assert {f"{ROOT}/setup", f"{ROOT}/tests"} <= set(sandbox.uploads)
    # A kept solver records which episode's agent it holds in its own root, too.
    assert sandbox.files[f"{ROOT}/agent-episode"] == result.record.episode_id.encode()
    assert not any(name.startswith("/opt/orbit/") for name in [*sandbox.files, *sandbox.uploads])


@pytest.mark.asyncio
async def test_everything_done_with_the_verifier_directory_holds_the_slot(tmp_path: Path) -> None:
    """Its reset, the tests, the result's read and a kept solver's sanitation, each in a slot
    taken once for the verification and once for the sanitation, and given up after."""
    provider = LaneProvider()
    result = await _run(tmp_path, provider, keep=True)

    assert result.verdict.status is Status.COMPLETED, result.verdict.failure
    sandbox = provider.sandboxes[0]
    assert isinstance(sandbox, LaneSandbox)
    assert [what for what, _ in sandbox.touched][:3] == ["sh -c", "tests", f"list {VERIFIER}"]
    assert all(held for _, held in sandbox.touched), sandbox.touched
    assert sandbox.slots == 2 and not sandbox.held


@pytest.mark.asyncio
async def test_a_failed_stage_holds_the_slot_until_its_logs_are_copied(tmp_path: Path) -> None:
    provider = LaneProvider(fails=True)
    result = await _run(tmp_path, provider)

    assert result.verdict.status is Status.TASK_ERROR, result.verdict
    sandbox = provider.sandboxes[0]
    assert isinstance(sandbox, LaneSandbox)
    copied = result.run_dir / "logs" / "verifier" / "test.log"
    assert copied.read_text() == "it broke"
    assert [what for what, _ in sandbox.touched].count(f"list {VERIFIER}") == 1
    assert all(held for _, held in sandbox.touched), sandbox.touched
    assert sandbox.slots == 1 and not sandbox.held


@pytest.mark.parametrize("system", list(OperatingSystem))
@pytest.mark.asyncio
async def test_every_other_sandbox_has_its_systems_root_and_no_slot(
    system: OperatingSystem,
) -> None:
    request = SandboxRequest(
        episode_id="episode",
        os=system,
        prepared_image=IMAGE,
        resources=Resources(),
        network=NetworkPolicy(mode=NetworkMode.OPEN),
    )
    sandbox = MemorySandbox(MemoryProvider(), request)
    assert sandbox.stage_root == STAGE_ROOTS[system]
    async with sandbox.verification_slot():
        pass
