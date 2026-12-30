"""A real CLI agent continues, episode after episode, in the solver an earlier episode kept
or in Sandboxes booted from its snapshot.

The chains run in a Docker container, and in a Linux VM and a Windows VM on QEMU and on GCE. pi runs
through a real Gateway of each episode's own, as separate runs would, against a scripted
model, so each turn calls the shell once and then finishes. Each turn appends a line to a
file in the agent's home, and the Task's verification scores a quarter per line: the score
proves the Sandbox carried over, and each trajectory shows only its own turn of the one
native session. One continuation is given a message, which the model receives in place of
the Task's instruction.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import pytest

from orbit.core.config import RunConfig, SandboxRetentionConfig
from orbit.core.harness import Harness
from orbit.core.lock import RunLock, TaskSource
from orbit.core.sandbox import Provider, SandboxRequest, SandboxRole
from orbit.core.taskspec import OperatingSystem
from orbit.core.trajectory import ORBIT, AtifTrajectory, text_of
from orbit.core.verdict import Status
from orbit.run.episode import EpisodeResult, run_episode
from orbit.run.gateway.server import Gateway
from orbit.run.harnesses.pi_cli import PiCliHarness
from orbit.run.protocol.episode_protocol import EpisodeProtocol, Resume
from orbit.run.provenance import ProvenanceInputs, agent_provenance, gateway_provenance
from orbit.run.providers import ProviderRegistry
from orbit.run.providers.docker import DockerProvider
from orbit.run.providers.podman import PodmanProvider
from orbit.run.providers.podman.store import store_path
from orbit.run.retained import (
    attach_retained,
    build_resume,
    load_continued_episode,
    save_kept_solver,
)
from orbit.run.scaffold import scaffold_task
from orbit.run.task_images import prepare_task_image
from orbit.run.tasksets.manifest import ManifestTask, load_tasks
from tests.integration.scripted_model import ScriptedModel
from tests.support import (
    VM_PROVIDERS,
    edit_task_config,
    podman_provider,
    provider_registry,
    vm_provider,
    write_task,
)

pytestmark = [pytest.mark.integration, pytest.mark.needs_docker]

DIALECT = "openai-chat-completions"
MODEL = "scripted-model"
MESSAGE = "Append the next turn, as before."
#: Where each turn is recorded; pi's shell is Git Bash on Windows.
OUTPUT = {
    "container": "/home/user/output",
    "vm": "/home/user/output",
    "windows": "C:/Users/user/output",
}


def _inputs(task: ManifestTask, harness: Harness, model: str) -> ProvenanceInputs:
    settings = RunConfig.model_validate({})
    return ProvenanceInputs(
        source=TaskSource(kind="local", path=str(task.folder.root)),
        agent=agent_provenance(harness, model),
        gateway=gateway_provenance(settings),
        config_hash=settings.config_hash,
    )


def _task(tmp_path: Path, kind: str, image: str) -> ManifestTask:
    root = tmp_path / "continued"
    if kind == "windows":
        write_task(
            root,
            name="agentslastexam/continued",
            config={
                "environment": {"os": "windows", "image": image, "cpus": 2, "memory_mb": 8192},
                "agent": {"timeout_sec": 1200},
                "verifier": {"timeout_sec": 300},
            },
            dockerfile=None,
            instruction="Record one more turn.\n",
            test=None,
            solve=None,
        )
        for directory in ("environment/setup", "tests", "solution"):
            (root / directory).mkdir(parents=True, exist_ok=True)
        # Built on the base, so the image gets the Windows framework.
        (root / "environment/build.ps1").write_text("exit 0\n")
        (root / "environment/setup/setup.ps1").write_text("exit 0\n")
        (root / "solution/solve.ps1").write_text("exit 0\n")
        (root / "tests/test.ps1").write_text("python.exe .\\verify.py\nexit $LASTEXITCODE\n")
    else:
        scaffold_task(root)
    if kind == "vm":
        # The scaffold's Dockerfile, as a build on the VM base.
        edit_task_config(root, {"environment": {"cpus": 2, "image": image}})
        (root / "environment/Dockerfile").unlink()
        (root / "environment/build.sh").write_text(
            'mkdir -p "$ORBIT_HOME/output" && chown -R user:user "$ORBIT_HOME/output"\n'
        )
    (root / "tests/verify.py").write_text(
        "from pathlib import Path\n"
        "from orbit_verify import write\n"
        f"path = Path({OUTPUT[kind] + '/turns.txt'!r})\n"
        "turns = len(path.read_text().splitlines()) if path.is_file() else 0\n"
        "write({'reward': turns / 4})\n"
    )
    return load_tasks(root)[0]


async def _kept_stages(
    handle: str, task: ManifestTask, run_dir: Path, registry: ProviderRegistry
) -> list[str]:
    """What a kept solver still holds of the Task's stages, seen through a new attachment."""
    lock = RunLock.model_validate_json((run_dir / "lock.json").read_text())
    assert task.prepared_image is not None
    request = SandboxRequest(
        episode_id="inspection",
        os=task.spec.os,
        role=SandboxRole.SHARED,
        prepared_image=task.prepared_image,
        resources=task.spec.resources,
        network=task.spec.network,
        user=task.spec.image.user,
    )
    sandbox = await attach_retained(handle, request, lock=lock, providers=registry)
    try:
        if task.spec.os is OperatingSystem.WINDOWS:
            # The base's stage directories stay, empty.
            argv = [
                "powershell.exe",
                "-NoProfile",
                "-Command",
                "@('setup', 'tests') | ForEach-Object { $stage = \"C:\\ProgramData\\Orbit\\$_\"; "
                "if (Test-Path -LiteralPath $stage) { "
                "Get-ChildItem -LiteralPath $stage -Force | ForEach-Object FullName "
                '} else { "missing $stage" } }',
            ]
        else:
            argv = ["sh", "-c", "find /opt/orbit/setup /opt/orbit/tests 2>/dev/null; true"]
        listing = await sandbox.exec(argv)
    finally:
        await sandbox.retain(roles=("solver",), reason="inspected")
    assert listing.ok, listing.stderr
    return listing.stdout.split()


@dataclass
class _Chain:
    """One Task, Provider and scripted model; every episode serves its own Gateway."""

    kind: str
    tmp_path: Path
    provider: Provider
    registry: ProviderRegistry
    task: ManifestTask
    model: ScriptedModel
    upstream: str
    harness: Harness = field(default_factory=lambda: PiCliHarness(gateway_dialect=DIALECT))
    retained: list[str] = field(default_factory=list)

    async def episode(
        self,
        name: str,
        *,
        resume: Resume | None,
        retention: Literal["destroy", "keep", "snapshot"],
    ) -> EpisodeResult:
        gateway = Gateway(
            api_key="host-only", upstream=self.upstream, dialect=DIALECT, host="0.0.0.0"
        )
        gateway_url = await gateway.start()
        try:
            result = await run_episode(
                self.task,
                EpisodeProtocol(self.harness, resume=resume),
                self.registry,
                run_dir=self.tmp_path / name,
                gateway=gateway,
                gateway_url=gateway_url,
                model=MODEL,
                provenance=_inputs(self.task, self.harness, MODEL),
                sandbox_retention=SandboxRetentionConfig(solver=retention),
            )
        finally:
            await gateway.stop()
        self.retained.extend(item.handle for item in result.record.sandboxes if item.handle)
        return result

    def continuing(self, result: EpisodeResult, message: str | None = None) -> Resume:
        continued = load_continued_episode(result.run_dir, [self.task], RunConfig())
        continued.require_keeper(self.task)
        return build_resume(continued, self.task, RunConfig(), self.harness, self.registry, message)


@asynccontextmanager
async def _chain(
    kind: str,
    backend: str | None,
    tmp_path: Path,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    podman: Provider | None = None,
) -> AsyncIterator[_Chain]:
    if kind == "vm":
        request.getfixturevalue("docker_buildx")
    if backend == "qemu":
        request.getfixturevalue("kvm_host")
        # sandbox save opens a fresh Provider. Give it the chain's private disk store.
        monkeypatch.setattr("orbit.run.providers.qemu.provider.cache_root", lambda: tmp_path)
    provider: Provider = DockerProvider()
    image = ""
    if backend == "podman":
        provider = podman or podman_provider()
    elif backend is not None:
        provider, image = vm_provider(backend, tmp_path, windows=kind == "windows")
    registry = provider_registry(provider)
    if kind == "windows":
        monkeypatch.setattr("orbit.run.task_images.cache_root", lambda: tmp_path / "cache")
    turns = f"{OUTPUT[kind]}/turns.txt"
    model = ScriptedModel(
        command=f"mkdir -p {OUTPUT[kind]} && echo turn >> {turns} && wc -l < {turns}"
    )
    chain = _Chain(kind, tmp_path, provider, registry, _task(tmp_path, kind, image), model, "")
    chain.upstream = await model.start()
    try:
        yield chain
    finally:
        listed = {item["handle"] for item in await provider.list_retained()}
        # The latest first: a snapshot goes once no Sandbox booted from it is left.
        for handle in reversed(dict.fromkeys(chain.retained)):
            if handle in listed:
                await provider.destroy_retained(handle)
        await model.stop()


def _trajectory(result: EpisodeResult) -> AtifTrajectory:
    return AtifTrajectory.from_jsonl((result.run_dir / "trajectory.jsonl").read_bytes())


def _text(content: object) -> str:
    """A message's text, given as a string or as parts."""
    if isinstance(content, str):
        return content
    return "".join(
        str(getattr(part, "text", None) or (part.get("text") if isinstance(part, dict) else ""))
        for part in content or ()  # type: ignore[attr-defined]
    )


def _told(body: dict[str, Any]) -> str:
    """The last user message of a Chat Completions request: the turn's prompt."""
    users = [message for message in body.get("messages") or () if message.get("role") == "user"]
    return _text(users[-1].get("content")) if users else ""


KINDS = [
    pytest.param("container", None, id="container"),
    pytest.param("container", "podman", marks=pytest.mark.needs_podman, id="container-podman"),
    *(
        pytest.param(kind, backend.values[0], marks=backend.marks, id=f"{kind}-{backend.values[0]}")
        for kind in ("vm", "windows")
        for backend in VM_PROVIDERS
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "backend"), KINDS)
async def test_kept_episodes_continue_and_a_superseded_one_is_refused(
    tmp_path: Path,
    kind: str,
    backend: str | None,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _chain(kind, backend, tmp_path, request, monkeypatch) as chain:
        first = await chain.episode("first", resume=None, retention="keep")
        assert first.verdict.status is Status.COMPLETED, first.verdict.failure
        assert first.verdict.rewards == {"reward": 0.25}
        assert first.record.continuation is not None
        (kept_first,) = [item.handle for item in first.record.sandboxes if item.handle]
        assert await _kept_stages(kept_first, chain.task, first.run_dir, chain.registry) == []
        asked = len(chain.model.requests)
        second = await chain.episode(
            "second", resume=chain.continuing(first, MESSAGE), retention="keep"
        )
        assert second.verdict.status is Status.COMPLETED, second.verdict.failure
        assert second.verdict.rewards == {"reward": 0.5}
        # The model was told the message in place of the instruction, in the one session.
        told = [_told(body) for _, body in chain.model.requests[asked:]]
        assert told and all(prompt.startswith(f"{MESSAGE}\n\n---\n\n") for prompt in told), told

        # The earlier record still names the Sandbox, which now holds the second agent's
        # state; continuing from it is refused without touching that Sandbox.
        stale = await chain.episode("stale", resume=chain.continuing(first), retention="destroy")
        assert stale.verdict.status is not Status.COMPLETED
        assert stale.verdict.failure is not None
        assert "holds episode" in stale.verdict.failure.message

        third = await chain.episode("third", resume=chain.continuing(second), retention="destroy")
        assert third.verdict.status is Status.COMPLETED, third.verdict.failure
        assert third.verdict.rewards == {"reward": 0.75}

    assert first.record.continuation == second.record.continuation == third.record.continuation
    lock = RunLock.model_validate_json((third.run_dir / "lock.json").read_text())
    assert lock.resumed_from is not None
    assert lock.resumed_from.episode_id == second.record.episode_id
    assert lock.resumed_from.retention == "keep"
    assert lock.resumed_from.message is None
    told = RunLock.model_validate_json((second.run_dir / "lock.json").read_text()).resumed_from
    assert told is not None and told.message == MESSAGE
    assert [item.outcome for item in third.record.sandboxes] == ["destroyed"]

    # One native session, one trajectory segment per episode, each beginning at its prompt.
    segments = [_trajectory(result) for result in (first, second, third)]
    assert len({segment.root.session_id for segment in segments}) == 1
    for segment in segments:
        assert segment.root.steps[0].source == "user"
        assert sum(step.source == "user" for step in segment.root.steps) == 1
    # Each records the prompt it was sent: the message where the Run gave one.
    prompts = [text_of(segment.root.steps[0]) for segment in segments]
    instruction = chain.task.spec.instruction
    assert [prompt.split("\n\n---\n\n")[0] for prompt in prompts] == [
        instruction,
        MESSAGE,
        instruction,
    ]
    links = [
        ((segment.root.trajectory.extensions or {}).get(ORBIT) or {}).get("resumed_from")
        for segment in segments
    ]
    assert links[0] is None
    assert links[1] == {
        "episode_id": first.record.episode_id,
        "trajectory_id": segments[0].root.trajectory_id,
        "native_steps": len(segments[0].root.steps),
    }
    assert links[2]["native_steps"] == len(segments[0].root.steps) + len(segments[1].root.steps)
    assert "parse_issues" not in json.dumps(
        [segment.root.trajectory.extensions for segment in segments[1:]]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "backend"), KINDS)
async def test_a_snapshot_is_continued_by_concurrent_forks(
    tmp_path: Path,
    kind: str,
    backend: str | None,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _chain(kind, backend, tmp_path, request, monkeypatch) as chain:
        first = await chain.episode("first", resume=None, retention="snapshot")
        assert first.verdict.status is Status.COMPLETED, first.verdict.failure
        assert first.verdict.rewards == {"reward": 0.25}
        (saved,) = first.record.sandboxes
        assert (saved.requested, saved.outcome) == ("snapshot", "snapshotted")
        assert saved.handle is not None and saved.handle.startswith(f"{chain.provider.name}:")
        assert saved.handle in {item["handle"] for item in await chain.provider.list_retained()}

        # Each fork starts from the snapshot, not from the other's work.
        left, right = await asyncio.gather(
            chain.episode("left", resume=chain.continuing(first), retention="destroy"),
            chain.episode("right", resume=chain.continuing(first), retention="snapshot"),
        )
        for fork in (left, right):
            assert fork.verdict.status is Status.COMPLETED, fork.verdict.failure
            assert fork.verdict.rewards == {"reward": 0.5}
        assert [item.outcome for item in left.record.sandboxes] == ["destroyed"]

        third = await chain.episode("third", resume=chain.continuing(right), retention="destroy")
        assert third.verdict.status is Status.COMPLETED, third.verdict.failure
        assert third.verdict.rewards == {"reward": 0.75}

    for fork, source in ((left, first), (right, first), (third, right)):
        lock = RunLock.model_validate_json((fork.run_dir / "lock.json").read_text())
        assert lock.resumed_from is not None
        assert (lock.resumed_from.episode_id, lock.resumed_from.retention) == (
            source.record.episode_id,
            "snapshot",
        )
        # The Task's image is recorded as prepared, the snapshot as what actually booted.
        assert lock.image.prepared_identity == chain.task.prepared_image.prepared_identity
    segments = [_trajectory(result) for result in (first, left, right, third)]
    assert len({segment.root.session_id for segment in segments}) == 1
    assert "parse_issues" not in json.dumps(
        [segment.root.trajectory.extensions for segment in segments[1:]]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "backend"), KINDS)
async def test_a_kept_solver_saved_later_is_continued_from_its_snapshot(
    tmp_path: Path,
    kind: str,
    backend: str | None,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``orbit sandbox save`` turns a kept solver into a snapshot after its episode, from a
    process that never drove it, and the episode is then continued from the snapshot in the
    same native session."""
    async with _chain(kind, backend, tmp_path, request, monkeypatch) as chain:
        first = await chain.episode("first", resume=None, retention="keep")
        assert first.verdict.status is Status.COMPLETED, first.verdict.failure
        (kept,) = [item.handle for item in first.record.sandboxes if item.handle]
        settings = chain.registry.settings.sandbox
        handle = await save_kept_solver(first.run_dir, settings)
        chain.retained.append(handle)
        listed = {item["handle"] for item in await chain.provider.list_retained()}
        assert handle in listed and kept not in listed
        # Saved once: a second save names the same snapshot.
        assert await save_kept_solver(first.run_dir, settings) == handle

        second = await chain.episode("second", resume=chain.continuing(first), retention="keep")
        assert second.verdict.status is Status.COMPLETED, second.verdict.failure
        assert second.verdict.rewards == {"reward": 0.5}
        lock = RunLock.model_validate_json((second.run_dir / "lock.json").read_text())
        assert lock.resumed_from is not None
        assert (lock.resumed_from.retention, lock.resumed_from.handle) == ("snapshot", handle)
    segments = [_trajectory(result) for result in (first, second)]
    assert len({segment.root.session_id for segment in segments}) == 1


@pytest.mark.asyncio
@pytest.mark.needs_podman
async def test_a_snapshot_saved_on_one_machine_continues_on_another(
    tmp_path: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two machines' Podman stores that share a directory: a kept solver saved through one
    continues through the other, which loads the snapshot and the Task's image from there,
    as the same image, and destroys it there."""
    base = podman_provider()
    assert isinstance(base, PodmanProvider)
    store = store_path(base.config)
    # Beside the store, on the machine's disk: a test's temporary directory may be in memory.
    shared = store.parent / f"shared-{secrets.token_hex(4)}"
    config = base.config.model_copy(update={"shared_fs_dir": str(shared)})
    here = PodmanProvider(config)
    there = PodmanProvider(config.model_copy(update={"store_dir": f"{store}-other"}))
    try:
        async with _chain("container", "podman", tmp_path, request, monkeypatch, here) as chain:
            first = await chain.episode("first", resume=None, retention="keep")
            assert first.verdict.status is Status.COMPLETED, first.verdict.failure
            handle = await save_kept_solver(first.run_dir, chain.registry.settings.sandbox)
            chain.retained.append(handle)
            identity = handle.removeprefix("podman:snapshot:")
            assert (shared / "snapshots" / f"{identity}.json").is_file()
            assert handle in {item["handle"] for item in await there.list_retained()}

            # The other machine's Run, its Task's image prepared there first, as a Run's is.
            registry = provider_registry(there)
            task = load_tasks(tmp_path / "continued")[0]
            await registry.select([task], snapshots=False)
            task.prepared_image = await prepare_task_image(task, there)
            assert chain.task.prepared_image is not None
            assert task.prepared_image.prepared_identity == (
                chain.task.prepared_image.prepared_identity
            )
            other = _Chain(chain.kind, tmp_path, there, registry, task, chain.model, chain.upstream)
            resume = other.continuing(first)
            second = await other.episode("second", resume=resume, retention="keep")
            try:
                assert second.verdict.status is Status.COMPLETED, second.verdict.failure
                assert second.verdict.rewards == {"reward": 0.5}
                lock = RunLock.model_validate_json((second.run_dir / "lock.json").read_text())
                assert lock.resumed_from is not None and lock.resumed_from.handle == handle
                loaded = Path(f"{store}-other") / "snapshots" / f"{identity}.json"
                assert json.loads(loaded.read_text())["written_out"] is True
            finally:
                for kept in reversed(other.retained):
                    if kept != handle:
                        await there.destroy_retained(kept)
            await there.destroy_retained(handle)
            assert not (shared / "snapshots" / f"{identity}.json").exists()
            for leaf in (here, there):
                assert handle not in {item["handle"] for item in await leaf.list_retained()}
            # The machine that saved it drops its copy when it next collects.
            await here._collect()
            assert not (store / "snapshots" / f"{identity}.json").exists()
        segments = [_trajectory(result) for result in (first, second)]
        assert len({segment.root.session_id for segment in segments}) == 1
    finally:
        shutil.rmtree(shared, ignore_errors=True)
