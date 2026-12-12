"""``[[verifier.collect]]``: commands run in the solver just before the agent's work is copied
or saved for a verifier, whose failures never fail the Episode."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from tests.support import (
    MemorySandbox,
    RoundsProvider,
    TurnsHarness,
    Verifiers,
    edit_task_config,
    provider_registry,
    rounds_task,
)
from tests.unit.test_runtime_contracts import DIGEST, make_lock

from orbit.core.config import SandboxRetentionConfig
from orbit.core.errors import AgentError
from orbit.core.sandbox import ExecResult, PreparedTaskImage
from orbit.core.verdict import Status
from orbit.run import guestd
from orbit.run.episode import _Artifacts, run_episode
from orbit.run.framework import WORKDIR_RECORD
from orbit.run.protocol import episode_protocol
from orbit.run.protocol.episode_protocol import EpisodeProtocol
from orbit.run.provenance import ProvenanceInputs
from orbit.run.tasksets.manifest import ManifestTask, load_tasks

pytestmark = pytest.mark.unit

IMAGE = PreparedTaskImage(
    kind="container",
    source="external-ref",
    input_identity=DIGEST,
    runtime_ref="image@" + DIGEST,
    prepared_identity=DIGEST,
    resolved_reference="image@" + DIGEST,
)
HOME = "/home/user"


def _task(tmp_path: Path, hooks: list[dict[str, Any]], **options: Any) -> ManifestTask:
    root = rounds_task(tmp_path, **options).folder.root
    edit_task_config(root, {"verifier": {"collect": hooks}})
    task = load_tasks(root)[0]
    task.prepared_image = IMAGE
    return task


async def _run(tmp_path: Path, provider: RoundsProvider, task: ManifestTask, harness: Any) -> Any:
    lock = make_lock()
    rounds = task.spec.validation_rounds
    return await run_episode(
        task,
        EpisodeProtocol(harness, validation_rounds=rounds),
        provider_registry(provider),
        run_dir=tmp_path / "runs",
        sandbox_retention=SandboxRetentionConfig(),
        provenance=ProvenanceInputs(
            source=lock.task.source,
            agent=lock.agent,
            gateway=lock.gateway,
            config_hash=lock.config_hash,
            framework=lock.framework,
            validation_rounds=rounds,
        ),
    )


def _events(monkeypatch: pytest.MonkeyPatch, results: dict[str, ExecResult] | None = None):  # type: ignore[no-untyped-def]
    """What happens to the work, in order: each hook as the Sandbox it ran in, its command,
    account and directory; each save; each verifier stage; each artifact copied."""
    events: list[tuple[Any, ...]] = []
    exec_ = MemorySandbox.exec
    snapshot = MemorySandbox.snapshot

    async def exec(self: MemorySandbox, argv: Any, **options: Any) -> ExecResult:
        command, account = list(argv), None
        if command[:2] == [guestd.PYTHON["linux"], "-c"] and command[2] == episode_protocol._RUN_AS:
            account, command = command[3], command[4:]
        if command[:2] == ["bash", "-c"]:
            events.append(("hook", self.sandbox_id, command[2], account, options.get("cwd")))
            if results and command[2] in results:
                return results[command[2]]
        if command[:1] == ["bash"] and command[-1].endswith("/test.sh"):
            events.append(("stage", self.sandbox_id, command[-1], options.get("cwd")))
        return await exec_(self, argv, **options)

    async def snapshotted(self: MemorySandbox, **options: Any) -> Any:
        events.append(("save", self.sandbox_id))
        return await snapshot(self, **options)

    async def collect(
        self: _Artifacts, sandbox: MemorySandbox, path: str, *_: Any, **__: Any
    ) -> None:
        events.append(("copy", sandbox.sandbox_id, path))

    monkeypatch.setattr(MemorySandbox, "exec", exec)
    monkeypatch.setattr(MemorySandbox, "snapshot", snapshotted)
    monkeypatch.setattr(_Artifacts, "collect", collect)
    return events


@pytest.mark.asyncio
async def test_hooks_run_in_order_before_each_verifier_receives_the_work(
    tmp_path: Path, verifiers: Verifiers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before each validation round's save and before tests/, in the solver the agent left,
    where the agent starts, as the framework or the account a hook names."""
    events = _events(monkeypatch)
    hooks = [{"command": "git diff > /tmp/agent.patch"}, {"command": "dump", "user": "postgres"}]
    provider, harness = RoundsProvider(), TurnsHarness()
    result = await _run(tmp_path, provider, _task(tmp_path, hooks, rounds=1), harness)

    assert result.verdict.status is Status.COMPLETED, result.verdict.failure
    first, second = harness.sandboxes
    hooked = [
        ("hook", first, "git diff > /tmp/agent.patch", None, HOME),
        ("hook", first, "dump", "postgres", HOME),
    ]
    stages = [event for event in events if event[0] in ("hook", "save", "stage")]
    assert stages[:3] == [*hooked, ("save", first)]
    assert stages[3][::2] == ("stage", "/opt/orbit/validation/test.sh")
    assert stages[4:] == [
        *[(kind, second, *rest) for kind, _, *rest in hooked],
        ("stage", second, "/opt/orbit/tests/test.sh", HOME),
    ]


@pytest.mark.asyncio
async def test_hooks_run_before_the_artifacts_are_copied_for_a_separate_verifier(
    tmp_path: Path, verifiers: Verifiers, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = _events(monkeypatch)
    task = _task(
        tmp_path,
        [{"command": "cp work.txt /tmp/kept.txt"}],
        rounds=0,
        validation_dir=False,
        mode="separate",
        artifacts=["/tmp/kept.txt"],
    )
    harness = TurnsHarness()
    result = await _run(tmp_path, RoundsProvider(), task, harness)

    assert result.verdict.status is Status.COMPLETED, result.verdict.failure
    (solver,) = harness.sandboxes
    moved = [event for event in events if event[0] in ("hook", "copy")]
    assert moved == [
        ("hook", solver, "cp work.txt /tmp/kept.txt", None, HOME),
        ("copy", solver, "/tmp/kept.txt"),
    ]


@pytest.mark.asyncio
async def test_a_hook_that_fails_is_logged_and_the_next_runs_and_the_work_is_scored(
    tmp_path: Path, verifiers: Verifiers, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = _events(
        monkeypatch,
        {
            "exit 3": ExecResult(exit_code=3, stderr="no database"),
            "sleep 99": ExecResult(exit_code=None, timed_out=True),
        },
    )
    raised = MemorySandbox.exec

    async def broken(self: MemorySandbox, argv: Any, **options: Any) -> ExecResult:
        if list(argv) == ["bash", "-c", "lost"]:
            raise ConnectionError("the guest went away")
        return await raised(self, argv, **options)

    monkeypatch.setattr(MemorySandbox, "exec", broken)
    hooks = [
        {"command": "exit 3"},
        {"command": "sleep 99", "timeout_sec": 1},
        {"command": "lost"},
        {"command": "true"},
    ]
    task = _task(tmp_path, hooks, rounds=0, validation_dir=False)
    result = await _run(tmp_path, RoundsProvider(), task, TurnsHarness())

    assert result.verdict.status is Status.COMPLETED, result.verdict.failure
    assert result.verdict.rewards == {"reward": 0.33}
    assert [event[2] for event in events if event[0] == "hook"] == ["exit 3", "sleep 99", "true"]
    trace = [
        json.loads(line)
        for line in (result.run_dir / "trace.execution.jsonl").read_text().splitlines()
    ]
    failed = [record["data"] for record in trace if record.get("message") == "collect hook failed"]
    assert failed == [
        {"hook": 1, "exit_code": 3, "timed_out": False},
        {"hook": 2, "exit_code": None, "timed_out": True},
        {"hook": 3, "error": "ConnectionError"},
    ]
    # Each is recorded as the Task's command, the one that never ran too.
    commands = [
        record
        for record in trace
        if record.get("component") == "task-collect" and record["kind"] == "command_finished"
    ]
    assert [record["outcome"] for record in commands] == [
        "failed",
        "timed_out",
        "failed",
        "succeeded",
    ]


@pytest.mark.asyncio
async def test_a_solver_put_back_to_the_last_submission_keeps_what_its_round_collected(
    tmp_path: Path, verifiers: Verifiers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hooks ran before that round's save; nothing they read runs in a solver booted from
    it, so they do not run again there."""
    events = _events(monkeypatch)
    harness = TurnsHarness(stops={2: AgentError("the agent failed")})
    task = _task(tmp_path, [{"command": "snapshot-state"}], rounds=3)
    result = await _run(tmp_path, RoundsProvider(), task, harness)

    assert result.verdict.status is Status.AGENT_ERROR
    assert [event[1] for event in events if event[0] == "hook"] == [harness.sandboxes[0]]


@pytest.mark.asyncio
async def test_without_a_directory_of_its_own_the_agent_starts_in_its_image_s_workdir(
    tmp_path: Path, verifiers: Verifiers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where the framework recorded the WORKDIR a container image runs its command in, the
    agent starts there, and so do its hooks and its relative artifacts."""
    events = _events(monkeypatch)
    created = MemorySandbox.__init__

    def framed(self: MemorySandbox, *args: Any, **options: Any) -> None:
        created(self, *args, **options)
        self.files[WORKDIR_RECORD] = b"/app\n"

    monkeypatch.setattr(MemorySandbox, "__init__", framed)
    started: list[str] = []
    harness = TurnsHarness()
    turn = harness._turn

    async def recorded(prompt: str, sandbox: Any, session: Any, timeout_sec: float) -> Any:
        started.append(session.start_dir)
        return await turn(prompt, sandbox, session, timeout_sec)

    monkeypatch.setattr(harness, "_turn", recorded)
    task = _task(
        tmp_path,
        [{"command": "cp out.txt /tmp/kept.txt"}],
        rounds=0,
        validation_dir=False,
        mode="separate",
        artifacts=["out.txt"],
    )
    result = await _run(tmp_path, RoundsProvider(), task, harness)

    assert result.verdict.status is Status.COMPLETED, result.verdict.failure
    (solver,) = harness.sandboxes
    assert started == ["/app"]
    moved = [event for event in events if event[0] in ("hook", "copy")]
    assert moved == [
        ("hook", solver, "cp out.txt /tmp/kept.txt", None, "/app"),
        ("copy", solver, "/app/out.txt"),
    ]
