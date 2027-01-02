"""The episode protocol: how one Task becomes one Episode.

Provision a sandbox, prepare it, let the agent work, score what it left behind.

Three properties are enforced here rather than trusted to task authors: verification and
oracle material is absent while the evaluated agent runs, every phase has a deadline,
and teardown happens on every path out. Tasks own literal paths inside the image-declared
agent home; Orbit owns only staging time, its root-only framework directory and the
verifier directory a result is written to.

An agent that receives validation rounds works in turns, each after the first in a solver
booted from the snapshot the turn before it left, with the result of ``validation/`` on
that snapshot, or of ``tests/`` for a Task without it, as its prompt.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import itertools
import json
import logging
import math
import shutil
import time
from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Literal, cast

from atif.v2 import (
    FinalMetrics,
    Step,
    StepMetrics,
)

from orbit.core.config import RunTimeouts
from orbit.core.env import PolicyCommand
from orbit.core.episode import (
    AgentTime,
    ArtifactSink,
    EpisodeContext,
    EpisodeContinuation,
    Phase,
    TurnCursor,
)
from orbit.core.errors import (
    AgentError,
    AgentUnsupportedError,
    AllocationEndedError,
    BudgetExceededError,
    ConfigError,
    EnvironmentError_,
    GuestUnreachableError,
    ModelProviderError,
    NativeContinuationError,
    PhaseTimeoutError,
    ProviderCapabilityError,
    ProviderCapacityError,
    ProviderStartError,
    ResourceExhaustedError,
    RetentionFinalizationError,
    SandboxHandOff,
    SubscriptionAuthenticationError,
    SubscriptionEntitlementError,
    TaskError,
    TrajectoryConversionError,
    VerificationInfrastructureError,
    VerifierOutputError,
)
from orbit.core.harness import (
    AutonomousHarness,
    EffectiveAgentResources,
    Harness,
    NativeContinuation,
    PolicyHarness,
    ResumeSupport,
    TrajectoryParseContext,
)
from orbit.core.lock import OrbitVerifyProvenance, ResumedFrom, SandboxProvenance
from orbit.core.result import (
    EpisodeProgress,
    FailureInfo,
    PhaseTiming,
    Segment,
    ValidationFeedback,
    ValidationRound,
)
from orbit.core.sandbox import (
    ExecOutputSink,
    ExecResult,
    Identity,
    PreparedTaskImage,
    ResolvedImage,
    ResourceAllocation,
    RetainedSandbox,
    Sandbox,
    SandboxRequest,
    SandboxRole,
)
from orbit.core.task import Stage, Task
from orbit.core.taskspec import (
    NetworkMode,
    NetworkPolicy,
    OperatingSystem,
    StdioMcpServer,
    VerificationMode,
)
from orbit.core.trace import (
    PhaseFinished,
    PhaseStarted,
    PolicyApplied,
    TrajectoryLink,
    read_jsonl,
)
from orbit.core.trajectory import (
    ORBIT,
    AtifTrajectory,
    TrajectoryBuilder,
    agent_metadata,
    text_of,
)
from orbit.core.verdict import Status, Verdict
from orbit.run import artifact_files, guestd
from orbit.run.envs import DEFAULT_MAX_STEPS, DEFAULT_STALL_LIMIT, SandboxEnv
from orbit.run.framework import IMAGE_WORKDIR
from orbit.run.harnesses import credential_files
from orbit.run.harnesses.base import redact_invocation_streams
from orbit.run.harnesses.builtin import NopHarness, OracleHarness, solution_dir
from orbit.run.protocol.log_mirror import (
    FINAL_SYNC_TIMEOUT_SEC,
    SYNC_INTERVAL_SEC,
    SYNC_TIMEOUT_SEC,
    LogMirror,
)
from orbit.run.protocol.provisioning import (
    acquire,
    network_settings,
    provision_validation_verifier,
    provision_verifier,
    shown_directory,
    solver_request,
    verifier_request,
    viewed_volumes,
)
from orbit.run.recording import (
    BlobStore,
    CommandRecorder,
    RedactingBlobSink,
    Redactor,
    atomic_write_json,
    copy_trajectory,
    execution_logging,
    redact_files,
    scoring_trajectory,
    trajectory_text_blobs,
    write_trajectory,
)
from orbit.run.tasksets import harbor
from orbit.run.verification import (
    install_agent_judge,
    installed_orbit_verify,
    judge_kinds,
    verifier_judge_config,
)
from orbit_verify import MAX_FEEDBACK_BYTES, JudgeInvocation, read_result

__all__ = [
    "SETUP_TIMEOUT_SEC",
    "EpisodeProtocol",
    "HandedOff",
    "Resume",
    "ReverificationProtocol",
    "SolverSnapshot",
    "agent_episode",
    "validation_rounds",
]

#: How long past the agent deadline the Host waits. The guest enforces that deadline
#: itself and stops the agent's process tree before it replies, so evidence capture begins
#: after the agent stopped; this margin only bounds a guest that no longer replies.
AGENT_STOP_GRACE_SEC = 60.0

#: How an agent's run can end early. Its work is still verified, as in Harbor.
_AGENT_STOPS = (PhaseTimeoutError, BudgetExceededError, AgentError)

#: Upper bound on the setup phase: a guard against a hung setup, not a scored budget.
SETUP_TIMEOUT_SEC = 1800.0

#: How much of each file in the verifier directory a verifier stage that ended in an error
#: leaves in the episode's records: the end of it; its Sandbox, kept, holds the whole.
MAX_VERIFIER_LOG_BYTES = 16 * 1024 * 1024

#: Upper bound on waiting for room for the solver a validation round or a move boots, such as
#: GPUs another Run took while the round's verifier ran, and how long it waits between tries;
#: a framework guard outside the agent's time.
BOOT_WAIT_SEC = 1800.0
BOOT_RETRY_SEC = 10.0

#: Upper bound on sanitizing a solver and saving it as the snapshot its verifier, or a
#: validation round, boots from: a guard against a hung save, outside the verifier's budget.
SNAPSHOT_TIMEOUT_SEC = 1800.0

#: Before a Sandbox's deadline, what stopping the agent, copying its logs and sanitizing the
#: solver take, which the agent's run leaves for them; the save itself is the Provider's.
MOVE_MARGIN_SEC = 120.0
#: Less than this left in a Sandbox before its deadline, a turn does not start there: the
#: solver moves first.
MIN_TURN_SEC = 60.0

#: The prompt that resumes a turn its Sandbox's deadline cut, in the solver booted where it
#: goes on. Framework-owned and neutral: it says what happened and how much time is left.
MOVED_PROMPT = (
    "Your work was interrupted and moved to another machine. Your files are as you left "
    "them, but every process you were running, and any command in progress, was stopped. "
    "Continue the task."
)
#: After a move's prompt and last in a validation round's: what is left of the agent's time.
TIME_LEFT = "Time left: {minutes} minutes."

#: Below the instruction, first, the terms of the agent's work, from these sentences
#: (:func:`_terms`): that ending its turn submits its work, what each validation round gives
#: it where it has rounds, and its time, which all its turns share, and what is scored if
#: that time runs out; in a Run that skips verification, nothing is submitted or scored, so
#: only its time. Framework-owned and minimal: what the agent's work is checked against,
#: and how, is the Task's to say, if anything.
TIME_LIMIT = "Your time limit is {minutes} minutes."
TIME_SHARED = "Your time limit is {minutes} minutes for all your turns together."
SUBMITTED_FINAL = (
    "Ending your turn submits your work as final: it is scored as you leave it, and you "
    "cannot change it afterwards."
)
SUBMITTED = "Ending your turn submits your work."
#: Validation rounds, counted: how many of the agent's submissions get one.
COUNTED_ROUNDS = (
    "{first} {are} {rounds}: {each} checked, and you are then resumed with its "
    "score and any feedback, to improve your work{free}. Your submission after {them} is "
    "final: it is scored as you leave it, and you cannot change it afterwards."
)
#: Within a round's sentence.
ROUNDS_FREE = "; the checks do not use your time"
#: Last: what is scored if the agent's time runs out.
TIME_OUT = (
    "If your time runs out first, you are stopped at once and your work is scored as it is "
    "at that moment."
)
#: Last, in a Run that skips verification.
TIME_OUT_UNSCORED = "If your time runs out first, you are stopped at once."
#: Where its turns may end in rounds: its last submission, as a cut turn's work is not one.
TIME_OUT_SUBMITTED = (
    "If your time runs out first, you are stopped at once and your latest submission is "
    "scored instead, without anything you changed after it; if you have not submitted yet, "
    "your work is scored as it is at that moment."
)
#: In the prompt of the round after which no other follows.
LAST_ROUND = "No validation rounds are left: your next submission is final."
#: Below the instruction, last, the machine the agent has, each one of a Sandbox of several
#: nodes, as its Sandbox was given it: tools in a container can report the host's instead.
#: Framework-owned and neutral: it states the agent's limits, never how to do the Task.
MACHINE_NOTE = (
    "{machine}: {resources}. Tools that report the machine's size can show more of the host "
    "than that; these are your limits."
)
#: After it, for a Sandbox of several nodes: how the agent, on the first, reaches the others.
NODES_NOTE = (
    "They are {names}, and you are on {first}. ssh {node} COMMAND runs a command on {target}, "
    "and scp copies to it. /shared is one directory that every machine sees; every other path "
    "is each machine's own. A file created in /shared can take up to half a minute to appear on "
    "another machine that was already looking for it, and appending to one file from several "
    "machines at once can lose data."
)


#: Where the framework's own machinery goes. Under a root-owned, root-only directory,
#: which is the whole point: the tests stage holds the scorer, and timing alone — being
#: uploaded only when needed — would keep it from the agent only by schedule. Permissions
#: are a better guarantee than a schedule.
#:
#: It also leaves exactly two roots in a sandbox: this one, which belongs to the framework
#: and which the agent cannot read, and the agent's home, which is entirely its own.
@dataclass(frozen=True)
class _StageLayout:
    root: PurePath

    @property
    def verification(self) -> PurePath:
        """Per-invocation data, separate from the Task's staged files and reward output."""
        return self.root / "verification"

    def path(self, *parts: str) -> PurePath:
        return self.root.joinpath(*parts)


def _layout(operating_system: OperatingSystem) -> _StageLayout:
    root: PurePath = (
        PureWindowsPath("C:/ProgramData/Orbit")
        if operating_system is OperatingSystem.WINDOWS
        else PurePosixPath("/opt/orbit")
    )
    return _StageLayout(root)


def _verifier_dir(operating_system: OperatingSystem) -> PurePath:
    """Where verification writes ``reward.json``: Harbor's verifier directory.

    macOS seals its root volume, so the directory sits below the framework's own root there.
    """
    if operating_system is OperatingSystem.WINDOWS:
        return PureWindowsPath("C:/logs/verifier")
    if operating_system is OperatingSystem.MACOS:
        return PurePosixPath("/opt/orbit/logs/verifier")
    return PurePosixPath("/logs/verifier")


#: Gives the verifier directory to the framework alone, empty. The agent may have made the
#: path, or a link at it, as its own account or with sudo, so a link or file where a
#: directory belongs is removed rather than followed, the parent becomes root's and only
#: root may change it, and the directory is made anew, readable by root alone.
_POSIX_VERIFIER_RESET = """set -eu
parent="$1" verifier="$2"
if [ -L "$parent" ] || { [ -e "$parent" ] && [ ! -d "$parent" ]; }; then rm -f -- "$parent"; fi
mkdir -p -- "$parent"
chown -- 0:0 "$parent"
chmod -- go-w "$parent"
rm -rf -- "$verifier"
mkdir -m 0700 -- "$verifier"
"""

#: Keep the verification data private before letting the verifier traverse the root.
_VERIFIER_USER_GRANT = """set -eu
user="$1" framework="$2" stage="$3" verification="$4" verifier="$5"
chmod -- 0700 "$verification"
chown -R -- "$user" "$verification" "$verifier"
if [ -n "$stage" ]; then chown -R -- "$user" "$stage"; fi
chmod -- o+x "$framework"
"""

#: Runs a command as ``[verifier].user``, by name or uid, as Harbor runs its verifier: the
#: framework's own Python drops to the account, with its home, and replaces itself. Its
#: library is the framework's alone, so everything is found before the drop.
_RUN_AS = """import os, pwd, shutil, sys
user, command = sys.argv[1], sys.argv[2:]
entry = pwd.getpwuid(int(user)) if user.isdigit() else pwd.getpwnam(user)
program = shutil.which(command[0]) or command[0]
os.initgroups(entry.pw_name, entry.pw_gid)
os.setgid(entry.pw_gid)
os.setuid(entry.pw_uid)
os.environ.update(HOME=entry.pw_dir, USER=entry.pw_name, LOGNAME=entry.pw_name)
os.execv(program, command)
"""

#: Removes the verifier directory unless its parent is a link, which is the agent's own.
_POSIX_VERIFIER_REMOVE = """set -eu
if [ -d "$1" ] && [ ! -L "$1" ]; then rm -rf -- "$2"; fi
"""

#: The same on Windows, where any account may create a directory at the root of C:. An
#: entry's own attributes are read without following a link, a link is deleted as a link,
#: and a tree is walked without entering one. Both directories are owned by Administrators
#: and the verifier directory grants only SYSTEM and Administrators, which the agent's
#: limited token is not; it is created with that descriptor, so it never has another.
_WINDOWS_VERIFIER_ENTRIES = """$ErrorActionPreference = 'Stop'
$isDirectory = [int][IO.FileAttributes]::Directory
$isLink = [int][IO.FileAttributes]::ReparsePoint
function Get-Entry([string]$Path) {
    if ([IO.File]::Exists($Path) -or [IO.Directory]::Exists($Path)) {
        return [int][IO.File]::GetAttributes($Path)
    }
    return $null
}
function Test-Directory($Attributes) {
    if ($null -eq $Attributes) { return $false }
    return (($Attributes -band $isDirectory) -ne 0) -and (($Attributes -band $isLink) -eq 0)
}
function Remove-Entry([string]$Path) {
    $attributes = Get-Entry $Path
    if ($null -eq $attributes) { return }
    $directory = ($attributes -band $isDirectory) -ne 0
    if (($attributes -band $isLink) -ne 0) {
        if ($directory) { [IO.Directory]::Delete($Path) } else { [IO.File]::Delete($Path) }
        return
    }
    [IO.File]::SetAttributes($Path, [IO.FileAttributes]::Normal)
    if ($directory) {
        foreach ($child in [IO.Directory]::GetFileSystemEntries($Path)) { Remove-Entry $child }
        [IO.Directory]::Delete($Path)
    } else {
        [IO.File]::Delete($Path)
    }
}
"""

_WINDOWS_VERIFIER_RESET = """
$system = [Security.Principal.SecurityIdentifier]::new('S-1-5-18')
$admins = [Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
$users = [Security.Principal.SecurityIdentifier]::new('S-1-5-32-545')
function Protect-Directory([string]$Path, [bool]$Listed) {
    $acl = [Security.AccessControl.DirectorySecurity]::new()
    $acl.SetAccessRuleProtection($true, $false)
    $acl.SetOwner($admins)
    $inherit = [Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit'
    foreach ($sid in @($system, $admins)) {
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            $sid, 'FullControl', $inherit, 'None', 'Allow'))
    }
    if ($Listed) {
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            $users, 'ReadAndExecute', 'None', 'None', 'Allow'))
    }
    [IO.Directory]::CreateDirectory($Path, $acl) | Out-Null
    Set-Acl -LiteralPath $Path -AclObject $acl
}
if (-not (Test-Directory (Get-Entry $parent))) { Remove-Entry $parent }
Protect-Directory $parent $true
Remove-Entry $verifier
Protect-Directory $verifier $false
"""

_WINDOWS_VERIFIER_REMOVE = """
if (Test-Directory (Get-Entry $parent)) { Remove-Entry $verifier }
"""


def _verifier_dir_command(operating_system: OperatingSystem, *, remove: bool) -> list[str]:
    directory = _verifier_dir(operating_system)
    if operating_system is not OperatingSystem.WINDOWS:
        script = _POSIX_VERIFIER_REMOVE if remove else _POSIX_VERIFIER_RESET
        return ["sh", "-c", script, "sh", str(directory.parent), str(directory)]
    return _powershell(
        f"$parent = {_powershell_literal(str(directory.parent))}; "
        f"$verifier = {_powershell_literal(str(directory))}\n"
        + _WINDOWS_VERIFIER_ENTRIES
        + (_WINDOWS_VERIFIER_REMOVE if remove else _WINDOWS_VERIFIER_RESET)
    )


def _sandbox_path(operating_system: OperatingSystem, root: str, *parts: str) -> str:
    path_type = PureWindowsPath if operating_system is OperatingSystem.WINDOWS else PurePosixPath
    return str(path_type(root).joinpath(*parts))


def _powershell(command: str) -> list[str]:
    return ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command]


def _powershell_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _powershell_list(values: Sequence[str]) -> str:
    return "@(" + ",".join(_powershell_literal(value) for value in values) + ")"


@dataclass(frozen=True)
class Resume:
    """Continue an earlier episode's native session instead of launching anew.

    ``trajectory`` is the earlier episode's, which tells where this episode's part of the
    native session begins. A kept solver is reconnected for this episode's request by
    ``attach``; a snapshot, named by ``source.handle``, boots a new solver; ``native_logs``,
    the earlier episode's copies of the Harness's logs, are restored into a new solver of
    the Task's image, where nothing else of the earlier one is.
    """

    source: ResumedFrom
    trajectory: AtifTrajectory | None
    attach: Callable[[SandboxRequest], Awaitable[Sandbox]] | None = None
    native_logs: Path | None = None


@dataclass
class _Solver:
    """The Sandbox the agent's state is in: the first solver, or the one the last validation
    round or move booted, and the earlier ones, saved, whose snapshots the lease holds."""

    sandbox: Sandbox
    image: PreparedTaskImage | None
    """The image the Run's requests name, which a Sandbox booted from a round's snapshot
    names too, whatever a scheduler's Node prepared for it."""
    saved: bool = False
    """Set once it is being saved as a snapshot: saving stops it, and the lease then holds
    the snapshot in its place."""
    rounds: list[str] = field(default_factory=list)
    """The snapshot the last validation round or move saved, which the current solver runs
    on; the lease holds any earlier one that could not be destroyed yet."""
    booted_from: str | None = None
    """That snapshot's handle."""
    continuation: NativeContinuation | None = None
    """The native session the agent's work goes on in, once one was reported."""
    submitted: str | None = None
    """The snapshot of the agent's last submission, the state the last validation round
    saved, which ``tests/`` scores instead where a later turn is ``cut``: kept through moves
    until a later round saves another or the episode ends."""
    cut: bool = False
    """Set where the agent's last turn did not end by itself: its time or a Gateway limit ran
    out, or its program failed."""

    def held(self) -> list[str]:
        """The snapshots it holds: the one it runs on and its last submission."""
        held = list(self.rounds)
        if self.submitted is not None and self.submitted not in held:
            held.append(self.submitted)
        return held


@dataclass
class _AgentTime:
    """The agent's time: ``total`` across all its turns, of which ``used`` is spent, and the
    run going on since ``running`` (monotonic), if one is."""

    total: float
    used: float = 0.0
    running: float | None = None

    @property
    def remaining(self) -> float:
        """What is left."""
        return self.total - self.used

    @property
    def spent(self) -> float:
        """What is spent, the run going on included."""
        return self.used + (time.monotonic() - self.running if self.running is not None else 0)


@dataclass(frozen=True)
class _Cut:
    """A turn its Sandbox's deadline cut, or kept from starting, to go on in the solver
    booted where it can: with ``prompt`` and ``continuation``, as it was to start, unless it
    ``ran``, when the agent's session resumes with the prompt that says so."""

    prompt: str | None
    continuation: NativeContinuation | None
    ran: bool


@dataclass(frozen=True)
class _Turn:
    """How a turn's next run goes on: with ``prompt``, or the instruction where none, in
    ``continuation``, giving validation round ``round_index``'s result, or resuming the move
    of ``segment``; once it ``moved``, a solver too brief to start it in ends the episode."""

    prompt: str | None = None
    continuation: NativeContinuation | None = None
    round_index: int | None = None
    segment: int | None = None
    moved: bool = False

    def cursor(self, *, ran: bool) -> TurnCursor:
        """Where it goes on in the episode's next process, after a move whose cut run ``ran``."""
        return TurnCursor(
            began="moved",
            prompt=self.prompt,
            continuation=self.continuation,
            ran=ran,
            round=self.round_index,
            segment=self.segment,
        )


class _Moved(Exception):
    """The agent's run its Sandbox's deadline cut, which goes on where the solver moves, in
    the native ``continuation`` it left."""

    def __init__(self, continuation: NativeContinuation) -> None:
        super().__init__("the agent's run was cut as its solver moves")
        self.continuation = continuation


class _HandedOff(Exception):
    """The solver a move or a validation round was to boot from snapshot ``handle``, planning
    ``planned`` saves, goes on in the episode's next process, which its Provider made the
    snapshot durable for."""

    def __init__(self, handle: str, planned: int) -> None:
        super().__init__(f"the solver goes on from snapshot {handle} in the episode's next process")
        self.handle = handle
        self.planned = planned


class HandedOff(Exception):
    """The episode goes on in its next process: its Provider holds no solver past this one's
    deadline, so the episode goes on from ``snapshot``, which ``provider`` holds, in a solver
    planning ``planned_saves``, as ``turn`` says, with the agent's time and native
    ``session`` it had. Raised once this process's part of the episode is torn down, without
    its verification."""

    def __init__(
        self,
        *,
        snapshot: RetainedSandbox | None,
        provider: str,
        image: PreparedTaskImage | None,
        planned_saves: int,
        turn: TurnCursor,
        agent_time: AgentTime,
        session: NativeContinuation | None,
    ) -> None:
        super().__init__(f"the episode continues at {turn.began} in its next process")
        self.snapshot = snapshot
        self.provider = provider
        self.image = image
        self.planned_saves = planned_saves
        self.turn = turn
        self.agent_time = agent_time
        self.session = session


def _cut(left: float | None, budget: _AgentTime) -> bool:
    """Whether a run its Sandbox has ``left`` for ended at its Sandbox's deadline rather than
    at the end of the agent's time, which ``budget`` holds as the run began."""
    return left is not None and left < budget.remaining


def _moved_prompt(budget: _AgentTime) -> str:
    """The prompt that resumes a turn a move cut, with the agent's time left."""
    return f"{MOVED_PROMPT} {TIME_LEFT.format(minutes=_minutes(budget.remaining))}\n"


def _moved_turn(turn: _Turn, cut: _Cut, budget: _AgentTime, *, segment: int) -> _Turn:
    """How ``turn`` goes on once its solver moved, in segment ``segment``: as it was to start,
    where its cut run had not, else in the session that run left, with the prompt that says
    it moved."""
    if not cut.ran:
        return _Turn(cut.prompt, cut.continuation, turn.round_index, turn.segment, moved=True)
    return _Turn(_moved_prompt(budget), cut.continuation, None, segment, moved=True)


def _too_brief(sandbox: Sandbox, budget: _AgentTime, kept: float = 0.0) -> bool:
    """Whether too little is left of ``sandbox`` to start a run in, the agent having more,
    beside the ``kept`` seconds its verification takes after the run."""
    left = _left(sandbox, kept)
    return left is not None and left < min(MIN_TURN_SEC, budget.remaining)


def _unresumable(harness: Harness, budget: _AgentTime) -> ProviderCapabilityError:
    """What ends an episode whose Sandbox's deadline cut a run that cannot go on elsewhere."""
    return ProviderCapabilityError(
        f"the Sandbox's deadline cut {harness.name}'s run before the agent's time was up"
        + f" ({budget.remaining:.0f} s of it)"
        + ", and it left no native session to resume"
    )


def _lasts(sandbox: Sandbox, seconds: float) -> bool:
    """Whether ``sandbox`` is held for ``seconds`` more."""
    if sandbox.deadline is None:
        return True
    return (sandbox.deadline - datetime.now(UTC)).total_seconds() >= seconds


def _left(sandbox: Sandbox, kept: float = 0.0) -> float | None:
    """How long the agent may still work in ``sandbox`` before the episode saves it, or
    verifies there for the ``kept`` seconds verification takes, where its Provider holds it
    only until a deadline."""
    if sandbox.deadline is None:
        return None
    return (sandbox.deadline - datetime.now(UTC)).total_seconds() - MOVE_MARGIN_SEC - kept


def _reward_from_text(content: bytes) -> str:
    """Harbor's ``reward.txt``, one number and nothing else, as the ``reward.json`` holding
    it, which then meets every rule of one."""
    text = content.decode("utf-8").strip()
    if not text:
        raise ValueError("reward.txt is empty")
    try:
        value = float(text)
    except ValueError:
        raise ValueError(f"reward.txt must hold one number, not {text[:40]!r}") from None
    if not math.isfinite(value):
        raise ValueError("reward.txt must hold a finite number")
    return json.dumps({"reward": value})


async def _image_workdir(sandbox: Sandbox) -> str:
    directory = (await sandbox.read_file(IMAGE_WORKDIR)).decode().removesuffix("\n")
    if not directory.startswith("/"):
        raise TaskError("missing container working directory")
    return directory


async def _bind_solver(ctx: EpisodeContext, sandbox: Sandbox) -> None:
    ctx.home = sandbox.agent_home
    if ctx.spec.inputs:
        ctx.image_workdir = await _image_workdir(sandbox)


async def _upload_input(
    ctx: EpisodeContext, sandbox: Sandbox, directory: Path, target: str, *, oracle: bool = False
) -> None:
    # Publish a finished tree. Never merge with an image directory or follow a
    # link left by the solver. Only a tree we created is ours to remove later.
    staging = "/opt/orbit/solution" if oracle else "/opt/orbit/tests"
    async with harbor.upload_tree(directory) as selected:
        await sandbox.upload_dir(
            str(selected), staging, identity=Identity.AGENT if oracle else Identity.FRAMEWORK
        )
    result = await sandbox.exec(
        [
            "sh",
            "-ec",
            'chmod 700 -- "$1" && mkdir -m 700 -- "$2" && mv -T -- "$1" "$2"',
            "stage",
            staging,
            target,
        ]
    )
    if not result.ok:
        raise TaskError(f"cannot stage {target} in a fresh directory: {result.stderr.strip()}")
    ctx.staged_inputs.setdefault(sandbox.sandbox_id, set()).add(target)


class EpisodeProtocol:
    """Linear provision → setup → agent → verify flow; with validation rounds, each turn of
    the agent but the last is followed by a save, ``validation/``, or ``tests/`` for a Task
    without it, and a new solver. A Run that skips verification ends after the agent."""

    component = "episode-protocol"
    checkpoint: Callable[[HandedOff | None], None] | None = None
    """Publish a durable submission without ending the job. None revokes it."""
    #: The Sandbox and records of a verifier stage held as it failed, whose logs are copied
    #: once its time is no longer running.
    _failed_stage: tuple[Sandbox, Path] | None = None

    def __init__(
        self,
        harness: AutonomousHarness | PolicyHarness,
        *,
        max_steps: int = DEFAULT_MAX_STEPS,
        stall_limit: int = DEFAULT_STALL_LIMIT,
        agent_enabled: bool = True,
        timeouts: RunTimeouts | None = None,
        resume: Resume | None = None,
        validation_rounds: int = 0,
        check_validation: bool = False,
        instruction_prefix: str = "",
        instruction_suffix: str = "",
        append_run_info: bool = True,
        skip_verification: bool = False,
    ) -> None:
        self.harness = harness
        self.max_steps = max_steps
        self.stall_limit = stall_limit
        self.agent_enabled = agent_enabled
        self.timeouts = timeouts or RunTimeouts()
        self.resume = resume
        self.validation_rounds = validation_rounds
        """How many validation results the agent receives, each between two turns."""
        self.check_validation = check_validation
        """Validate once on the final state, before ``tests/`` scores it, with no turn after
        it, as calibration checks the stage that validates."""
        self.instruction_prefix = instruction_prefix
        """The Run's text above the Task's instruction in the first prompt alone."""
        self.instruction_suffix = instruction_suffix
        """The Run's text below it, above what the framework states there."""
        self.append_run_info = append_run_info
        self.skip_verification = skip_verification
        """End once the agent's evidence is captured, with no verifier and no rewards."""

    @property
    def validations(self) -> int:
        """How many times its episodes plan to validate before ``tests/`` scores the final
        state: once for each of the agent's validation rounds, or once for calibration's
        validation check; each saves the solver as a snapshot."""
        return self.validation_rounds or int(self.check_validation)

    @property
    def validates(self) -> bool:
        """Whether its episodes validate."""
        return self.validations > 0

    async def run(self, task: Task, ctx: EpisodeContext) -> Verdict:
        spec = task.spec
        mode = spec.verify.environment_mode
        if self.agent_enabled:
            self.harness.validate_os(spec.os)
            self.harness.validate_resources(ctx.agent_resources)
        if self.validation_rounds:
            if not self.agent_enabled:
                raise ConfigError("validation rounds need an agent to receive them")
            _require_resume(self.harness)
        continued = ctx.continued
        if continued is None:
            image = ctx.prepared_image
            solver = _Solver(await self._timed(ctx, Phase.PROVISION, self._provision(ctx)), image)
            if self.resume is not None:
                solver.continuation = self.resume.source.continuation
            budget = _AgentTime(self.timeouts.agent_time(spec))
        else:
            if continued.resumed_from != (self.resume.source if self.resume else None):
                raise ConfigError(
                    "an episode goes on in its next process with the protocol it began with: "
                    "one continuing an earlier episode continues it there too"
                )
            if continued.turn.verifier_ready:
                return await self._resume_verifier(task, ctx, continued)
            solver = await self._timed(ctx, Phase.PROVISION, self._take_over(ctx, continued))
            budget = _AgentTime(continued.agent_time.total, used=continued.agent_time.used)
        logs = (
            LogMirror(
                solver.sandbox,
                home=ctx.home,
                os=spec.os,
                paths=self.harness.logs,
                target=ctx.run_dir / "logs" / self.harness.name,
            )
            if self.agent_enabled and self.harness.logs
            else None
        )
        handing_off = False
        verifying = continued is not None and continued.turn.began == "verifying"
        try:
            if continued is not None:
                # Neither provisioned nor set up again: the solver goes on from its snapshot.
                await self._go_on_from(
                    task, ctx, solver, logs=logs, budget=budget, turn=continued.turn
                )
            else:
                await self._with_deadline(
                    ctx, Phase.SETUP, SETUP_TIMEOUT_SEC, self._setup(task, ctx, solver.sandbox)
                )
                if self.agent_enabled:
                    self._segment_begins(ctx, solver, budget, "provisioned")
                    await self._work(task, ctx, solver, logs=logs, budget=budget)
            if self.skip_verification:
                # Nothing checks the agent's work: teardown keeps, saves or destroys its solver
                # as the Run's retention says, and captures what a stopped agent left.
                self._segment_ends(ctx, solver, budget)
                if ctx.agent_stop is not None:
                    raise ctx.agent_stop
                try:
                    with self._traced(ctx, Phase.AGENT):
                        await self._collect(ctx, solver.sandbox, "final")
                    await self._capture_solver_evidence(ctx, solver.sandbox, logs=logs)
                except BaseException:
                    ctx.failure_phase = Phase.AGENT
                    raise
                return Verdict.unverified(metrics=ctx.metrics)
            if self.validates and not verifying:
                await self._validation_rounds(task, ctx, solver, logs=logs, budget=budget)
            # A solver put back to the agent's last submission holds what its round's collect
            # hooks wrote then, and none of what was running when it was saved.
            if solver.cut and solver.submitted is not None:
                await self._back_to_submission(ctx, solver, logs=logs, budget=budget)
            if ctx.scored_round is not None:
                # Its logs are copied: the solver booted from the submission has older ones.
                logs = None
            self._segment_ends(ctx, solver, budget, "verifying")
            await self._verify_where_it_lasts(
                ctx,
                solver,
                logs=logs,
                budget=budget,
                limit=self._verify_timeout(ctx),
                cursor=TurnCursor(began="verifying"),
            )
            handle: str | None = None
            viewed: tuple[str, ...] = ()
            try:
                if ctx.scored_round is None:
                    with self._traced(ctx, Phase.AGENT):
                        await self._collect(ctx, solver.sandbox, "final")
                viewed = await viewed_volumes(
                    self.timeouts, ctx, solver.sandbox, spec.verify, saved=False
                )
                await self._capture_solver_evidence(ctx, solver.sandbox, logs=logs, viewed=viewed)
                if mode is VerificationMode.SNAPSHOT or viewed:
                    solver.saved = True
                    handle = await self._save_solver(ctx, solver.sandbox)
            except BaseException as error:
                # The solver's own: what the agent left is what fails to be copied or saved.
                ctx.failure_phase = Phase.AGENT
                if ctx.agent_stop is not None and isinstance(error, Exception):
                    raise ctx.agent_stop from error
                raise
            self._record_progress(ctx, budget, "verifying", solver)
            await self._submission(ctx, solver, budget, handle, viewed)
            if (
                mode is VerificationMode.SEPARATE
                and handle is None
                and solver.sandbox.request.retention == "snapshot"
            ):
                # The verifier needs only the artifacts. Keep this disk out of the checkpoint
                # and release the solver's resources before provisioning the verifier.
                solver.saved = True
                with self._traced(ctx, Phase.AGENT):
                    await self._retain_before_verification(ctx, solver.sandbox)
            try:
                rewards = await self._verify_then_release(
                    task,
                    ctx,
                    solver=None if solver.saved else solver.sandbox,
                    snapshot=handle,
                    viewed=viewed,
                    image=solver.image,
                )
            except Exception as error:
                if ctx.agent_stop is None:
                    raise
                # What stopped the agent stays the reason this Episode has no score.
                logging.getLogger("orbit.execution").warning(
                    "verification after the agent stopped failed",
                    extra={"orbit_data": {"error": type(error).__name__}},
                )
                ctx.failure_phase = Phase.AGENT
                raise ctx.agent_stop from error
        except HandedOff:
            handing_off = True
            raise
        finally:
            # The agent's work ends with the episode however it ends.
            with contextlib.suppress(Exception):
                self._segment_ends(ctx, solver, budget)
            # Teardown runs on every path, including cancellation; one that hands the episode
            # off leaves its evidence as it is for the next process, which captures it.
            await self._shielded_teardown(
                ctx,
                self._timed(
                    ctx,
                    Phase.TEARDOWN,
                    self._teardown(
                        ctx,
                        solver.sandbox,
                        logs=logs,
                        snapshotted=solver.saved,
                        rounds=solver.held(),
                        capture=not handing_off,
                    ),
                ),
            )

        ctx.verified_rewards = rewards
        scored = await task.score(ctx)
        if ctx.agent_stop is not None:
            ctx.stopped_rewards = scored
            raise ctx.agent_stop
        return Verdict.completed(scored, metrics=ctx.metrics)

    # --- phases ---

    async def _provision(self, ctx: EpisodeContext) -> Sandbox:
        spec = ctx.spec
        request = solver_request(ctx, validations=self.validations)
        resume = self.resume
        if resume is None:
            sandbox = await acquire(ctx, request)
        elif resume.native_logs is not None:
            sandbox = await acquire(ctx, request)
            await _restore_native_logs(sandbox, spec.os, resume.native_logs, self.harness.logs)
        elif resume.attach is None:
            sandbox = await acquire(
                ctx, request.model_copy(update={"snapshot": resume.source.handle})
            )
            await _require_snapshot_episode(
                sandbox, spec.os, resume.source.handle, resume.source.episode_id
            )
        else:
            attach_retained = resume.attach

            async def attach(request: SandboxRequest) -> Sandbox:
                # Checked before the lease owns it: a refused Sandbox is not ours to destroy.
                attached = await attach_retained(request)
                await _require_agent_episode(attached, spec.os, resume.source.episode_id)
                return attached

            sandbox = await ctx.sandboxes.adopt(request, attach)
        if resume is not None:
            # Claimed before anything changes it, so the earlier episode's records no
            # longer lead to this Sandbox, whatever happens to this episode.
            await _write_agent_episode(sandbox, spec.os, ctx.episode_id)
            ctx.resumed_from = resume.source
        # The image the Sandbox runs: the request's, or one a Fleet Node prepared for it,
        # which the RunLock records; later requests name the Run's own.
        ctx.started_image = sandbox.request.prepared_image
        ctx.resolved_image = sandbox.resolved_image
        ctx.resource_allocation = sandbox.allocation
        # Derived from the account the image declared, not configured anywhere. A run
        # that could choose its own working directory was a second answer to a question
        # the image had already answered, and two answers can disagree.
        await _bind_solver(ctx, sandbox)
        ctx.sandbox_identity = SandboxProvenance(
            user=sandbox.agent_user, sudo=spec.resources.sudo, network=spec.network
        )
        return sandbox

    async def _boot_solver(
        self,
        ctx: EpisodeContext,
        handle: str,
        image: PreparedTaskImage | None,
        *,
        validations: int,
        lasting: float | None = None,
    ) -> Sandbox:
        """A solver booted from the snapshot a validation round or a move saved, with the
        solver's resources and network, held ``lasting`` seconds where given; ``validations``
        still to come save it in turn."""
        request = solver_request(ctx, validations=validations, image=image)
        return await acquire(
            ctx, request.model_copy(update={"snapshot": handle, "duration_sec": lasting})
        )

    async def _boot_when_there_is_room(
        self,
        ctx: EpisodeContext,
        handle: str,
        image: PreparedTaskImage | None,
        *,
        validations: int,
        lasting: float | None = None,
    ) -> Sandbox:
        """Boot a solver from a saved one, waiting, up to ``BOOT_WAIT_SEC``, while what it
        needs is in use: another Run may take its GPUs while the round's verifier runs."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + BOOT_WAIT_SEC
        while True:
            try:
                return await self._boot_solver(
                    ctx, handle, image, validations=validations, lasting=lasting
                )
            except ProviderCapacityError as error:
                if loop.time() + BOOT_RETRY_SEC > deadline:
                    raise ProviderCapacityError(
                        f"the booted solver found no room in {BOOT_WAIT_SEC:.0f} s: {error}"
                    ) from error
                logging.getLogger("orbit.execution").info(
                    "the booted solver waits for room",
                    extra={"orbit_data": {"error": str(error)}},
                )
                await asyncio.sleep(BOOT_RETRY_SEC)

    async def _save_solver(
        self,
        ctx: EpisodeContext,
        sandbox: Sandbox,
        *,
        carried: Literal["round", "move"] | None = None,
    ) -> str:
        """Sanitize the solver and save its disk as the snapshot its verifier boots from, or
        that a validation ``round``'s verifier and next turn's solver, or the solver a
        ``move`` boots, boot from, which stops it, and return the snapshot's handle.

        It runs under a framework bound of its own, as setup does, so that the verifier's
        budget covers only booting the verifier and its tests; the trace attributes it to
        the solver.
        """
        assert ctx.execution is not None
        with execution_logging(
            ctx.execution,
            episode_id=ctx.episode_id,
            phase=Phase.AGENT.value,
            component=self.component,
            secrets=ctx.secrets,
        ):
            bound = asyncio.timeout(SNAPSHOT_TIMEOUT_SEC)
            try:
                async with bound:
                    await self._sanitize_for_retention(ctx, sandbox, for_snapshot=True)
                    return await ctx.sandboxes.snapshot(sandbox, carried=carried)
            except TimeoutError as exc:
                if not bound.expired():
                    # A timeout of the save's own, which says what timed out.
                    raise
                raise ProviderStartError(
                    f"saving the solver's snapshot took more than {SNAPSHOT_TIMEOUT_SEC:.0f} s"
                ) from exc

    async def _retain_before_verification(self, ctx: EpisodeContext, sandbox: Sandbox) -> None:
        """A failed optional save still leaves the collected artifacts to score."""
        if await self._sanitize_for_retention(ctx, sandbox):
            try:
                await ctx.sandboxes.snapshot(sandbox)
                return
            except RetentionFinalizationError:
                # Destruction failed after saving. The solver may still hold its GPUs.
                raise
            except Exception as error:
                ctx.sandboxes.mark_sanitized(sandbox, succeeded=False, reason=str(error))
        await ctx.sandboxes.release(sandbox)

    async def _verify_then_release(
        self,
        task: Task,
        ctx: EpisodeContext,
        *,
        solver: Sandbox | None = None,
        snapshot: str | SolverSnapshot | None = None,
        viewed: tuple[str, ...] = (),
        image: PreparedTaskImage | None = None,
    ) -> dict[str, float]:
        """Score a live solver or a saved submission. Only provisioning and scoring count
        against the verifier's limit. A slow release must not spend its budget."""
        mode = ctx.spec.verify.environment_mode
        retained = snapshot if isinstance(snapshot, SolverSnapshot) else None
        handle = snapshot.handle if isinstance(snapshot, SolverSnapshot) else snapshot
        verifier: Sandbox | None = None

        async def verify() -> dict[str, float]:
            nonlocal verifier
            if mode is VerificationMode.SHARED and solver is not None:
                return await self._verify(task, ctx, solver)
            if mode is VerificationMode.SEPARATE:
                views = viewed
                if retained is not None:
                    views = await self._read_snapshot(ctx, retained)
                if views and retained is None:
                    assert handle is not None
                    verifier, views = await self._viewing(
                        ctx,
                        handle,
                        views,
                        ctx.artifacts,
                        lambda mounted: provision_verifier(
                            self.timeouts,
                            ctx,
                            volumes_from=handle if mounted else None,
                            image=image,
                        ),
                    )
                else:
                    verifier = await provision_verifier(
                        self.timeouts, ctx, volumes_from=handle if views else None, image=image
                    )
                await ctx.artifacts.restore(verifier)
                await self._prune_views(ctx, verifier, views)
            else:
                # A snapshot already holds the whole submission, including its artifacts.
                verifier = await provision_verifier(
                    self.timeouts, ctx, snapshot=handle, image=image
                )
                if retained is not None:
                    await _require_snapshot_episode(
                        verifier, ctx.spec.os, retained.handle, retained.episode_id
                    )
                    await _bind_solver(ctx, verifier)
                    await self._capture_solver_evidence(ctx, verifier)
            return await self._verify(task, ctx, verifier)

        async def release(sandbox: Sandbox) -> None:
            with self._traced(ctx, Phase.VERIFY):
                await self._sanitize_for_retention(ctx, sandbox)
                await ctx.sandboxes.release(sandbox)

        try:
            if solver is not None and handle is None and mode is not VerificationMode.SHARED:
                await release(solver)
            try:
                return await self._with_deadline(
                    ctx, Phase.VERIFY, self._verify_timeout(ctx), verify()
                )
            finally:
                if verifier is not None:
                    await release(verifier)
        except Exception:
            ctx.failure_phase = Phase.VERIFY
            raise

    async def _read_snapshot(self, ctx: EpisodeContext, source: SolverSnapshot) -> tuple[str, ...]:
        """Capture, for a separate verifier, what a solver's snapshot holds, from a Sandbox
        booted from it: the declared artifacts, but for the volumes the verifier mounts views
        of, which it returns."""
        # Not the verifier: the RunLock records the one of the verifier's image.
        # The reader restores the entire solver disk. Only the artifacts need to fit
        # on the separate verifier's disk.
        request = verifier_request(self.timeouts, ctx, snapshot=source.handle)
        resources = request.resources.model_copy(
            update={"storage_mb": ctx.spec.resources.storage_mb}
        )
        reader = await acquire(ctx, request.model_copy(update={"resources": resources}))
        try:
            await _require_snapshot_episode(reader, ctx.spec.os, source.handle, source.episode_id)
            await _bind_solver(ctx, reader)
            viewed = (
                reader.volumes
                if reader.volumes
                and await ctx.sandboxes.serves_views(
                    reader,
                    verifier_request(self.timeouts, ctx, volumes_from=source.handle),
                    saved=True,
                )
                else ()
            )
            await self._capture_solver_evidence(ctx, reader, viewed=viewed)
        finally:
            await ctx.sandboxes.release(reader)
        return viewed

    async def _setup(self, task: Task, ctx: EpisodeContext, sandbox: Sandbox) -> None:
        """Stage what the task declared, then run its own preparation.

        Only agent-visible material is uploaded: the configuration, the tests and the
        calibration cases stay on the host until they are needed, which is what keeps
        answers out of reach rather than merely out of sight. A Task may show the stage that
        validates, which is then copied where the agent reads it, as the last of setup.

        Directories come from the task — its asset destinations and the paths it wants
        collected — so a domain that needs a different layout simply declares one.
        """
        # The task's own preparation is trusted code and is not the thing being measured,
        # so it may reach the network. What the declared policy binds is the agent.
        await sandbox.open_egress()

        folder = getattr(task, "folder", None)
        if folder is not None and (setup_dir := folder.stage_dir(Stage.SETUP)):
            target = _layout(ctx.spec.os).path(Stage.SETUP)
            await sandbox.upload_dir(str(setup_dir), str(target))
            if folder.stage_entry(Stage.SETUP, ctx.spec.os):
                await self._run_stage(ctx, sandbox, target, Phase.SETUP, stage=Stage.SETUP)
        if ctx.spec.inputs:
            publish = await sandbox.exec(
                [
                    "sh",
                    "-ec",
                    "test ! -L /logs && test ! -L /logs/artifacts && "
                    'mkdir -p /logs/artifacts && chown -- "$1" /logs/artifacts',
                    "publish",
                    sandbox.agent_user,
                ]
            )
            if not publish.ok:
                raise TaskError(f"cannot prepare /logs/artifacts: {publish.stderr.strip()}")
        await self._healthcheck(ctx, sandbox)
        # The one stage a Task may show: verifiers still run the Host's own copy of it. A
        # leaf that mounted it read-only spares the copy.
        shown = shown_directory(ctx)
        if shown is not None and not sandbox.shown:
            await sandbox.upload_dir(shown.source, shown.target)

    async def _healthcheck(self, ctx: EpisodeContext, sandbox: Sandbox) -> None:
        """Harbor's ``[environment.healthcheck]``, once setup is done, under setup's deadline.

        As in Harbor and Docker HEALTHCHECK, the first success passes, a failure counts only
        after the start period, and ``retries`` failures in a row fail the Task: a service
        that never became ready is the Task's fault, never the agent's.
        """
        check = ctx.spec.healthcheck
        if check is None:
            return
        argv = (
            ["cmd.exe", "/c", check.command]
            if ctx.spec.os is OperatingSystem.WINDOWS
            else ["bash", "-c", check.command]
        )
        cwd = ctx.image_workdir if ctx.spec.workdir is None else ctx.spec.start_directory(ctx.home)
        assert ctx.execution is not None
        assert ctx.blobs is not None
        start_period_end = time.monotonic() + check.start_period_sec
        failures = attempts = 0
        while True:
            in_start_period = time.monotonic() < start_period_end
            attempts += 1
            recorder = CommandRecorder(
                execution=ctx.execution,
                blobs=cast(BlobStore, ctx.blobs),
                episode_id=ctx.episode_id,
                phase=Phase.SETUP.value,
                component="task-healthcheck",
                execution_id=f"healthcheck-{attempts}",
                actor="task",
                argv=argv,
                cwd=cwd,
                secrets=ctx.secrets,
            )
            result = await sandbox.exec(
                argv,
                cwd=cwd,
                env=dict(ctx.variables.values.environment),
                timeout_sec=check.timeout_sec,
                output_sink=recorder.write,
            )
            recorder.finish(result)
            if result.exit_code == 0 and not result.timed_out:
                return
            if in_start_period:
                await asyncio.sleep(check.start_interval_sec)
                continue
            failures += 1
            if failures >= check.retries:
                raise TaskError(
                    f"healthcheck failed after {check.retries} consecutive retries: {check.command}"
                )
            await asyncio.sleep(check.interval_sec)

    async def _agent(
        self,
        task: Task,
        ctx: EpisodeContext,
        solver: _Solver,
        *,
        logs: LogMirror | None = None,
        budget: _AgentTime | None = None,
        prompt: str | None = None,
        continuation: NativeContinuation | None = None,
        round_index: int | None = None,
        segment: int | None = None,
    ) -> _Cut | None:
        """One turn of the agent, with what is left of its time: the first, launched with the
        instruction, or resumed with it in the session a continued episode left; or a later
        one, resumed with ``prompt``, validation round ``round_index``'s, or the one that
        resumes the turn a move cut in ``segment``, in its own ``continuation``.
        The egress session is the agent's from the moment its network is applied until the
        turn ends, whatever ends it. Return how it goes on where its Sandbox's deadline cut
        it, or kept it from starting."""
        try:
            return await self._turn(
                task,
                ctx,
                solver,
                logs=logs,
                budget=budget,
                prompt=prompt,
                continuation=continuation,
                round_index=round_index,
                segment=segment,
            )
        finally:
            if ctx.open_egress_session is not None:
                ctx.open_egress_session(NetworkPolicy())

    async def _turn(
        self,
        task: Task,
        ctx: EpisodeContext,
        solver: _Solver,
        *,
        logs: LogMirror | None,
        budget: _AgentTime | None,
        prompt: str | None,
        continuation: NativeContinuation | None,
        round_index: int | None,
        segment: int | None,
    ) -> _Cut | None:
        spec = ctx.spec
        sandbox = solver.sandbox
        budget = budget or _AgentTime(self.timeouts.agent_time(spec))
        asked = _Cut(prompt, continuation, ran=False)
        kept = self._kept_for_verification(ctx, sandbox)
        if _too_brief(sandbox, budget, kept):
            return asked
        ctx.agent_started = True
        first = prompt is None
        if first:
            prompt = self._instruction(ctx)
            if self.resume is not None:
                continuation = self.resume.source.continuation

        harness = self.harness
        if isinstance(harness, PolicyHarness):
            left = _left(sandbox, kept)
            try:
                await self._with_deadline(
                    ctx,
                    Phase.AGENT,
                    budget.remaining if left is None else min(left, budget.remaining),
                    self._rollout(harness, ctx, sandbox),
                )
            except _AGENT_STOPS as error:
                if isinstance(error, PhaseTimeoutError) and _cut(left, budget):
                    raise _unresumable(harness, budget) from error
                ctx.agent_stop, solver.cut = error, True
            finally:
                if ctx.open_agent_session is not None:
                    ctx.open_agent_session(False)
            return None

        oracle = harness if isinstance(harness, OracleHarness) else None
        if oracle is not None and first:
            await self._upload_oracle(ctx, task, sandbox, oracle.case)

        # Installed first, then sealed. Putting the agent's own CLI in place is our
        # preparation, not its work; an image that has not pre-baked one would otherwise
        # be unusable, since the only thing a sealed sandbox can reach is the gateway.
        # The session the agent gets carries the sandbox's own view of the gateway.
        session = ctx.session.model_copy(
            update={
                "gateway_url": sandbox.gateway_url or ctx.session.gateway_url,
                "home": ctx.home,
                "workdir": ctx.image_workdir
                if spec.workdir is None
                else spec.start_directory(ctx.home),
                "solution_dir": spec.inputs.solution_dir if oracle and spec.inputs else None,
                "sandbox_id": sandbox.sandbox_id,
                "resources_digest": ctx.agent_resources.digest,
            }
        )
        if not first:
            # A booted solver has its CLI in place: sealed before anything is checked or
            # staged in it, so what the agent set to start at boot gets no open egress.
            await self._apply_network(ctx, sandbox, spec.network, Phase.AGENT)
        try:
            ctx.agent_version = await harness.install(
                _RecordedSandbox(ctx, sandbox, component="harness-install")
            )
            # Staged each turn from what the Task and Run declared, never from a copy an
            # earlier turn resolved.
            resources = await self._stage_mcp_files(ctx, sandbox)
            await harness.install_resources(
                _RecordedSandbox(ctx, sandbox, component="harness-resources"),
                session,
                resources,
            )
            await self._validate_stdio_mcp(ctx, sandbox, resources)
            if session.workdir is not None and not await self._is_directory(
                ctx, sandbox, session.workdir
            ):
                raise TaskError(f"[agent].workdir is not a directory: {session.workdir}")
        except (TaskError, AgentError, ConfigError) as error:
            if first:
                raise
            # After the first turn these check what the agent left, so what fails is its own
            # work: verified as it stands, as any agent that stopped early.
            stop = AgentError(
                f"{harness.name} could not start its next turn in what the agent left: {error}"
            )
            stop.__cause__ = error
            ctx.agent_stop = stop
            return None
        if first:
            await self._apply_network(ctx, sandbox, spec.network, Phase.AGENT)
        # Bounded from here, as what came before took the Sandbox's time too.
        if _too_brief(sandbox, budget, kept):
            return asked
        left = _left(sandbox, kept)
        timeout = budget.remaining if left is None else min(left, budget.remaining)

        variables = ctx.variables

        async def launch() -> None:
            recorded = _RecordedSandbox(
                ctx,
                sandbox,
                component="harness-launch",
                actor="task" if oracle is not None else "framework",
                # The Run's [agent.env] is the evaluated agent's alone, never the oracle's.
                env=variables.values.oracle()
                if oracle is not None
                else {**variables.values.environment, **variables.agent},
            )
            started = budget.running = time.monotonic()
            # Only a prompt the agent was given is looked for in its session.
            if round_index is not None:
                ctx.validation_prompts[round_index] = prompt
            if segment is not None:
                ctx.move_prompts[segment] = prompt
            with _attributed(ctx):
                if ctx.open_agent_session is not None:
                    ctx.open_agent_session(True)
                try:
                    if continuation is None:
                        run = await harness.launch(prompt, recorded, session, timeout_sec=timeout)
                    else:
                        run = await harness.resume(
                            prompt, continuation, recorded, session, timeout_sec=timeout
                        )
                except PhaseTimeoutError as error:
                    if not _cut(left, budget) or isinstance(error.__cause__, TimeoutError):
                        raise
                    # Its Sandbox's deadline, not the agent's time, ended the run: the turn
                    # goes on where the solver moves, in the session it left.
                    left_by = error.native_session_id or (
                        continuation.native_session_id if continuation else None
                    )
                    if left_by is None or harness.resume_support is not ResumeSupport.NATIVE:
                        raise _unresumable(harness, budget) from error
                    raise _Moved(
                        NativeContinuation(harness=harness.name, native_session_id=left_by)
                    ) from error
                finally:
                    # Only the agent's own run spends its time and its model session: no
                    # save, validation or boot, and nothing its programs left running.
                    budget.used += time.monotonic() - started
                    budget.running = None
                    if ctx.open_agent_session is not None:
                        ctx.open_agent_session(False)
                ctx.agent_run = run
                solver.continuation = run.continuation or solver.continuation
                if run.exit_code != 0:
                    detail = run.final_message or "no diagnostic output"
                    raise AgentError(f"{harness.name} exited {run.exit_code}: {detail}")

        polling = asyncio.create_task(self._poll_logs(ctx, logs, budget, solver))
        try:
            await self._with_deadline(ctx, Phase.AGENT, timeout + AGENT_STOP_GRACE_SEC, launch())
        except _Moved as moved:
            solver.continuation = moved.continuation
            with self._traced(ctx, Phase.AGENT):
                logging.getLogger("orbit.execution").info(
                    "the solver's Sandbox reached its deadline; the agent's run was cut",
                    extra={"orbit_data": {"left_sec": round(budget.remaining)}},
                )
            return _Cut(None, moved.continuation, ran=True)
        except _AGENT_STOPS as error:
            # Past the backstop the guest no longer replies, so nothing there can be verified.
            if isinstance(error, PhaseTimeoutError) and isinstance(error.__cause__, TimeoutError):
                raise
            ctx.agent_stop, solver.cut = error, True
        finally:
            polling.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await polling
        return None

    def _kept_for_verification(self, ctx: EpisodeContext, sandbox: Sandbox) -> float:
        """What a run in ``sandbox`` leaves of it, where it has a deadline, for a shared
        ``tests/`` after it, which runs where the agent's processes still do: its limit, as the
        run may be the last. Every other verifier boots from a snapshot, a validation round's
        included, so the agent works until the deadline and the solver moves first where its
        verifier would not last (:meth:`_verify_where_it_lasts`). A Run that skips
        verification leaves nothing."""
        if (
            self.skip_verification
            or ctx.spec.verify.environment_mode is not VerificationMode.SHARED
        ):
            return 0.0
        return self._verify_timeout(ctx)

    async def _poll_logs(
        self, ctx: EpisodeContext, logs: LogMirror | None, budget: _AgentTime, solver: _Solver
    ) -> None:
        """Copy what the agent appended to its logs while it runs, conversion waiting, and
        record how far the episode got."""
        while True:
            await asyncio.sleep(SYNC_INTERVAL_SEC)
            try:
                self._record_progress(ctx, budget, "agent", solver)
            except Exception as exc:
                logging.getLogger("orbit.execution").warning(
                    "recording the episode's progress failed; will retry",
                    extra={"orbit_data": {"error": type(exc).__name__}},
                )
            if logs is None:
                continue
            try:
                async with asyncio.timeout(SYNC_TIMEOUT_SEC):
                    await logs.sync()
            except Exception as exc:
                logging.getLogger("orbit.execution").warning(
                    "periodic harness log copy failed; will retry",
                    extra={"orbit_data": {"error": type(exc).__name__}},
                )

    async def _work(
        self,
        task: Task,
        ctx: EpisodeContext,
        solver: _Solver,
        *,
        logs: LogMirror | None,
        budget: _AgentTime,
        turn: _Turn = _Turn(),
    ) -> None:
        """A turn of the agent, from its next run on, as ``turn`` says, in as many solvers as
        its Sandboxes' deadlines take: each time one cuts the turn, or leaves no time to start
        it, the solver moves where it can go on, and the agent resumes its session there, with
        the time it has left; where the moved solver goes on only in the episode's next
        process, the turn goes on there."""
        while True:
            cut = await self._agent(
                task,
                ctx,
                solver,
                logs=logs,
                budget=budget,
                prompt=turn.prompt,
                continuation=turn.continuation,
                round_index=turn.round_index,
                segment=turn.segment,
            )
            if cut is None:
                return
            if turn.moved and not cut.ran:
                kept = self._kept_for_verification(ctx, solver.sandbox)
                raise ProviderCapabilityError(
                    "the solver moved to a Sandbox its Provider holds too briefly to start a "
                    f"turn in: less than {MIN_TURN_SEC:g} s before its deadline"
                    + (f", beside the {kept:g} s its verification keeps" if kept else "")
                )
            try:
                await self._move(ctx, solver, logs=logs, budget=budget)
            except _HandedOff as handed:
                # Its segment is the next one, which begins in that process.
                after = _moved_turn(turn, cut, budget, segment=len(ctx.segments) + 1)
                raise self._handing_off(
                    ctx, solver, budget, handed, after.cursor(ran=cut.ran)
                ) from handed
            turn = _moved_turn(turn, cut, budget, segment=len(ctx.segments))

    async def _go_on_from(
        self,
        task: Task,
        ctx: EpisodeContext,
        solver: _Solver,
        *,
        logs: LogMirror | None,
        budget: _AgentTime,
        turn: TurnCursor,
    ) -> None:
        """Go on with the agent's work where the episode's earlier process handed it off, in
        the solver booted from its snapshot: the turn its move cut, or the turn after its
        validation round, with the agent's time and Gateway limits as that process left them;
        nothing, where verification is what goes on."""
        if turn.began in ("validating", "verifying"):
            return
        if turn.began == "round":
            assert turn.round is not None
            self._segment_begins(ctx, solver, budget, "round", turn.round)
            # A preemption may have spent part of this turn's time.
            assert turn.prompt is not None
            prompt = turn.prompt.rsplit(TIME_LEFT.split("{")[0], 1)[0] + TIME_LEFT.format(
                minutes=_minutes(budget.remaining)
            )
            await self._work(
                task,
                ctx,
                solver,
                logs=logs,
                budget=budget,
                turn=_Turn(prompt, turn.continuation, turn.round),
            )
            return
        self._segment_begins(ctx, solver, budget, "moved")
        await self._work(
            task,
            ctx,
            solver,
            logs=logs,
            budget=budget,
            turn=_Turn(turn.prompt, turn.continuation, turn.round, turn.segment, moved=True),
        )

    @staticmethod
    def _changes_worker(ctx: EpisodeContext, solver: _Solver, *, validation: bool) -> bool:
        stage = ctx.spec.validation_spec if validation else ctx.spec.verify
        return (
            stage.environment_mode is not VerificationMode.SHARED
            and stage.resources is not None
            and solver.sandbox.requires_handoff(stage.resources.as_resources())
        )

    async def _submission(
        self,
        ctx: EpisodeContext,
        solver: _Solver,
        budget: _AgentTime,
        handle: str | None,
        viewed: tuple[str, ...],
        *,
        index: int | None = None,
        planned: int = 0,
    ) -> None:
        """Export once, either for a different Worker now or in case this one is lost."""
        moving = self._changes_worker(ctx, solver, validation=index is not None)
        if not moving and not self.checkpoint:
            return
        if index is None and ctx.spec.verify.environment_mode is VerificationMode.SHARED:
            # The final verifier needs the live solver. Never substitute an older submission.
            if self.checkpoint:
                self.checkpoint(None)
            return
        provider = solver.sandbox.allocation.provider
        snapshot = None
        if handle is not None:
            await solver.sandbox.export_snapshot(handle)
            provider, snapshot = ctx.sandboxes.hand_off(handle, transfer=moving)
        saved = HandedOff(
            provider=provider,
            snapshot=snapshot,
            image=solver.image,
            planned_saves=planned,
            turn=TurnCursor(
                began="validating" if index is not None else "verifying",
                round=index,
                verifier_ready=True,
                views=viewed,
            ),
            agent_time=AgentTime(total=budget.total, used=budget.used),
            session=solver.continuation,
        )
        if self.checkpoint:
            self.checkpoint(saved)
        if moving:
            raise saved

    def _after_validation(
        self, ctx: EpisodeContext, index: int, feedback: str | None, remaining: float
    ) -> TurnCursor:
        if not self.validation_rounds:
            # Calibration validates only once, with no turn after it.
            return TurnCursor(began="verifying")
        assert ctx.agent_run is not None and ctx.agent_run.continuation is not None
        prompt = _round_prompt(
            ctx.validation_rounds[-1],
            self.validation_rounds,
            self.validation_rounds - index,
            feedback,
            remaining,
            reward_decimals=ctx.spec.reward_decimals,
        )
        return TurnCursor(
            began="round", round=index, prompt=prompt, continuation=ctx.agent_run.continuation
        )

    async def _resume_verifier(
        self, task: Task, ctx: EpisodeContext, continued: EpisodeContinuation
    ) -> Verdict:
        """Run a collected submission without booting the solver on verifier resources."""
        cursor = continued.turn
        saved = continued.snapshot
        if cursor.began == "verifying":
            ctx.verified_rewards = await self._verify_then_release(
                task,
                ctx,
                snapshot=saved.handle if saved else None,
                viewed=cursor.views,
                image=continued.image
                if ctx.spec.verify.environment_mode is VerificationMode.SNAPSHOT
                else None,
            )
            return Verdict.completed(await task.score(ctx), metrics=ctx.metrics)

        index = cursor.round
        assert index is not None and saved is not None
        directory = ctx.run_dir / "validation" / str(index)
        trajectory = directory / "trajectory.jsonl"
        artifacts = None
        if ctx.spec.validation_spec.environment_mode is VerificationMode.SEPARATE:
            artifacts = ctx.artifacts.for_validation(directory)
            artifacts.resume()
        try:
            feedback = await self._validate(
                task,
                ctx,
                index,
                saved.handle,
                continued.image,
                artifacts,
                cursor.views,
                trajectory if trajectory.is_file() else None,
            )
            turn = self._after_validation(
                ctx, index, feedback, continued.agent_time.total - continued.agent_time.used
            )
            provider, snapshot = ctx.sandboxes.hand_off(saved.handle)
            next_turn = HandedOff(
                provider=provider,
                snapshot=snapshot,
                image=continued.image,
                planned_saves=continued.planned_saves,
                turn=turn,
                agent_time=continued.agent_time,
                session=continued.session,
            )
            if self.checkpoint:
                self.checkpoint(next_turn)
            raise next_turn
        finally:
            if artifacts is not None:
                artifacts.cleanup()

    async def _take_over(self, ctx: EpisodeContext, continued: EpisodeContinuation) -> _Solver:
        """The solver the episode's earlier process handed off, booted from its snapshot, which
        this episode's lease owns as the snapshot of a move, with the request that process
        would have booted it with."""
        assert continued.snapshot is not None
        handle = continued.snapshot.handle
        sandbox = await self._boot_when_there_is_room(
            ctx, handle, continued.image, validations=continued.planned_saves
        )
        with self._traced(ctx, Phase.AGENT):
            logging.getLogger("orbit.execution").info(
                "the solver goes on from the episode's earlier process",
                extra={"orbit_data": {"handle": handle, "sandbox": sandbox.sandbox_id}},
            )
        return _Solver(
            sandbox,
            continued.image,
            rounds=[handle],
            booted_from=handle,
            continuation=continued.session,
            # Handed off as a validation round booted the next turn, it is the agent's last
            # submission; one handed off at a move carries only the move's.
            submitted=handle if continued.turn.began == "round" else None,
        )

    def _handing_off(
        self,
        ctx: EpisodeContext,
        solver: _Solver,
        budget: _AgentTime,
        handed: _HandedOff,
        turn: TurnCursor,
    ) -> HandedOff:
        """Give the saved solver's snapshot to the episode's next process, where the episode
        goes on as ``turn`` says."""
        provider, snapshot = ctx.sandboxes.hand_off(handed.handle)
        with self._traced(ctx, Phase.AGENT):
            logging.getLogger("orbit.execution").info(
                "the solver goes on in the episode's next process",
                extra={"orbit_data": {"handle": handed.handle, "began": turn.began}},
            )
        return HandedOff(
            snapshot=snapshot,
            provider=provider,
            image=solver.image,
            planned_saves=handed.planned,
            turn=turn,
            agent_time=AgentTime(total=budget.total, used=budget.used),
            session=solver.continuation,
        )

    async def _move(
        self,
        ctx: EpisodeContext,
        solver: _Solver,
        *,
        logs: LogMirror | None,
        budget: _AgentTime,
        segment: bool = True,
        lasting: float | None = None,
    ) -> None:
        """Save the solver, whose Sandbox its Provider is to lose first, and boot it from the
        snapshot where it lasts, ``lasting`` seconds where given, without running setup
        again, as a validation round boots the next turn's; a ``segment`` of the agent's work,
        or else a verifier, goes on there, or, where its Provider boots the snapshot only in
        the episode's next process, in that process (:class:`_HandedOff`)."""
        logger = logging.getLogger("orbit.execution")
        with self._traced(ctx, Phase.AGENT):
            logger.info(
                "the solver's Sandbox reaches its deadline; the solver moves",
                extra={"orbit_data": {"deadline": str(solver.sandbox.deadline)}},
            )
            if logs is not None:
                await self._copy_logs(logs)
            if segment:
                self._segment_ends(ctx, solver, budget, "moving")
            else:
                # A move for verification, after the agent's last segment ended.
                self._record_progress(ctx, budget, "moving", solver)
            solver.saved = True
            try:
                handle = await self._save_solver(ctx, solver.sandbox, carried="move")
            except BaseException:
                ctx.failure_phase = Phase.AGENT
                raise
            earlier, solver.rounds = solver.rounds, [handle]
            # The agent's last submission stays, which tests/ scores where a turn is cut.
            await self._release_rounds(ctx, [h for h in earlier if h != solver.submitted])
        # What the solver booted from this save plans: the validations still to come.
        validations = max(self.validations - len(ctx.validation_rounds), 0)

        async def boot() -> Sandbox:
            try:
                return await self._boot_when_there_is_room(
                    ctx, handle, solver.image, validations=validations, lasting=lasting
                )
            except SandboxHandOff as error:
                raise _HandedOff(handle, validations) from error

        booted = await self._timed(ctx, Phase.PROVISION, boot())
        solver.sandbox, solver.saved, solver.booted_from = booted, False, handle
        if logs is not None:
            logs.follow(booted)
        if segment:
            self._segment_begins(ctx, solver, budget, "moved")
        with self._traced(ctx, Phase.AGENT):
            logger.info(
                "the solver moved",
                extra={"orbit_data": {"handle": handle, "sandbox": booted.sandbox_id}},
            )

    async def _verify_where_it_lasts(
        self,
        ctx: EpisodeContext,
        solver: _Solver,
        *,
        logs: LogMirror | None,
        budget: _AgentTime,
        limit: float,
        cursor: TurnCursor,
    ) -> None:
        """Move the solver first where its Sandbox would not last a verifier's ``limit``, so
        that the verifier, booted from it or run in it, does; where its Provider boots it only
        in the episode's next process, the episode goes on there, at the verification
        ``cursor`` names. A stopped agent only hands off its collected submission
        when the verifier needs a different Worker."""
        if self._changes_worker(ctx, solver, validation=cursor.began == "validating"):
            return
        if _lasts(solver.sandbox, limit) or ctx.agent_stop is not None:
            return
        earlier = ctx.continued.turn if ctx.continued is not None else None
        if earlier is not None and (earlier.began, earlier.round) == (cursor.began, cursor.round):
            raise ProviderCapabilityError(
                f"the verifier's {limit:g} s limit outlasts what the solver's Provider holds a "
                "Sandbox for once the solver is booted, even in the episode's next process"
            )
        try:
            await self._move(ctx, solver, logs=logs, budget=budget, segment=False, lasting=limit)
        except _HandedOff as handed:
            raise self._handing_off(ctx, solver, budget, handed, cursor) from handed

    def _segment_begins(
        self,
        ctx: EpisodeContext,
        solver: _Solver,
        budget: _AgentTime,
        began: Literal["provisioned", "round", "moved"],
        round_index: int | None = None,
    ) -> None:
        sandbox = solver.sandbox
        ctx.segments.append(
            Segment(
                index=len(ctx.segments) + 1,
                began=began,
                round=round_index,
                sandbox_id=sandbox.sandbox_id,
                allocation=sandbox.allocation,
                booted_from=solver.booted_from,
                started_at=datetime.now(UTC),
            )
        )
        self._record_progress(ctx, budget, "agent", solver)

    def _segment_ends(
        self,
        ctx: EpisodeContext,
        solver: _Solver,
        budget: _AgentTime,
        phase: Literal["agent", "moving", "validating", "verifying"] = "agent",
    ) -> None:
        """End the segment the agent works in, with the time it spent in it, as the episode
        goes on to ``phase``."""
        if not ctx.segments or ctx.segments[-1].ended_at is not None:
            return
        before = sum(segment.agent_sec for segment in ctx.segments[:-1])
        ctx.segments[-1] = ctx.segments[-1].model_copy(
            update={"ended_at": datetime.now(UTC), "agent_sec": max(budget.used - before, 0.0)}
        )
        self._record_progress(ctx, budget, phase, solver)

    def _record_progress(
        self,
        ctx: EpisodeContext,
        budget: _AgentTime,
        phase: Literal["agent", "moving", "validating", "verifying"],
        solver: _Solver,
    ) -> None:
        """Record how far the episode got in ``progress.json``, rewritten as it goes, so that
        it outlives the process that runs the episode."""
        continuation = solver.continuation
        atomic_write_json(
            ctx.run_dir / "progress.json",
            EpisodeProgress(
                episode_id=ctx.episode_id,
                phase=phase,
                agent_sec=budget.total,
                agent_used_sec=max(budget.spent, 0.0),
                rounds=len(ctx.validation_rounds),
                continuation=continuation,
                segments=tuple(ctx.segments),
                updated_at=datetime.now(UTC),
            ),
        )

    def _instruction(self, ctx: EpisodeContext) -> str:
        """The first prompt, optionally followed by the terms and the solver's allocation."""
        spec = ctx.spec
        message = self.resume.source.message if self.resume is not None else None
        given = self._given(spec.instruction) if message is None else message
        if not self.append_run_info:
            return given
        info = _terms(
            self.validation_rounds,
            self.timeouts.agent_time(spec),
            scored=not self.skip_verification,
        )
        if ctx.resource_allocation is not None:
            info += _machine(ctx.resource_allocation)
        return given + "\n\n---\n\n" + info

    def _given(self, instruction: str) -> str:
        """The Task's instruction, verbatim, between the Run's prefix and suffix, each a blank
        line apart from it; the oracle receives the instruction alone."""
        if isinstance(self.harness, OracleHarness):
            return instruction
        if self.instruction_prefix:
            instruction = _apart(self.instruction_prefix, instruction)
        if self.instruction_suffix:
            instruction = _apart(instruction, self.instruction_suffix)
        return instruction

    async def _back_to_submission(
        self, ctx: EpisodeContext, solver: _Solver, *, logs: LogMirror | None, budget: _AgentTime
    ) -> None:
        """Where the agent's last turn did not end by itself, put the solver back to the
        agent's last submission, booted from the snapshot the last validation round saved,
        for ``tests/`` to score with that submission's trajectory. Keep the interrupted
        turn's logs and trajectory as evidence. Destroy its unscored Sandbox regardless
        of the Run's retention policy."""
        handle = solver.submitted
        assert handle is not None
        index = len(ctx.validation_rounds)
        self._segment_ends(ctx, solver, budget, "verifying")
        with self._traced(ctx, Phase.AGENT):
            logging.getLogger("orbit.execution").info(
                "the agent's last turn did not end by itself; tests/ scores its last submission",
                extra={"orbit_data": {"round": index, "handle": handle}},
            )
            await self._capture_agent_logs(ctx, logs)
            await ctx.sandboxes.discard(solver.sandbox)
        ctx.scored_round = index

        async def boot() -> Sandbox:
            try:
                return await self._boot_when_there_is_room(ctx, handle, solver.image, validations=0)
            except SandboxHandOff as error:
                raise _HandedOff(handle, 0) from error

        try:
            booted = await self._timed(ctx, Phase.PROVISION, boot())
        except _HandedOff as handed:
            raise self._handing_off(
                ctx, solver, budget, handed, TurnCursor(began="verifying")
            ) from handed
        solver.sandbox, solver.saved, solver.booted_from, solver.cut = booted, False, handle, False

    async def _validation_rounds(
        self,
        task: Task,
        ctx: EpisodeContext,
        solver: _Solver,
        *,
        logs: LogMirror | None,
        budget: _AgentTime,
    ) -> None:
        """Validate each time a turn of the agent ends normally, and give the agent each
        result as its next turn, in a solver booted from the snapshot the round saved; a turn
        that something else ended, a Gateway limit included, is the last.
        ``check_validation`` validates once, with no turn after it.

        Each round copies the agent's logs and converts its trajectory so far, saves the
        solver, which stops it and every process in it, scores the snapshot with the stage
        that validates, ``validation/`` or else ``tests/``, and that trajectory, as the
        Task's verification topology places a verifier, and boots the next solver from it
        without running setup again. Once the save succeeds nothing
        runs on the previous round's snapshot, which then goes, so at most one round's
        snapshot exists while the round's verifier runs.
        """
        mode = ctx.spec.validation_spec.environment_mode
        logger = logging.getLogger("orbit.execution")
        # From the round after the last, where the episode goes on from an earlier process.
        for index in itertools.count(len(ctx.validation_rounds) + 1):
            if index > self.validations:
                return
            if ctx.agent_stop is not None:
                return
            if self.validation_rounds:
                refusal = ctx.limit_refusal() if ctx.limit_refusal is not None else None
                if refusal is not None:
                    # A turn that exited normally after the Gateway refused one of its calls
                    # was stopped by that limit.
                    ctx.agent_stop = BudgetExceededError(
                        refusal.name, float(refusal.configured_value), refusal.observed_value
                    )
                    solver.cut = True
                    return
                run = ctx.agent_run
                if run is None or run.continuation is None:
                    ctx.agent_stop = NativeContinuationError(
                        f"{self.harness.name} reported no native session to resume"
                    )
                    return
                if budget.remaining <= 0:
                    return
            await self._verify_where_it_lasts(
                ctx,
                solver,
                logs=logs,
                budget=budget,
                limit=self._verify_timeout(ctx, validation=True),
                cursor=TurnCursor(began="validating", round=index),
            )
            # What the solver booted from this round's save plans, and the rounds left then.
            planned = max(self.validations - index, 0)
            directory = ctx.run_dir / "validation" / str(index)
            artifacts: ArtifactSink | None = None
            viewed: tuple[str, ...] = ()
            trajectory: Path | None = None
            # The turn's end is the solver's, as its save for a snapshot verifier is.
            with self._traced(ctx, Phase.AGENT):
                logger.info(
                    "the turn ended; a validation round begins",
                    extra={"orbit_data": {"round": index}},
                )
                if ctx.agent_started:
                    copied = logs is None or await self._copy_logs(logs)
                    trajectory = self._round_trajectory(ctx, directory, copied=copied)
                await self._collect(ctx, solver.sandbox, f"round-{index}")
                if mode is VerificationMode.SEPARATE:
                    # Captured before the save, as for a separate verifier of tests/; volumes
                    # it mounts views of, from the snapshot the round saves anyway, are not.
                    viewed = await viewed_volumes(
                        self.timeouts, ctx, solver.sandbox, ctx.spec.validation_spec, saved=True
                    )
                    artifacts = ctx.artifacts.for_validation(directory)
                    await self._collect_artifacts(ctx, solver.sandbox, artifacts, viewed)
                self._segment_ends(ctx, solver, budget, "validating")
                self._record_progress(ctx, budget, "validating", solver)
                solver.saved = True
                try:
                    handle = await self._save_solver(ctx, solver.sandbox, carried="round")
                except BaseException:
                    ctx.failure_phase = Phase.AGENT
                    raise
                # The agent's latest submission, which replaces the one before.
                earlier = solver.held()
                solver.rounds, solver.submitted = [handle], handle
                logger.info(
                    "a validation round saved the solver",
                    extra={"orbit_data": {"round": index, "handle": handle}},
                )
            await self._submission(
                ctx, solver, budget, handle, viewed, index=index, planned=planned
            )
            await self._release_rounds(ctx, earlier)
            try:
                feedback = await self._validate(
                    task, ctx, index, handle, solver.image, artifacts, viewed, trajectory
                )
                cursor = self._after_validation(ctx, index, feedback, budget.remaining)
                if self.checkpoint and self.validation_rounds:
                    # Commit the feedback before removing the verifier's input files.
                    provider, snapshot = ctx.sandboxes.hand_off(handle, transfer=False)
                    self.checkpoint(
                        HandedOff(
                            provider=provider,
                            snapshot=snapshot,
                            image=solver.image,
                            planned_saves=planned,
                            turn=cursor,
                            session=solver.continuation,
                            agent_time=AgentTime(total=budget.total, used=budget.used),
                        )
                    )
            finally:
                if artifacts is not None:
                    artifacts.cleanup()

            async def boot(
                handle: str = handle, index: int = index, planned: int = planned
            ) -> Sandbox:
                try:
                    booted = await self._boot_when_there_is_room(
                        ctx, handle, solver.image, validations=planned
                    )
                except SandboxHandOff as error:
                    if not self.validation_rounds:
                        # Only a turn of the agent goes on in a later process.
                        raise
                    raise _HandedOff(handle, planned) from error
                logger.info(
                    "a validation round booted the next solver",
                    extra={"orbit_data": {"round": index, "handle": handle}},
                )
                return booted

            try:
                booted = await self._timed(ctx, Phase.PROVISION, boot())
            except _HandedOff as handed:
                # The next turn begins in the episode's next process.
                raise self._handing_off(ctx, solver, budget, handed, cursor) from handed
            solver.sandbox, solver.saved, solver.booted_from = booted, False, handle
            if logs is not None:
                logs.follow(booted)
            if not self.validation_rounds:
                return
            self._segment_begins(ctx, solver, budget, "round", index)
            turn = _Turn(cursor.prompt, cursor.continuation, index)
            await self._work(task, ctx, solver, logs=logs, budget=budget, turn=turn)

    async def _release_rounds(self, ctx: EpisodeContext, saved: Sequence[str]) -> None:
        """Release the snapshots earlier rounds or moves saved, which nothing runs on any more.
        One that cannot be destroyed now is left to the lease, which tries again as the
        episode ends and then records it as not destroyed."""
        for handle in saved:
            try:
                await ctx.sandboxes.release_snapshot(handle)
            except RetentionFinalizationError as exc:
                logging.getLogger("orbit.execution").warning(
                    "a validation round's snapshot could not be destroyed yet",
                    extra={"orbit_data": {"error": str(exc)}},
                )

    def _traced(self, ctx: EpisodeContext, phase: Phase) -> contextlib.AbstractContextManager[None]:
        """Record what is logged in the execution trace, attributed to ``phase``."""
        assert ctx.execution is not None
        return execution_logging(
            ctx.execution,
            episode_id=ctx.episode_id,
            phase=phase.value,
            component=self.component,
            secrets=ctx.secrets,
        )

    async def _copy_logs(self, logs: LogMirror) -> bool:
        """Copy and confirm the agent's logs as a turn ends, its program having finished, and
        return whether every declared log was copied; the final copy retries what was not."""
        try:
            async with asyncio.timeout(FINAL_SYNC_TIMEOUT_SEC):
                await logs.sync(final=True)
        except Exception as exc:
            logging.getLogger("orbit.execution").warning(
                "harness log copy at the end of a turn failed; the final copy retries",
                extra={"orbit_data": {"error": type(exc).__name__}},
            )
            return False
        return not logs.incomplete

    def _round_trajectory(self, ctx: EpisodeContext, directory: Path, *, copied: bool) -> Path:
        """Convert the agent's trajectory up to the turn that just ended, as the final one is
        converted, and write it to the round's ``directory`` for its verifier; marked
        incomplete where the turn's logs were not all ``copied``."""
        trajectory = self._convert_harness_trajectory(ctx, collection_failed=not copied)
        linked, _ = self._linked_trajectory(ctx, trajectory)
        path = directory / "trajectory.jsonl"
        write_trajectory(path, linked)
        return path

    async def _validate(
        self,
        task: Task,
        ctx: EpisodeContext,
        index: int,
        handle: str,
        image: PreparedTaskImage | None,
        artifacts: ArtifactSink | None,
        viewed: tuple[str, ...] = (),
        trajectory: Path | None = None,
    ) -> str | None:
        """Score the snapshot ``handle`` with the stage that validates and the agent's
        ``trajectory`` so far under its verifier's limit and record the round; return the
        feedback text the agent receives.

        A round that produces no score is recorded with its failure, and the agent receives
        it as such: the round counts, and the episode goes on. One whose verifier's
        allocation its scheduler ended runs once more on the same snapshot, which no verifier
        changed: that attempt is not the round's.
        """
        directory = ctx.run_dir / "validation" / str(index)
        started_at = datetime.now(UTC)
        failure_phase = ctx.failure_phase

        verifier: Sandbox | None = None

        async def run() -> tuple[float, str | None]:
            nonlocal verifier
            views: tuple[str, ...] = ()
            if viewed:
                assert artifacts is not None
                verifier, views = await self._viewing(
                    ctx,
                    handle,
                    viewed,
                    artifacts,
                    lambda views: provision_validation_verifier(
                        self.timeouts, ctx, handle, image, views
                    ),
                )
            else:
                verifier = await provision_validation_verifier(
                    self.timeouts, ctx, handle, image, ()
                )
            if artifacts is not None:
                await artifacts.restore(verifier)
                await self._prune_views(ctx, verifier, views)
            try:
                return await self._score(
                    task,
                    ctx,
                    verifier,
                    ctx.validation_stage,
                    directory,
                    phase=Phase.VALIDATE,
                    trajectory=trajectory,
                )
            except PhaseTimeoutError:
                raise
            except Exception as error:
                self._hold_failed_stage(ctx, verifier, ctx.validation_stage, directory, error)
                raise

        outcome: tuple[float, str | None] | Exception
        for attempt in (1, 2):
            verifier = None
            try:
                outcome = await self._with_deadline(
                    ctx, Phase.VALIDATE, self._verify_timeout(ctx, validation=True), run()
                )
            except Exception as error:
                outcome = error
            unreleased: RetentionFinalizationError | None = None
            if verifier is not None:
                # Outside what makes the round unscored: a verifier that cannot be destroyed
                # ends the episode, as the verifier of tests/ does, once the round is recorded.
                try:
                    await ctx.sandboxes.release(verifier)
                except RetentionFinalizationError as exc:
                    unreleased = exc
            # As one that cannot be destroyed ends the episode, so does one its Provider could
            # not hold here: a verifier goes on in no later process.
            if isinstance(outcome, RetentionFinalizationError | SandboxHandOff):
                raise outcome
            if attempt == 1 and isinstance(outcome, AllocationEndedError) and unreleased is None:
                ctx.failure_phase = failure_phase
                with self._traced(ctx, Phase.VALIDATE):
                    logging.getLogger("orbit.execution").warning(
                        "a validation round's verifier lost its allocation; the round runs "
                        "again on the same snapshot",
                        extra={"orbit_data": {"round": index, "error": str(outcome)}},
                    )
                continue
            break
        feedback = self._record_round(ctx, index, directory, started_at, failure_phase, outcome)
        if unreleased is not None:
            raise unreleased
        return feedback

    def _record_round(
        self,
        ctx: EpisodeContext,
        index: int,
        directory: Path,
        started_at: datetime,
        failure_phase: Phase | None,
        outcome: tuple[float, str | None] | Exception,
    ) -> str | None:
        """Record round ``index``'s ``outcome``, its score or why it has none, and return the
        feedback text the agent receives."""
        logger = logging.getLogger("orbit.execution")
        if isinstance(outcome, Exception):
            error = outcome
            # The episode goes on, so the failure is the round's, not the episode's.
            ctx.failure_phase = failure_phase
            status = _round_status(error)
            message = Redactor(ctx.secrets)(str(error))
            ctx.validation_rounds.append(
                ValidationRound(
                    index=index,
                    status=status,
                    failure=FailureInfo(
                        error_type=type(error).__name__,
                        message=message,
                        phase=Phase.VALIDATE.value,
                    ),
                    started_at=started_at,
                    finished_at=datetime.now(UTC),
                )
            )
            with self._traced(ctx, Phase.VALIDATE):
                logger.warning(
                    "a validation round produced no score",
                    extra={
                        "orbit_data": {"round": index, "status": status.value, "error": message}
                    },
                )
            return None
        reward, feedback = outcome
        record = None
        if feedback is not None:
            path = directory / "feedback.md"
            data = path.read_bytes()
            record = ValidationFeedback(
                path=path.relative_to(ctx.run_dir).as_posix(),
                digest=f"sha256:{hashlib.sha256(data).hexdigest()}",
                size_bytes=len(data),
            )
        ctx.validation_rounds.append(
            ValidationRound(
                index=index,
                status=Status.COMPLETED,
                reward=reward,
                feedback=record,
                started_at=started_at,
                finished_at=datetime.now(UTC),
            )
        )
        with self._traced(ctx, Phase.VALIDATE):
            logger.info(
                "a validation round scored",
                extra={"orbit_data": {"round": index, "reward": reward}},
            )
        return feedback

    async def _stage_mcp_files(
        self, ctx: EpisodeContext, sandbox: Sandbox
    ) -> EffectiveAgentResources:
        """Stage the declared MCP servers' files and return the resources as the agent's
        Sandbox runs them, with ``{mcp}`` resolved; ``ctx.agent_resources`` stays as
        declared, so each turn stages it again from the start."""
        resolved = []
        for item in ctx.agent_resources.mcp_servers:
            server = item.server
            if item.web_search is not None:
                # Only a Run-selected built-in may receive the episode token. A Task
                # may independently declare a server with the same name.
                from orbit.run.gateway.web_search import bind_search

                item = bind_search(
                    item, sandbox.gateway_url or ctx.session.gateway_url, ctx.session.token
                )
            elif item.staged_files is not None and isinstance(server, StdioMcpServer):
                target = _sandbox_path(ctx.spec.os, ctx.home, ".orbit-mcp", item.name)
                await sandbox.upload_dir(
                    str(item.staged_files),
                    target,
                    identity=Identity.AGENT,
                )
                if ctx.spec.os in (
                    OperatingSystem.LINUX,
                    OperatingSystem.MACOS,
                ) and server.command.startswith("{mcp}/"):
                    # The declared command, rather than a Host mode, requests execution.
                    executable = server.command.replace("{mcp}", target)
                    result = await sandbox.exec(
                        ["chmod", "--", "u+x", executable], identity=Identity.AGENT
                    )
                    if not result.ok:
                        raise TaskError(f"could not prepare MCP command: {executable}")
                server = server.model_copy(
                    update={
                        "command": (
                            guestd.AGENT_PYTHON["windows"]
                            if ctx.spec.os is OperatingSystem.WINDOWS and item.name == "cua-desktop"
                            else server.command.replace("{mcp}", target)
                        ),
                        "args": tuple(arg.replace("{mcp}", target) for arg in server.args),
                        "cwd": server.cwd.replace("{mcp}", target) if server.cwd else None,
                        "environment": {
                            key: value.replace("{mcp}", target)
                            for key, value in server.environment.items()
                        },
                    }
                )
                item = item.model_copy(update={"server": server})
            resolved.append(item)
        return ctx.agent_resources.model_copy(update={"mcp_servers": tuple(resolved)})

    async def _rollout(self, harness, ctx: EpisodeContext, sandbox: Sandbox) -> None:  # type: ignore[no-untyped-def]
        """Hand the agent a stepwise view of the sandbox and let it drive.

        The loop used to live here, which meant an agent that wanted to drive had to be
        inverted through queues to fit. Now it drives, and the protocol is still the
        only thing touching the sandbox — so every observation and action is witnessed,
        and the ceilings hold for an agent that never heard of them.
        """
        # The session is used as-is, unlike the autonomous path. A stepwise harness runs
        # in this process and drives the sandbox from outside, so it reaches the gateway
        # at the host's own address; rewriting it to the sandbox's view hands a host-side
        # agent a hostname that only resolves inside a container.
        ctx.agent_version = await harness.install(
            _RecordedSandbox(ctx, sandbox, component="harness-install")
        )
        await self._apply_network(ctx, sandbox, ctx.spec.network, Phase.AGENT)

        assert ctx.blobs is not None
        assert ctx.trajectory is not None
        builder = TrajectoryBuilder(
            trajectory_id=ctx.trajectory_id,
            session_id=ctx.episode_id,
            agent=agent_metadata(
                name=harness.name,
                version=ctx.agent_version or harness.version(),
                model_name=ctx.session.model or None,
            ),
        )
        instruction = self._given(ctx.spec.instruction)
        builder.add(source="user", content=instruction)

        async def execute(action: PolicyCommand) -> ExecResult:
            if action.name not in harness.extra_tools:
                raise AgentError("extra tool disabled")
            recorded = _RecordedSandbox(
                ctx,
                sandbox,
                component=f"policy-{action.name}",
                env={**ctx.variables.values.environment, **ctx.variables.agent},
            )
            argv = harness.extra_tools[action.name](action, ctx.spec.os)
            result = await recorded.exec(
                argv, identity=Identity.AGENT, cwd=ctx.session.workdir or ctx.home, timeout_sec=30
            )
            redact = Redactor(ctx.secrets)
            return result.model_copy(
                update={"stdout": redact(result.stdout), "stderr": redact(result.stderr)}
            )

        async with SandboxEnv(
            sandbox,
            execute=execute if harness.extra_tools else None,
            screenshot_size=harness.screenshot_size,
            instruction=instruction,
            trajectory=builder,
            blobs=ctx.blobs,
            max_steps=self.max_steps,
            stall_limit=self.stall_limit,
        ) as env:
            try:
                with _attributed(ctx):
                    closing = await harness.rollout(
                        env, ctx.session.model_copy(update={"home": ctx.home})
                    )
            except (asyncio.CancelledError, Exception):
                self._persist_trajectory(
                    ctx, _mark_incomplete(builder.build(), "agent_interrupted")
                )
                ctx.trajectory_written = True
                raise
        if closing:
            builder.add(source="agent", content=closing)
        self._persist_trajectory(ctx, builder.build())
        ctx.trajectory_written = True

    async def _apply_network(
        self, ctx: EpisodeContext, sandbox: Sandbox, policy: NetworkPolicy, phase: Phase
    ) -> None:
        """Apply ``policy``, the agent's or the verifier's, for ``phase``, record what was
        applied, and give the egress session the policy.

        A sealed policy closes egress, an open one opens it, since a solver that serves a
        shared verifier was created able to apply either phase's. A failure here ends the
        episode. A phase that ran with a network it was never meant to have is not a result
        with a caveat — it is a different experiment, and the lock file would describe the
        one that was intended rather than the one that happened.
        """
        execution = ctx.execution
        assert execution is not None
        sealed = policy.mode is not NetworkMode.OPEN

        def record(succeeded: bool) -> None:
            execution.append(
                PolicyApplied(
                    episode_id=ctx.episode_id,
                    phase=phase.value,
                    component="network-policy",
                    level="info" if succeeded else "error",
                    policy="sealed" if sealed else "open",
                    requested_mode=policy.mode.value,
                    succeeded=succeeded,
                ),
                durable=True,
            )

        try:
            await (sandbox.close_egress() if sealed else sandbox.open_egress())
        except BaseException:
            record(False)
            raise
        record(True)
        if ctx.open_egress_session is not None:
            ctx.open_egress_session(policy)

    async def _validate_stdio_mcp(
        self, ctx: EpisodeContext, sandbox: Sandbox, resources: EffectiveAgentResources
    ) -> None:
        for resolved in resources.mcp_servers:
            server = resolved.server
            if not isinstance(server, StdioMcpServer):
                continue
            command = server.command.replace("{home}", ctx.home)
            if ctx.spec.os is OperatingSystem.WINDOWS:
                quoted = command.replace("'", "''")
                result = await sandbox.exec(
                    [
                        "powershell.exe",
                        "-NoProfile",
                        "-NonInteractive",
                        "-Command",
                        f"if (-not (Get-Command '{quoted}' -ErrorAction SilentlyContinue)) "
                        "{ exit 1 }",
                    ],
                    identity=Identity.AGENT,
                )
            elif command.startswith("/"):
                result = await sandbox.exec(["test", "-x", command], identity=Identity.AGENT)
            else:
                result = await sandbox.exec(
                    ["sh", "-c", 'command -v "$1" >/dev/null', "sh", command],
                    identity=Identity.AGENT,
                )
            if not result.ok:
                raise TaskError(
                    f"MCP server {resolved.name!r} command is not executable: {command}"
                )
            if server.cwd:
                cwd = server.cwd.replace("{home}", ctx.home)
                if not await self._is_directory(ctx, sandbox, cwd):
                    raise TaskError(f"MCP server {resolved.name!r} cwd is not a directory: {cwd}")

    async def _is_directory(self, ctx: EpisodeContext, sandbox: Sandbox, path: str) -> bool:
        if ctx.spec.os is OperatingSystem.WINDOWS:
            command = _powershell(
                f"if (-not (Test-Path -LiteralPath {_powershell_literal(path)} "
                "-PathType Container)) { exit 1 }"
            )
        else:
            command = ["test", "-d", path]
        return (await sandbox.exec(command, identity=Identity.AGENT)).ok

    async def _verify(self, task: Task, ctx: EpisodeContext, sandbox: Sandbox) -> dict[str, float]:
        """Score the work and its trajectory using the task's own tests.

        A crash or malformed output here is a task defect, reported as ``task_error``:
        deliberately distinguishable from an agent that simply scored zero.
        """
        trajectory = scoring_trajectory(ctx.run_dir, ctx.scored_round)
        try:
            reward, _ = await self._score(
                task, ctx, sandbox, Stage.TESTS, ctx.run_dir, trajectory=trajectory
            )
        except PhaseTimeoutError:
            raise  # out of time, as a deadline that cancels it is: not a crash
        except Exception as error:
            self._hold_failed_stage(ctx, sandbox, Stage.TESTS, ctx.run_dir, error)
            raise
        return {"reward": reward}

    async def _score(
        self,
        task: Task,
        ctx: EpisodeContext,
        sandbox: Sandbox,
        stage: Stage,
        records: Path,
        *,
        phase: Phase = Phase.VERIFY,
        trajectory: Path | None = None,
    ) -> tuple[float, str | None]:
        """Run a verifier stage, ``tests/`` or ``validation/``, in ``sandbox`` with the solver
        ``trajectory``, if there is one, and return its reward and the feedback text the
        agent receives, recording its result and Judge logs in ``records``: in ``phase``
        verify, ``tests/`` scoring the final state, or in a validation round's, the stage
        that validates."""
        folder = getattr(task, "folder", None)
        stage_dir = folder.stage_dir(stage) if folder else None
        inputs = ctx.spec.inputs if stage is Stage.TESTS else None
        bundled = inputs is not None and inputs.tests_source == "image"
        if stage_dir is None:
            if not bundled:
                raise TaskError(f"task has no {stage} stage")
            stage_dir = ctx.task_dir / stage

        layout = _layout(ctx.spec.os)
        root = PurePosixPath(inputs.tests_dir) if inputs else layout.path(stage)
        removed = await self._clear_stages(ctx, sandbox, (stage,))
        if not removed.ok:
            raise TaskError(
                f"could not clear the previous {stage} stage: "
                + (removed.stderr.strip() or f"exit {removed.exit_code}")
            )
        # Whatever the agent or an earlier attempt left there is no result of this one.
        reset = await sandbox.exec(_verifier_dir_command(ctx.spec.os, remove=False))
        if not reset.ok:
            raise TaskError(
                f"could not prepare {_verifier_dir(ctx.spec.os)}: "
                + (reset.stderr.strip() or f"exit {reset.exit_code}")
            )
        if inputs is None:
            await sandbox.upload_dir(str(stage_dir), str(root))
        elif not bundled:
            await _upload_input(ctx, sandbox, stage_dir, inputs.tests_dir)
        if trajectory is not None:
            document = trajectory.read_bytes()
            blobs = trajectory_text_blobs(document, ctx.run_dir, secrets=ctx.secrets)
            for relative, source in blobs:
                await sandbox.upload_file(str(source), str(layout.verification / relative))
            await sandbox.write_file(str(layout.verification / "trajectory.jsonl"), document)
        await sandbox.write_file(
            str(layout.verification / "instruction.md"), ctx.spec.instruction.encode("utf-8")
        )
        placed = ctx.spec.validation_spec if phase is Phase.VALIDATE else ctx.spec.verify
        # The verifier's own network, applied before its Judge's program is placed, which a
        # Sandbox that downloads files fetches under it: in a shared solver it replaces the
        # agent's, and its Judges reach the Gateway under any policy.
        await self._apply_network(ctx, sandbox, placed.network, phase)
        await self._stage_verification_config(
            ctx,
            sandbox,
            stage_dir,
            fetch=sandbox.fetches_files and placed.network.mode is NetworkMode.OPEN,
        )

        python, destination = await self._site_packages(ctx, sandbox)
        framework_source, framework_version, framework_hash = installed_orbit_verify()
        await sandbox.upload_dir(
            str(framework_source),
            f"{destination}/orbit_verify",
        )
        # Stage the one pure-Python schema dependency with the verifier package.
        import fastjsonschema

        await sandbox.upload_dir(
            str(Path(fastjsonschema.__file__).parent), f"{destination}/fastjsonschema"
        )
        await self._probe_package(sandbox, python, "orbit-verify", "import orbit_verify")
        placed = ctx.spec.verify if phase is Phase.VERIFY else ctx.spec.validation_spec
        if (user := placed.user) is not None:
            granted = await sandbox.exec(
                [
                    "sh",
                    "-c",
                    _VERIFIER_USER_GRANT,
                    "grant",
                    user,
                    str(layout.root),
                    "" if bundled else str(root),
                    str(layout.verification),
                    str(_verifier_dir(ctx.spec.os)),
                ]
            )
            if not granted.ok:
                raise TaskError(
                    f"could not give [verifier].user {user} what it verifies with: "
                    + (granted.stderr.strip() or f"exit {granted.exit_code}")
                )
        ctx.orbit_verify_provenance = OrbitVerifyProvenance(
            version=framework_version,
            content_hash=framework_hash,
        )
        invocations: tuple[JudgeInvocation, ...] = ()
        if ctx.open_judge_sessions is not None:
            ctx.open_judge_sessions(True)
        try:
            exit_code = await self._run_stage(
                ctx,
                sandbox,
                root,
                phase,
                stage=stage,
                verify_python=python,
                trajectory=trajectory is not None,
            )
        finally:
            if ctx.open_judge_sessions is not None:
                ctx.open_judge_sessions(False)
            if ctx.open_egress_session is not None:
                ctx.open_egress_session(NetworkPolicy())
            if placed.user is not None:
                # A solver kept for continuation gets its framework root back closed; Windows
                # refuses [verifier].user.
                await sandbox.exec(["chmod", "--", "o-x", str(layout.root)])
            # Keep Judge evidence even if the task exits, raises or times out.
            invocations = await self._collect_judge_logs(ctx, sandbox, records)
            if phase is Phase.VERIFY:
                ctx.judge_invocations = invocations
            else:
                ctx.validation_judge_invocations += invocations
        if exit_code != 0:
            if any(item.status == "failed" for item in invocations):
                raise VerificationInfrastructureError(
                    f"{stage}/'s Judge verification failed with exit code {exit_code}"
                )
            raise TaskError(f"{stage}/ failed with exit code {exit_code}")
        result = await self._read_result(ctx, sandbox, records, stage)
        # A round's feedback reaches the agent, of tests/ too where it validates; the final
        # run's reaches no one.
        feedback = (
            await self._read_feedback(ctx, sandbox, records) if phase is Phase.VALIDATE else None
        )
        return float(result["reward"]), feedback

    def _hold_failed_stage(
        self,
        ctx: EpisodeContext,
        sandbox: Sandbox,
        stage: Stage,
        records: Path,
        error: Exception,
    ) -> None:
        """Hold ``sandbox`` as ``stage`` left it, a run of which ended in an error: a Task's to
        debug, which needs the Sandbox and its logs, which :meth:`_with_deadline` copies once
        the stage's time is no longer running."""
        redactor = Redactor((*ctx.secrets, *ctx.verification_secrets))
        reason = redactor(f"kept as {stage}/ left it, which ended in an error: {error}")[:500]
        ctx.sandboxes.hold(sandbox, reason)
        self._failed_stage = (sandbox, records)

    async def _copy_failed_stage_logs(self, ctx: EpisodeContext) -> None:
        """Copy the end of each file a held stage left in the verifier directory into its
        records, under ``logs/verifier``."""
        if self._failed_stage is None:
            return
        sandbox, records = self._failed_stage
        self._failed_stage = None
        redactor = Redactor((*ctx.secrets, *ctx.verification_secrets))
        logger = logging.getLogger("orbit.execution")
        directory = _verifier_dir(ctx.spec.os)
        path_type = PureWindowsPath if ctx.spec.os is OperatingSystem.WINDOWS else PurePosixPath
        target = records / "logs" / "verifier"
        try:
            files = await sandbox.list_files(str(directory))
        except Exception as exc:
            logger.warning(
                "the verifier's logs could not be listed",
                extra={"orbit_data": {"error": str(exc)}},
            )
            return
        for item in files:
            relative = path_type(item.path).relative_to(path_type(str(directory)))
            try:
                # The end of a long log is what tells why it ended.
                start = max(0, item.size - MAX_VERIFIER_LOG_BYTES)
                data = await sandbox.read_file(item.path, offset=start)
            except Exception as exc:
                logger.warning(
                    "a verifier log could not be copied",
                    extra={"orbit_data": {"path": item.path, "error": str(exc)}},
                )
                continue
            # Bytes that are not text survive the round trip unchanged.
            text = redactor(data.decode("utf-8", "surrogateescape"))
            copy = target.joinpath(*relative.parts)
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(text.encode("utf-8", "surrogateescape"))

    async def _stage_verification_config(
        self,
        ctx: EpisodeContext,
        sandbox: Sandbox,
        stage_dir: Path,
        *,
        fetch: bool,
    ) -> None:
        """Point the verifier's Judges at this episode's Gateway sessions.

        The verifier gets the Gateway's address and a session token per Judge; the Judge's
        own key stays on the Host, where the Gateway adds it to each forwarded call. A stage
        that calls the Agent Judge, which has a session, also gets its program, which the
        verifier downloads itself with ``fetch``.
        """
        verification = _layout(ctx.spec.os).verification
        payload, command_env = verifier_judge_config(
            ctx.verification_config, ctx.judge_tokens, sandbox.gateway_url
        )
        agent = payload.get("agent")
        if agent and "agent" in ctx.judge_tokens and "agent" in judge_kinds([stage_dir]):
            try:
                agent["executable"] = await install_agent_judge(
                    sandbox,
                    agent["adapter"],
                    agent["version"],
                    (verification / "judge").as_posix(),
                    fetch=fetch,
                )
            except (AgentError, AgentUnsupportedError) as error:
                raise VerificationInfrastructureError(
                    f"could not install the Agent Judge's {agent['adapter']} "
                    f"{agent['version']}: {error}"
                ) from error
        await sandbox.write_file(
            str(verification / "config.json"),
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        )
        ctx.verification_command_env = command_env
        ctx.verification_secrets = tuple(command_env.values())

    async def _collect_judge_logs(
        self, ctx: EpisodeContext, sandbox: Sandbox, records: Path
    ) -> tuple[JudgeInvocation, ...]:
        """Copy a verifier stage's Judge logs into ``records`` and return what they invoked."""
        redactor = Redactor(ctx.secrets)
        invocations = []
        for name in ("llm-judge.jsonl", "agent-judge.jsonl"):
            try:
                raw = await sandbox.read_file(str(_layout(ctx.spec.os).verification / name))
            except Exception:
                continue
            text = redactor(raw.decode("utf-8", errors="replace"))
            target = records / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            for line in text.splitlines():
                try:
                    event = json.loads(line)
                    value = event.get("invocation")
                    if value:
                        invocations.append(JudgeInvocation.from_dict(value))
                except (ValueError, TypeError, AttributeError, KeyError):
                    # A killed process can leave a partial final line; preserve it.
                    continue
        return tuple(invocations)

    async def _read_result(
        self,
        ctx: EpisodeContext,
        sandbox: Sandbox,
        records: Path | None = None,
        stage: Stage = Stage.TESTS,
    ) -> dict[str, object]:
        """The result ``stage`` wrote: ``reward.json``, or else Harbor's ``reward.txt``,
        completed by ``verification.json`` if any, recorded in ``records``, the episode's
        directory unless a validation round's."""
        directory = _verifier_dir(ctx.spec.os)
        reward, record = str(directory / "reward.json"), str(directory / "verification.json")
        text = str(directory / "reward.txt")
        try:
            written = {item.path for item in await sandbox.list_files(str(directory))}
            raw = {
                path: await sandbox.read_file(path)
                for path in (reward, text, record)
                if path in written
            }
        except GuestUnreachableError:
            raise  # the Sandbox was lost, which is no defect of what the verifier wrote
        except Exception as exc:
            raise VerifierOutputError(f"{stage}/'s result could not be read: {exc}") from exc
        if reward not in raw and text not in raw:
            raise VerifierOutputError(f"{stage}/ wrote no result to {reward} or {text}")
        for value in raw.values():
            if any(secret.encode() in value for secret in ctx.verification_secrets if secret):
                raise VerifierOutputError(f"{stage}/'s result contains a configured credential")
        try:
            # As in Harbor, reward.json wins; reward.txt holds the one number alone.
            rewards = raw[reward] if reward in raw else _reward_from_text(raw[text])
            result = read_result(rewards, raw.get(record), reward_decimals=ctx.spec.reward_decimals)
        except (ValueError, TypeError, UnicodeError) as exc:
            raise VerifierOutputError(f"{stage}/ wrote an invalid result: {exc}") from exc
        result = Redactor(ctx.secrets, patterns=False).json(result)
        atomic_write_json((records or ctx.run_dir) / "verification.json", result, sort_keys=False)
        return result

    async def _read_feedback(
        self, ctx: EpisodeContext, sandbox: Sandbox, records: Path
    ) -> str | None:
        """A validation round's feedback text, ``feedback.md`` beside its result, recorded in
        ``records``; none when it wrote none.

        The agent is shown it, so it is held to what a result is: one that holds a Judge's
        token, is not UTF-8 or exceeds ``MAX_FEEDBACK_BYTES`` fails the round's verification
        as a Task error, and other credentials are redacted.
        """
        directory = _verifier_dir(ctx.spec.os)
        path = str(directory / "feedback.md")
        try:
            written = {item.path for item in await sandbox.list_files(str(directory))}
            if path not in written:
                return None
            raw = await sandbox.read_file(path)
        except GuestUnreachableError:
            raise
        except Exception as exc:
            raise VerifierOutputError(f"the round's feedback could not be read: {exc}") from exc
        if len(raw) > MAX_FEEDBACK_BYTES:
            raise VerifierOutputError(
                f"{path} holds {len(raw)} bytes, more than the {MAX_FEEDBACK_BYTES} it may"
            )
        if any(secret.encode() in raw for secret in ctx.verification_secrets if secret):
            raise VerifierOutputError("the round's feedback contains a configured credential")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise VerifierOutputError(f"{path} is not UTF-8: {exc}") from exc
        text = Redactor(ctx.secrets, patterns=False)(text)
        target = records / "feedback.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return text

    async def _collect(self, ctx: EpisodeContext, sandbox: Sandbox, label: str) -> None:
        """Run ``[[verifier.collect]]`` in the solver, in order, where the agent starts, as
        the framework or the hook's ``user``, just before the agent's work is copied or saved
        for a verifier. A hook that fails, exits non-zero or runs out of time is logged and the
        next one runs: a file it did not write is the verifier's to miss, never a reason to
        fail the Episode."""
        logger = logging.getLogger("orbit.execution")
        cwd = ctx.spec.start_directory(ctx.home, image_workdir=ctx.image_workdir)
        env = dict(ctx.variables.values.environment)
        assert ctx.execution is not None
        assert ctx.blobs is not None
        for index, hook in enumerate(ctx.spec.collect, 1):
            argv = (
                ["cmd.exe", "/c", hook.command]
                if ctx.spec.os is OperatingSystem.WINDOWS
                else ["bash", "-c", hook.command]
            )
            if hook.user is not None:
                argv = [guestd.PYTHON[ctx.spec.os.value], "-c", _RUN_AS, str(hook.user), *argv]
            recorder = CommandRecorder(
                execution=ctx.execution,
                blobs=cast(BlobStore, ctx.blobs),
                episode_id=ctx.episode_id,
                phase=Phase.AGENT.value,
                component="task-collect",
                execution_id=f"collect-{label}-{index}",
                actor="task",
                argv=argv,
                cwd=cwd,
                secrets=ctx.secrets,
            )
            started = time.monotonic()
            try:
                result = await sandbox.exec(
                    argv,
                    cwd=cwd,
                    env=env,
                    timeout_sec=hook.timeout_sec,
                    output_sink=recorder.write,
                )
            except asyncio.CancelledError:
                recorder.finish(
                    ExecResult(
                        exit_code=None, duration_ms=int((time.monotonic() - started) * 1000)
                    ),
                    outcome="cancelled",
                )
                raise
            except Exception as error:
                recorder.finish(
                    ExecResult(
                        exit_code=None, duration_ms=int((time.monotonic() - started) * 1000)
                    ),
                    outcome="failed",
                )
                logger.warning(
                    "collect hook failed",
                    extra={"orbit_data": {"hook": index, "error": type(error).__name__}},
                )
                continue
            recorder.finish(result)
            if not result.ok:
                logger.warning(
                    "collect hook failed",
                    extra={
                        "orbit_data": {
                            "hook": index,
                            "exit_code": result.exit_code,
                            "timed_out": result.timed_out,
                        }
                    },
                )

    async def _capture_solver_evidence(
        self,
        ctx: EpisodeContext,
        sandbox: Sandbox,
        *,
        logs: LogMirror | None = None,
        viewed: tuple[str, ...] = (),
    ) -> None:
        if ctx.solver_evidence_captured:
            return
        await self._capture_agent_logs(ctx, logs)
        await self._collect_artifacts(ctx, sandbox, ctx.artifacts, viewed)
        ctx.solver_evidence_captured = True

    async def _capture_agent_logs(self, ctx: EpisodeContext, logs: LogMirror | None) -> None:
        """Copy the Harness's logs one last time, redacted, and convert the agent's
        trajectory from them, once it has started."""
        logger = logging.getLogger("orbit.execution")
        # The harness's own logs, in their own place. What the agent produced and how the
        # harness went about producing it are different questions with different owners:
        # the task declares the first because only it knows what its output is, and the
        # harness declares the second because only it knows what it writes.
        collection_failed = False
        if logs is not None and ctx.agent_started:
            try:
                async with asyncio.timeout(FINAL_SYNC_TIMEOUT_SEC):
                    await logs.sync(final=True)
            except Exception as exc:
                collection_failed = True
                logger.warning(
                    "final harness log copy failed",
                    extra={"orbit_data": {"error": type(exc).__name__}},
                )
            collection_failed = collection_failed or logs.incomplete
            # Copied while the agent ran, so only now can the copies lose what they held.
            copies = ctx.run_dir / "logs" / self.harness.name
            redactor = Redactor(ctx.secrets, patterns=False)
            redact_invocation_streams(copies, redactor)
            redact_files(copies, redactor)

        if ctx.agent_started and not ctx.trajectory_written:
            self._parse_harness_trajectory(ctx, collection_failed=collection_failed)

    async def _viewing(
        self,
        ctx: EpisodeContext,
        handle: str,
        viewed: tuple[str, ...],
        sink: ArtifactSink,
        provision: Callable[[tuple[str, ...]], Awaitable[Sandbox]],
    ) -> tuple[Sandbox, tuple[str, ...]]:
        """A separate verifier that mounts views of the ``viewed`` volumes of the solver's
        snapshot ``handle``, and those it mounts. Where the leaf that holds the snapshot
        cannot start it after all, as a Fleet Node too small for it, they are copied into
        ``sink`` from a Sandbox booted from the snapshot with the solver's resources, which
        fit there, and a verifier that mounts none starts wherever one can."""
        try:
            return await provision(viewed), viewed
        except ProviderCapabilityError as error:
            logging.getLogger("orbit.execution").warning(
                "the verifier cannot mount views of the solver's volumes; they are copied",
                extra={"orbit_data": {"error": str(error)}},
            )
        reader = await acquire(
            ctx,
            verifier_request(self.timeouts, ctx, snapshot=handle).model_copy(
                update={"resources": ctx.spec.resources.model_copy(update={"sudo": False})}
            ),
            validation=True,
        )
        try:
            await self._collect_artifacts(ctx, reader, sink, only=viewed)
        finally:
            await ctx.sandboxes.release(reader)
        return await provision(()), ()

    async def _prune_views(
        self, ctx: EpisodeContext, verifier: Sandbox, viewed: tuple[str, ...]
    ) -> None:
        """Make each ``viewed`` volume in a separate verifier what copying it would have
        given: without links, special files and what its artifact's ``exclude`` leaves out."""
        script = Path(artifact_files.__file__).read_text()
        python = guestd.PYTHON[ctx.spec.os.value]
        for artifact in ctx.spec.artifacts:
            if artifact.source not in viewed:
                continue
            result = await verifier.exec(
                [python, "-I", "-c", script, "prune", artifact.source, *artifact.exclude],
                identity=Identity.FRAMEWORK,
                # Within the verifier's own budget: one pass over the tree's entries.
                timeout_sec=None,
            )
            if not result.ok:
                raise TaskError(
                    f"could not prepare {artifact.source} for the verifier: "
                    f"{result.stderr.strip()[-2000:]}"
                )

    async def _collect_artifacts(
        self,
        ctx: EpisodeContext,
        sandbox: Sandbox,
        sink: ArtifactSink,
        viewed: tuple[str, ...] = (),
        *,
        only: tuple[str, ...] | None = None,
    ) -> None:
        """Copy every declared artifact, or ``only`` those, from ``sandbox`` into ``sink``,
        when it collects."""
        if not sink.enabled:
            return
        path_type = PureWindowsPath if ctx.spec.os is OperatingSystem.WINDOWS else PurePosixPath
        for index, artifact in enumerate(ctx.spec.artifacts):
            if only is not None and artifact.source not in only:
                continue
            view = artifact.source in viewed
            if view and not sink.retained:
                # A separate verifier mounts a view of it: only a copy the Run keeps is made.
                continue
            path = ctx.spec.artifact_path(artifact, ctx.home, image_workdir=ctx.image_workdir)
            name = path_type(path).name or f"artifact-{index}"
            await sink.collect(
                sandbox, path, name, artifact.exclude, artifact.destination, restored=not view
            )
            logging.getLogger("orbit.execution").info(
                "artifact collection attempted",
                extra={"orbit_data": {"source": path, "name": name}},
            )

    async def _shielded_teardown(self, ctx: EpisodeContext, teardown: Awaitable[None]) -> None:
        """Run ``teardown``, shielded from a cancellation of the episode. Cancelled, the
        episode does not wait for it, so the lease destroys its Sandboxes at once, within a
        supervisor's grace; what the teardown raises then is logged when it ends, not lost."""
        task = asyncio.ensure_future(teardown)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            task.add_done_callback(partial(self._report_teardown, ctx))
            raise

    def _report_teardown(self, ctx: EpisodeContext, task: asyncio.Future[None]) -> None:
        """Log what a teardown raised after its episode was cancelled, which has no result."""
        if task.cancelled() or (error := task.exception()) is None:
            return
        assert ctx.execution is not None
        with execution_logging(
            ctx.execution,
            episode_id=ctx.episode_id,
            phase=Phase.TEARDOWN.value,
            component=self.component,
            secrets=ctx.secrets,
        ):
            logging.getLogger("orbit.execution").error(
                "teardown after the episode was cancelled failed",
                extra={"orbit_data": {"error": type(error).__name__, "message": str(error)}},
            )

    async def _teardown(
        self,
        ctx: EpisodeContext,
        sandbox: Sandbox,
        *,
        logs: LogMirror | None = None,
        snapshotted: bool = False,
        rounds: Sequence[str] = (),
        capture: bool = True,
    ) -> None:
        """Capture what an interrupted agent left, unless not to ``capture`` it, then release
        the solver: sanitized first, unless it was ``snapshotted`` for its verifier, a
        validation round or a move, which stopped it, and whose snapshot the lease releases in
        its place; then the snapshots of earlier rounds and moves, which go once nothing runs
        on them."""
        # Best-effort interrupted evidence does not replace the primary failure.
        if capture and ctx.agent_started and not ctx.solver_evidence_captured:
            try:
                if not snapshotted:
                    await self._collect(ctx, sandbox, "final")
                await self._capture_solver_evidence(ctx, sandbox, logs=logs)
            except Exception as exc:
                logging.getLogger("orbit.execution").warning(
                    "interrupted solver evidence capture failed",
                    extra={"orbit_data": {"error": str(exc)}},
                )
        if not snapshotted:
            await self._sanitize_for_retention(ctx, sandbox)
        await ctx.sandboxes.release(sandbox)
        await self._release_rounds(ctx, rounds)
        logging.getLogger("orbit.execution").info("sandbox released")

    async def _sanitize_for_retention(
        self, ctx: EpisodeContext, sandbox: Sandbox, *, for_snapshot: bool = False
    ) -> bool:
        """Leave only the agent's own state in a Sandbox that outlives its episode, or whose
        disk is saved ``for_snapshot`` verification, whatever its retention."""
        if ctx.sandboxes.held(sandbox) is not None:
            return False  # kept as a failed verifier stage left it, for a person to debug
        if sandbox.request.retention == "destroy" and not for_snapshot:
            ctx.sandboxes.mark_sanitized(sandbox, succeeded=True)
            return True
        # A retained solver may be handed to another agent, so no stage or result of this
        # Task stays behind, only the agent's own state.
        result = await self._clear_stages(
            ctx, sandbox, (Stage.SETUP, Stage.TESTS, Stage.VALIDATION)
        )
        if result.ok:
            result = await self._remove_paths(
                ctx,
                sandbox,
                (
                    str(solution_dir(ctx.home, ctx.spec.os)),
                    *(
                        _sandbox_path(ctx.spec.os, ctx.home, *path.split("/"))
                        # A reverification has no Harness of its own.
                        for path in sorted(
                            {*credential_files(), *getattr(self.harness, "credentials", ())}
                        )
                    ),
                ),
            )
        if result.ok:
            result = await sandbox.exec(_verifier_dir_command(ctx.spec.os, remove=True))
        reason = None if result.ok else result.stderr.strip() or "retention sanitation failed"
        solver = sandbox.request.role is not SandboxRole.VERIFIER
        if reason is None and self.agent_enabled and solver:
            try:
                await _write_agent_episode(sandbox, ctx.spec.os, ctx.episode_id)
            except Exception as exc:
                reason = f"could not record the agent's episode: {exc}"
        ctx.sandboxes.mark_sanitized(sandbox, succeeded=reason is None, reason=reason)
        return reason is None

    async def _clear_stages(
        self,
        ctx: EpisodeContext,
        sandbox: Sandbox,
        names: Sequence[str],
    ) -> ExecResult:
        """Clear verification data and the named stages before scoring or retention.

        Preserve the ACLs on stage directories created by the Windows base.
        """
        layout = _layout(ctx.spec.os)
        paths = [str(layout.path(name)) for name in names]
        if inputs := ctx.spec.inputs:
            owned = ctx.staged_inputs.get(sandbox.sandbox_id, set())
            if Stage.TESTS in names and inputs.tests_dir in owned:
                paths.append(inputs.tests_dir)
            if Stage.SETUP in names and inputs.solution_dir in owned:
                paths.append(inputs.solution_dir)
            if Stage.SETUP in names:
                paths.append(str(layout.path("solution")))
        if ctx.spec.os is not OperatingSystem.WINDOWS:
            return await self._remove_paths(ctx, sandbox, [*paths, str(layout.verification)])
        return await sandbox.exec(
            _powershell(
                _WINDOWS_VERIFIER_ENTRIES
                + f"Remove-Entry {_powershell_literal(str(layout.verification))}\n"
                f"foreach ($stage in {_powershell_list(paths)}) {{ "
                "if (Test-Path -LiteralPath $stage) { "
                "Get-ChildItem -LiteralPath $stage -Force -ErrorAction Stop | "
                "Remove-Item -Recurse -Force -ErrorAction Stop } }"
            )
        )

    async def _remove_paths(
        self,
        ctx: EpisodeContext,
        sandbox: Sandbox,
        paths: Sequence[str],
    ) -> ExecResult:
        """Remove paths, skipping missing ones as ``rm -rf`` does; any other failure fails."""
        if ctx.spec.os is OperatingSystem.WINDOWS:
            # Not -ErrorAction SilentlyContinue: it hides the error but still exits 1.
            return await sandbox.exec(
                _powershell(
                    f"foreach ($path in {_powershell_list(paths)}) {{ "
                    "if (Test-Path -LiteralPath $path) { "
                    "Remove-Item -LiteralPath $path -Recurse -Force -ErrorAction Stop } }"
                )
            )
        return await sandbox.exec(["rm", "-rf", "--", *paths])

    def _parse_harness_trajectory(
        self, ctx: EpisodeContext, *, collection_failed: bool = False
    ) -> None:
        """The one conversion, after the final log copy, with links, accounting and retention."""
        trajectory = self._convert_harness_trajectory(ctx, collection_failed=collection_failed)
        self._persist_trajectory(ctx, trajectory)
        ctx.trajectory_written = True
        orbit = (trajectory.root.trajectory.extensions or {}).get(ORBIT) or {}
        if (
            ctx.agent_run is not None
            and not orbit.get("incomplete")
            and ctx.logging_policy.native_logs == "minimal"
        ):
            shutil.rmtree(ctx.run_dir / "logs" / self.harness.name, ignore_errors=True)

    def _convert_harness_trajectory(
        self, ctx: EpisodeContext, *, collection_failed: bool = False
    ) -> AtifTrajectory:
        assert ctx.blobs is not None
        run = ctx.agent_run
        incomplete_reason: str | None = None
        if run is None:
            incomplete_reason = "agent_interrupted"
        elif collection_failed:
            incomplete_reason = "collection_failed"
        blobs = ctx.blobs
        if ctx.secrets:
            blobs = RedactingBlobSink(blobs, Redactor(ctx.secrets, patterns=False))
        context = TrajectoryParseContext(
            episode_id=ctx.episode_id,
            trajectory_id=ctx.trajectory_id,
            # The first prompt as sent, with what the framework states below the instruction.
            instruction=self._instruction(ctx),
            logs_dir=ctx.run_dir / "logs" / self.harness.name,
            model=ctx.session.model,
            agent_version=ctx.agent_version or self.harness.version(),
            blobs=blobs,
            session_id=run.continuation.native_session_id if run and run.continuation else None,
            final_message=run.final_message if run else None,
            incomplete=incomplete_reason is not None,
            incomplete_reason=incomplete_reason,
        )
        try:
            trajectory = self.harness.parse_trajectory(context)
            if self.resume is not None:
                trajectory = _continued_segment(trajectory, self.resume)
            trajectory = _with_marked_prompts(
                trajectory, ctx.validation_prompts, key="validation_round", what="validation round"
            )
            trajectory = _with_marked_prompts(
                trajectory, ctx.move_prompts, key="moved", what="moved segment"
            )
        except Exception as exc:
            # The agent finished; a converter defect must not decide its score. Keep the
            # minimal truthful trajectory, say why, and keep the native evidence.
            detail = Redactor(ctx.secrets)(f"{type(exc).__name__}: {exc}")[:500]
            logging.getLogger("orbit.execution").warning(
                "trajectory conversion failed",
                extra={"orbit_data": {"harness": self.harness.name, "error": detail}},
            )
            fallback = Harness.parse_trajectory(
                self.harness,
                replace(context, incomplete=True, incomplete_reason="conversion_failed"),
            )
            # The fallback is what the parser could not replace, whatever else happened.
            return _with_parse_issue(
                _mark_incomplete(fallback, "conversion_failed"),
                {"reason": "conversion_failed", "detail": detail},
            )
        if incomplete_reason is not None:
            trajectory = _mark_incomplete(trajectory, incomplete_reason)
        return trajectory

    def _persist_trajectory(self, ctx: EpisodeContext, trajectory: AtifTrajectory) -> None:
        """Correlate only observed provider/native IDs, then persist before links."""
        assert ctx.trajectory is not None
        consumed: list[Path] = []
        trajectory, links = self._linked_trajectory(ctx, trajectory, token_files=consumed)
        ctx.trajectory.write_trajectory(trajectory)
        if ctx.transport is not None:
            for call_id, trajectory_id, step_id in links:
                ctx.transport.append(
                    TrajectoryLink(
                        episode_id=ctx.episode_id,
                        call_id=call_id,
                        trajectory_id=trajectory_id,
                        step_id=step_id,
                    ),
                    durable=True,
                )

        # A validation snapshot, failed conversion or failed write must leave every
        # original token file available for final publication or diagnosis.
        for path in consumed:
            path.unlink(missing_ok=True)
        if consumed:
            directory = consumed[0].parent
            for folder in (directory, directory.parent):
                with contextlib.suppress(OSError):
                    folder.rmdir()

    def _linked_trajectory(
        self,
        ctx: EpisodeContext,
        trajectory: AtifTrajectory,
        *,
        token_files: list[Path] | None = None,
    ) -> tuple[AtifTrajectory, list[tuple[str, str, int]]]:
        """Redact and link observed calls. Only the publisher consumes token files."""
        receipts = {}
        ambiguous: set[str] = set()
        for record in read_jsonl(ctx.run_dir / "trace.transport.jsonl").records:
            key = record.get("provider_response_id")
            if (
                record.get("kind") != "call"
                or record.get("purpose", "agent") != "agent"
                or record.get("disposition") != "forwarded"
                or not isinstance(key, str)
                or not key
                or not record.get("call_id")
            ):
                continue
            if key in receipts and receipts[key]["call_id"] != record["call_id"]:
                ambiguous.add(key)
            receipts[key] = record
        for key in ambiguous:
            del receipts[key]
        unresolved: set[str] = set()
        calls = {key: record["call_id"] for key, record in receipts.items()}
        links: list[tuple[str, str, int]] = []
        entries = []
        linked: set[str] = set()
        for entry in trajectory.trajectories:
            steps = []
            for step in entry.steps:
                if step.original_trajectory_id or (step.source != "agent" and not step.compaction):
                    steps.append(step)
                    continue
                extensions = dict(step.extensions or {})
                orbit = dict(extensions.get(ORBIT) or {})
                ids = list(step.event_ids)
                if step.metrics and step.metrics.response_id:
                    ids.append(step.metrics.response_id)
                unresolved.update(ambiguous.intersection(ids))
                call_ids = list(
                    dict.fromkeys(
                        calls[key] for key in ids if key in calls and calls[key] not in linked
                    )
                )
                if call_ids:
                    linked.update(call_ids)
                    orbit["transport_call_ids"] = call_ids
                    extensions[ORBIT] = orbit
                    updates: dict[str, object] = {"extensions": extensions}
                    if len(call_ids) == 1:
                        provider_id = next(key for key in ids if calls.get(key) == call_ids[0])
                        if Path(call_ids[0]).name != call_ids[0]:
                            raise TrajectoryConversionError("invalid transport call ID")
                        path = ctx.run_dir / "logs/gateway/tokens" / f"{call_ids[0]}.json"
                        exact = _exact_token_metrics(path)
                        metrics = step.metrics or StepMetrics()
                        if entry.trajectory.agent.name == "computer-use":
                            receipt = receipts[provider_id]
                            metrics = _merge_metrics(
                                metrics,
                                StepMetrics(
                                    input_tokens=receipt.get("input_tokens"),
                                    output_tokens=receipt.get("output_tokens"),
                                    cache_read_tokens=receipt.get("cache_read_tokens"),
                                    cache_write_tokens=receipt.get("cache_write_tokens"),
                                ),
                            )
                        if exact is not None:
                            metrics = _merge_metrics(metrics, exact)
                            if token_files is not None:
                                token_files.append(path)
                        updates["metrics"] = metrics.model_copy(update={"response_id": provider_id})
                    step = step.model_copy(update=updates)
                    links.extend(
                        (call_id, entry.trajectory_id, step.step_id) for call_id in call_ids
                    )
                steps.append(step)
            entries.append(entry.model_copy(update={"steps": steps}))
        trajectory = trajectory.model_copy(update={"trajectories": entries})
        for key in sorted(unresolved):
            trajectory = _with_parse_issue(
                trajectory, {"reason": "ambiguous_provider_response_id", "response_id": key}
            )
        trajectory = AtifTrajectory.model_validate(
            Redactor(ctx.secrets, patterns=False).json(
                trajectory.model_dump(mode="json", exclude_none=True)
            )
        )
        return trajectory, links

    # --- helpers ---

    async def _run_stage(
        self,
        ctx: EpisodeContext,
        sandbox: Sandbox,
        directory: PurePath,
        phase: Phase,
        *,
        stage: Stage,
        verify_python: str | None = None,
        trajectory: bool = False,
    ) -> int:
        layout = _layout(ctx.spec.os)
        entry = directory / stage.entry(ctx.spec.os)
        variables = ctx.variables.values
        placed = ctx.spec.validation_spec if phase is Phase.VALIDATE else ctx.spec.verify
        env = {
            **(
                variables.environment
                if phase is Phase.SETUP
                else variables.verification(
                    placed.environment_mode, validation=phase is Phase.VALIDATE
                )
            ),
            "ORBIT_STAGE_DIR": str(directory),
            "ORBIT_HOME": ctx.home,
        }
        if phase is not Phase.SETUP:
            env.update(
                {
                    "ORBIT_EPISODE_ID": ctx.episode_id,
                    "ORBIT_LLM_JUDGE_LOG_PATH": str(layout.verification / "llm-judge.jsonl"),
                    "ORBIT_REWARD_DECIMALS": str(ctx.spec.reward_decimals),
                    "ORBIT_VERIFY_CONFIG_PATH": str(layout.verification / "config.json"),
                    "ORBIT_TASK_INSTRUCTION_PATH": str(layout.verification / "instruction.md"),
                    "ORBIT_AGENT_JUDGE_LOG_PATH": str(layout.verification / "agent-judge.jsonl"),
                    **ctx.verification_command_env,
                }
            )
            if verify_python is not None:
                env["ORBIT_VERIFY_PYTHON"] = verify_python
            if trajectory:
                env["ORBIT_TRAJECTORY_PATH"] = str(layout.verification / "trajectory.jsonl")
            # Judges retry provider failures until this budget runs out, so a verdict is
            # recorded as failed before the phase deadline kills the verifier.
            if ctx.phase_deadline is not None:
                remaining = max(0, int(ctx.phase_deadline - time.monotonic()))
                env["ORBIT_VERIFY_DEADLINE_SECONDS"] = str(remaining)
        assert ctx.execution is not None
        assert ctx.blobs is not None
        execution_id = f"{phase.value}-{len(ctx.phases) + 1}"
        # Stage code runs in its own directory, unless the Task names Harbor's working
        # directory for its verifier; its entry is then named by its full path.
        workdir = None if phase is Phase.SETUP else placed.workdir
        if workdir is None and ctx.spec.inputs and stage is Stage.TESTS:
            workdir = await _image_workdir(sandbox) if placed.image else ctx.image_workdir
        home = PureWindowsPath if ctx.spec.os is OperatingSystem.WINDOWS else PurePosixPath
        cwd = str(directory) if workdir is None else str(home(ctx.home) / workdir)
        script = entry.name if workdir is None else str(entry)
        argv = (
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                script,
            ]
            if ctx.spec.os is OperatingSystem.WINDOWS
            else ["bash", script]
        )
        if phase is not Phase.SETUP and (user := placed.user) is not None:
            argv = [guestd.PYTHON[ctx.spec.os.value], "-c", _RUN_AS, user, *argv]
        recorder = CommandRecorder(
            execution=ctx.execution,
            blobs=cast(BlobStore, ctx.blobs),
            episode_id=ctx.episode_id,
            phase=phase.value,
            component="task-stage",
            execution_id=execution_id,
            actor="task",
            argv=argv,
            cwd=cwd,
            secrets=ctx.secrets,
        )
        started = time.monotonic()
        timeout_sec = ctx.phase_timeout_sec
        try:
            result = await sandbox.exec(
                argv,
                cwd=cwd,
                env=env,
                timeout_sec=timeout_sec,
                output_sink=recorder.write,
            )
        except asyncio.CancelledError:
            recorder.finish(
                ExecResult(
                    exit_code=None,
                    duration_ms=int((time.monotonic() - started) * 1000),
                ),
                outcome="cancelled",
            )
            raise
        recorder.finish(result)
        if result.timed_out:
            raise PhaseTimeoutError(phase.value, timeout_sec or 0)
        if result.exit_code != 0 and phase is Phase.SETUP:
            raise TaskError(
                f"setup failed with exit code {result.exit_code}: {result.stderr[-500:]}"
            )
        return result.exit_code

    async def _probe_package(
        self, sandbox: Sandbox, python: str, name: str, statement: str
    ) -> None:
        result = await sandbox.exec([python, "-c", statement])
        if not result.ok:
            raise TaskError(
                f"package {name!r} is incompatible with the selected image: "
                f"{result.stderr.strip() or result.stdout.strip()}"
            )

    async def _site_packages(self, ctx: EpisodeContext, sandbox: Sandbox) -> tuple[str, str]:
        """Select the verifier interpreter and its package destination."""
        destination = (
            "site.getusersitepackages()"
            if ctx.spec.os is OperatingSystem.WINDOWS
            else "sysconfig.get_paths()['purelib']"
        )
        script = (
            "import sys,sysconfig,site;"
            "assert sys.version_info >= (3,12), "
            "f'orbit_verify requires Python 3.12+, got {sys.version.split()[0]}';"
            f"print({destination})"
        )
        # The image's own Python first, since that is where the Task's packages are; the
        # framework's own when the image has none recent enough.
        candidates = (
            ("python.exe",) if ctx.spec.os is OperatingSystem.WINDOWS else ("python3", "python3.12")
        ) + (guestd.PYTHON[ctx.spec.os.value],)
        failures = []
        for python in candidates:
            argv = [python, "-c", script]
            if ctx.spec.os is not OperatingSystem.WINDOWS:
                # A missing executable must be a normal probe failure on every Provider.
                argv = ["sh", "-c", 'command -v "$1" >/dev/null 2>&1 && exec "$@"', "sh", *argv]
            result = await sandbox.exec(argv)
            path = result.stdout.strip()
            if result.ok and path:
                return python, path
            failures.append(f"{python}: {result.stderr.strip() or path or 'not available'}")
        raise TaskError(
            "verify-stage Python must be Python 3.12+ and expose site-packages: "
            + "; ".join(failures)
        )

    async def _upload_oracle(
        self, ctx: EpisodeContext, task: Task, sandbox: Sandbox, case: str
    ) -> None:
        folder = getattr(task, "folder", None)
        source = folder.case_dir(case) if folder else None
        if source is None:
            raise TaskError(
                f"the oracle runs the {case} case, and this task has no solution for it"
            )
        # As the agent, since the agent is the account that will run it.
        if ctx.spec.inputs:
            await _upload_input(ctx, sandbox, source, ctx.spec.inputs.solution_dir, oracle=True)
            return
        root = solution_dir(ctx.home, ctx.spec.os)
        await sandbox.upload_dir(str(source), str(root), identity=Identity.AGENT)

    def _verify_timeout(self, ctx: EpisodeContext, *, validation: bool = False) -> float:
        """The limit of ``tests/``'s verifier, or of a validation round's: the Run's verify
        limit, which holds for both, or else the Task's own."""
        return self.timeouts.verification(ctx.spec, validation=validation)

    async def _with_deadline(self, ctx, phase: Phase, seconds: float | None, coro):  # type: ignore[no-untyped-def]
        try:
            return await self._timed(ctx, phase, coro, timeout_sec=seconds)
        finally:
            # Past the limit, so that a stage that failed near it is still its failure.
            await self._copy_failed_stage_logs(ctx)

    async def _timed(
        self,
        ctx: EpisodeContext,
        phase: Phase,
        coro,
        *,
        timeout_sec: float | None = None,
    ):  # type: ignore[no-untyped-def]
        """Record how long a phase took, whether or not it succeeded.

        A phase that timed out or crashed is the one you most want the duration of, so
        the span is written on the way out rather than on success.
        """
        assert ctx.execution is not None
        started_at = datetime.now(UTC)
        started = time.monotonic()
        ctx.current_phase = phase
        if ctx.phase_callback is not None:
            ctx.phase_callback(phase)
        ctx.execution.append(
            PhaseStarted(
                episode_id=ctx.episode_id,
                phase=phase.value,
                component=self.component,
            ),
            durable=True,
        )
        outcome = "succeeded"
        previous_timeout = ctx.phase_timeout_sec
        previous_timer = ctx.phase_timer
        ctx.phase_timer = None
        previous_deadline = ctx.phase_deadline
        ctx.phase_timeout_sec = timeout_sec
        ctx.phase_deadline = None if timeout_sec is None else started + timeout_sec
        try:
            with execution_logging(
                ctx.execution,
                episode_id=ctx.episode_id,
                phase=phase.value,
                component=self.component,
                secrets=ctx.secrets,
            ):
                if timeout_sec is None:
                    return await coro
                async with asyncio.timeout(timeout_sec) as timer:
                    ctx.phase_timer = timer
                    return await coro
        except TimeoutError as exc:
            outcome = "timed_out"
            ctx.failure_phase = phase
            raise PhaseTimeoutError(phase.value, timeout_sec or 0) from exc
        except PhaseTimeoutError:
            outcome = "timed_out"
            ctx.failure_phase = phase
            raise
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except (_Moved, _HandedOff):
            # No failure: the run goes on where the solver moves, or the boot in the episode's
            # next process.
            outcome = "moved"
            raise
        except BaseException:
            outcome = "failed"
            ctx.failure_phase = phase
            raise
        finally:
            finished_at = datetime.now(UTC)
            elapsed = int((time.monotonic() - started) * 1000)
            timing = PhaseTiming(
                phase=phase.value,
                started_at=started_at,
                finished_at=finished_at,
                duration_ms=elapsed,
                outcome=outcome,  # type: ignore[arg-type]
            )
            ctx.phases.append(timing)
            ctx.execution.append(
                PhaseFinished(
                    episode_id=ctx.episode_id,
                    phase=phase.value,
                    component=self.component,
                    level="info" if outcome in ("succeeded", "moved") else "error",
                    outcome=outcome,  # type: ignore[arg-type]
                    duration_ms=elapsed,
                ),
                durable=True,
            )
            ctx.current_phase = None
            ctx.phase_timeout_sec = previous_timeout
            ctx.phase_timer = previous_timer
            ctx.phase_deadline = previous_deadline


@dataclass(frozen=True)
class SolverSnapshot:
    """A source episode's solver as the snapshot it was kept as: the handle a verifier boots
    from, the episode whose agent state it holds, and the image and allocation its solver
    had, as recorded."""

    handle: str
    episode_id: str
    resolved_image: ResolvedImage
    allocation: ResourceAllocation


@dataclass(frozen=True)
class KeptSolver:
    """A source episode's solver, kept running: the request it is reconnected for, which the
    reverification completes with its own egress session, and how it is reconnected."""

    request: SandboxRequest
    attach: Callable[[SandboxRequest], Awaitable[Sandbox]]


class ReverificationProtocol(EpisodeProtocol):
    """Run current verification against a retained episode without rerunning its agent: in
    or beside its kept solver, or, for a snapshot verifier, in a new Sandbox booted from its
    solver's snapshot, which is left as it was."""

    def __init__(
        self,
        solver: KeptSolver | SolverSnapshot,
        source_run_dir: Path,
        sandbox_identity: SandboxProvenance | None,
        *,
        scored_round: int | None = None,
        timeouts: RunTimeouts | None = None,
    ) -> None:
        self.solver = solver
        self.source_run_dir = source_run_dir
        self.scored_round = scored_round
        self.sandbox_identity = sandbox_identity
        self.harness = None  # type: ignore[assignment]
        self.max_steps = 0
        self.stall_limit = 0
        self.agent_enabled = False
        self.timeouts = timeouts or RunTimeouts()
        self.resume = None
        # It runs tests/ alone: what the source episode's agent received is its own.
        self.validation_rounds = 0
        self.check_validation = False
        self.skip_verification = False

    async def run(self, task: Task, ctx: EpisodeContext) -> Verdict:
        copy_trajectory(self.source_run_dir, ctx.run_dir, scored_round=self.scored_round)
        if isinstance(self.solver, SolverSnapshot):
            ctx.started_image = ctx.prepared_image
            ctx.resolved_image = self.solver.resolved_image
            ctx.resource_allocation = self.solver.allocation
            ctx.sandbox_identity = self.sandbox_identity
            ctx.verified_rewards = await self._verify_then_release(task, ctx, snapshot=self.solver)
            return Verdict.completed(await task.score(ctx), metrics=ctx.metrics)
        # Reconnected for this episode: a shared verifier's relay presents its egress session.
        solver = await self.solver.attach(
            self.solver.request.model_copy(
                update=network_settings(ctx, self.solver.request.network)
            )
        )
        await _require_agent_episode(solver, ctx.spec.os, solver.request.episode_id)
        ctx.started_image = solver.request.prepared_image
        ctx.resolved_image = solver.resolved_image
        ctx.resource_allocation = solver.allocation
        ctx.sandbox_identity = self.sandbox_identity
        await _bind_solver(ctx, solver)

        if ctx.spec.verify.environment_mode is VerificationMode.SHARED:
            try:
                await self._capture_solver_evidence(ctx, solver)
                rewards = await self._verify_then_release(task, ctx, solver=solver)
            finally:
                if await self._sanitize_for_retention(ctx, solver):
                    await solver.retain(
                        roles=("solver", "verifier"),
                        reason="preserved after shared reverification",
                    )
                else:
                    await solver.destroy()
                    solver.release_resources()
            ctx.verified_rewards = rewards
            return Verdict.completed(await task.score(ctx), metrics=ctx.metrics)

        try:
            await self._capture_solver_evidence(ctx, solver)
        finally:
            await solver.retain(
                roles=("solver",),
                reason="preserved after artifact capture for reverification",
            )

        ctx.verified_rewards = await self._verify_then_release(task, ctx)
        return Verdict.completed(await task.score(ctx), metrics=ctx.metrics)


def _agent_episode_path(operating_system: OperatingSystem) -> str:
    """Names the episode whose agent last ran in a solver Sandbox."""
    return str(_layout(operating_system).path("agent-episode"))


async def _write_agent_episode(
    sandbox: Sandbox, operating_system: OperatingSystem, episode_id: str
) -> None:
    await sandbox.write_file(_agent_episode_path(operating_system), episode_id.encode())


async def agent_episode(sandbox: Sandbox, operating_system: OperatingSystem) -> str | None:
    """The episode whose agent last ran in a solver Sandbox, as it records it."""
    try:
        return (await sandbox.read_file(_agent_episode_path(operating_system))).decode()
    except Exception:
        return None


async def _require_agent_episode(
    sandbox: Sandbox, operating_system: OperatingSystem, episode_id: str
) -> None:
    """A retained solver serves only the episode whose agent state it still holds.

    Once a later episode continued it, the earlier episode's handle no longer describes it.
    A refused Sandbox is left retained as it was, only disconnected.
    """
    holder = await agent_episode(sandbox, operating_system)
    if holder == episode_id:
        return
    await sandbox.retain(roles=("solver",), reason="refused: it holds another episode's state")
    raise ProviderCapabilityError(
        f"retained sandbox {sandbox.sandbox_id} holds "
        + (f"episode {holder}'s" if holder else "no recorded episode's")
        + f" agent state, not {episode_id}'s"
    )


async def _require_snapshot_episode(
    sandbox: Sandbox, operating_system: OperatingSystem, handle: str, episode_id: str
) -> None:
    """A Sandbox booted from a snapshot serves only the episode whose agent state the
    snapshot holds; the lease destroys a refused one."""
    holder = await agent_episode(sandbox, operating_system)
    if holder != episode_id:
        raise ProviderCapabilityError(
            f"snapshot {handle} holds "
            + (f"episode {holder}'s" if holder else "no recorded episode's")
            + f" agent state, not {episode_id}'s"
        )


async def _restore_native_logs(
    sandbox: Sandbox, operating_system: OperatingSystem, copies: Path, declared: tuple[str, ...]
) -> None:
    """Write an earlier episode's copies of the Harness's logs back where its agent left
    them, as the agent, file by file, so every directory made for them is the agent's."""
    path_type = PureWindowsPath if operating_system is OperatingSystem.WINDOWS else PurePosixPath
    home = path_type(sandbox.agent_home)
    for root in declared:
        source = copies.joinpath(*PurePosixPath(root).parts)
        files = (
            [source]
            if source.is_file()
            else sorted(path for path in source.rglob("*") if path.is_file())
        )
        for file in files:
            if file.is_symlink():
                continue
            relative = file.relative_to(source).parts
            await sandbox.upload_file(
                str(file), str(home.joinpath(root, *relative)), identity=Identity.AGENT
            )


def validation_rounds(
    task: Task,
    harness: Harness,
    override: int | None,
    *,
    skip_verification: bool = False,
) -> int:
    """How many validation rounds an agent of ``harness`` receives in an episode of ``task``:
    the Run's ``override``, else the Task's; none for the oracle and nop, which never loop,
    nor in a Run that skips verification, since a round verifies.

    A count that cannot hold is refused, before anything is prepared.
    """
    if skip_verification or isinstance(harness, (OracleHarness, NopHarness)):
        return 0
    rounds = task.spec.validation_rounds if override is None else override
    if rounds:
        asked = (
            f"its [agent].validation_rounds = {rounds}"
            if override is None
            else f"the Run's validation_rounds = {rounds}"
        )
        _require_resume(harness, asked=asked)
    return rounds


def _require_resume(harness: Harness, *, asked: str = "validation_rounds") -> None:
    """Refuse rounds for a ``harness`` that cannot resume its native session, which is how
    every turn after the first begins; ``asked`` names the setting that asked for them."""
    if (
        not isinstance(harness, AutonomousHarness)
        or isinstance(harness, (OracleHarness, NopHarness))
        or harness.resume_support is not ResumeSupport.NATIVE
    ):
        raise AgentUnsupportedError(
            f"{harness.name} cannot resume its native session, which each turn after a "
            f"validation round does: {asked} needs a Harness with native resume, or set "
            "validation_rounds = 0"
        )


def _round_status(error: Exception) -> Status:
    """What a validation round's failure is, as an Episode's would be: a verifier that runs
    out of time, crashes or writes no result, or whose Sandbox the Task's code loses to its
    memory or storage, is the Task's; anything else the environment's."""
    if isinstance(error, PhaseTimeoutError):
        return Status.TIMEOUT
    if isinstance(error, (TaskError, ResourceExhaustedError)):
        return Status.TASK_ERROR
    return Status.ENV_ERROR


def _minutes(seconds: float) -> str:
    return f"{max(seconds, 0.0) / 60:.1f}".removesuffix(".0")


def _gib(mb: int) -> str:
    return f"{mb / 1024:.1f}".removesuffix(".0") + " GiB"


def _counted(count: int, noun: str) -> str:
    return f"{count} {noun}" + ("" if count == 1 else "s")


def _listed(items: Sequence[str], conjunction: str = "and", *, serial: bool = False) -> str:
    """``a``, ``a and b``, ``a, b and c``, or with ``serial`` ``a, b, and c``."""
    *rest, last = items
    if not rest:
        return last
    return f"{', '.join(rest)}{',' if serial and len(rest) > 1 else ''} {conjunction} {last}"


def _machine(allocation: ResourceAllocation) -> str:
    """The paragraph that states the machine the agent has, each one of several nodes: the
    allocation's CPUs, memory and storage are each node's, its GPUs all nodes' together."""
    count = max(len(allocation.nodes), 1)
    disk = allocation.storage_mb
    space = f"{disk} MiB" if disk % 1024 else _gib(disk)
    resources = [
        _counted(allocation.cpus, "CPU"),
        f"{_gib(allocation.memory_mb)} of memory",
        f"{space} of writable disk space at startup",
    ]
    gpu = allocation.gpu
    if gpu is not None:
        each = gpu.requested_count // count
        models = tuple(dict.fromkeys(device.model for device in gpu.observed_devices))
        part = _counted(each, "GPU") + (f" ({_listed(models)})" if models else "")
        if gpu.memory_mb is not None:
            whose = "its" if each == 1 else "each one's"
            part += f", with {_gib(gpu.memory_mb)} of {whose} memory"
        resources.append(part)
    machine = "Your machine" if count == 1 else f"Each of your {count} machines"
    text = MACHINE_NOTE.format(machine=machine, resources=_listed(resources, serial=True))
    if count > 1:
        names = [f"node{index}" for index in range(count)]
        # The one other node by its name; of several, any of them.
        node, target = (
            (names[1], names[1]) if count == 2 else ("NODE", f"NODE ({_listed(names[1:], 'or')})")
        )
        text += " " + NODES_NOTE.format(
            names=_listed(names), first=names[0], node=node, target=target
        )
    return text + "\n"


def _apart(above: str, below: str) -> str:
    """``above``, as written, then ``below`` after a blank line."""
    ending = len(above) - len(above.rstrip("\n"))
    return above + "\n" * max(0, 2 - ending) + below


def _terms(rounds: int, seconds: float, *, scored: bool = True) -> str:
    """The terms of the agent's work below its instruction: that ending its turn submits
    it, what ``rounds`` validation rounds give it, and its time, ``seconds``, and what is
    scored if that time runs out. Where nothing is ``scored``, its time alone."""
    minutes = _minutes(seconds)
    if not scored:
        return f"{TIME_LIMIT.format(minutes=minutes)} {TIME_OUT_UNSCORED}\n"
    if not rounds:
        return " ".join([TIME_LIMIT.format(minutes=minutes), SUBMITTED_FINAL, TIME_OUT]) + "\n"
    many = rounds > 1
    counted = COUNTED_ROUNDS.format(
        first=f"Your first {rounds} submissions" if many else "Your first submission",
        are="are" if many else "is",
        rounds="validation rounds" if many else "a validation round",
        each="each is" if many else "it is",
        free=ROUNDS_FREE,
        them="them" if many else "it",
    )
    sentences = [TIME_SHARED.format(minutes=minutes), SUBMITTED, counted, TIME_OUT_SUBMITTED]
    return " ".join(sentences) + "\n"


def _round_prompt(
    record: ValidationRound,
    rounds: int,
    left: int,
    feedback: str | None,
    seconds_left: float,
    *,
    reward_decimals: int,
) -> str:
    """The prompt that gives the agent one validation round's result: framework-owned and
    minimal, which round it was of how many, and its score, or that it has none and why, the
    feedback of the stage that validates verbatim, if it wrote any, the rounds left, or that
    the next submission is final, and the time the agent has left."""
    result = (
        f"score {record.reward:.{reward_decimals}f}"
        if record.reward is not None
        else f"no score ({record.status.value})"
    )
    lines = [f"Validation round {record.index} of {rounds}: {result}."]
    if feedback is not None:
        lines += ["", "Feedback:", "<feedback>", feedback.rstrip("\n"), "</feedback>"]
    last = f"Validation rounds left: {left}." if left else LAST_ROUND
    lines += ["", f"{last} {TIME_LEFT.format(minutes=_minutes(seconds_left))}"]
    return "\n".join(lines)


def _with_marked_prompts(
    trajectory: AtifTrajectory, prompts: dict[int, str], *, key: str, what: str
) -> AtifTrajectory:
    """Mark the user step of each of ``prompts`` with ``key``: where a validation round's
    next turn begins, or where a turn a move cut resumes; a prompt the parsed session lacks
    is a parse issue."""
    if not prompts:
        return trajectory
    steps = list(trajectory.root.steps)
    found: set[int] = set()
    # In order, as they were given: two may read the same.
    position = 0
    for index, prompt in sorted(prompts.items()):
        for at in range(position, len(steps)):
            step = steps[at]
            if step.source == "user" and text_of(step).strip() == prompt.strip():
                extra = dict(step.extensions or {})
                extra[ORBIT] = {**(extra.get(ORBIT) or {}), key: index}
                steps[at] = step.model_copy(update={"extensions": extra})
                found.add(index)
                position = at + 1
                break
    trajectory = trajectory.with_root(steps=steps)
    for index in sorted(set(prompts) - found):
        issue = {
            "reason": f"{key}_not_found",
            "detail": f"no user message of the session is {what} {index}'s prompt",
        }
        trajectory = _with_parse_issue(trajectory, issue)
    return trajectory


def _continued_segment(trajectory: AtifTrajectory, resume: Resume) -> AtifTrajectory:
    """This episode's part of a native session an earlier episode began.

    The native session holds every turn so far, and the parser converts all of them. The
    earlier steps are the earlier episodes' and are dropped, so each episode's trajectory,
    like its transport trace and limits, covers what it ran itself.
    """
    source = resume.trajectory
    link: dict[str, object] = {
        "episode_id": resume.source.episode_id,
        "trajectory_id": source.root.trajectory_id if source is not None else None,
    }
    before: int | None = None
    if source is not None:
        # A first episode began the session; a continuation says where its own part
        # began, unless it could not tell.
        earlier = ((source.root.trajectory.extensions or {}).get(ORBIT) or {}).get("resumed_from")
        prior = 0 if earlier is None else earlier.get("native_steps")
        if prior is not None and len(trajectory.root.steps) > prior + len(source.root.steps):
            end = prior + len(source.root.steps)
            if _same_step(trajectory.root.steps[end - 1], source.root.steps[-1]):
                before = end
    if before is None:
        issue = {
            "reason": "continuation_boundary_not_found",
            "detail": "the earlier episodes' steps are kept: their end was not found",
        }
        return _with_orbit(_with_parse_issue(trajectory, issue), resumed_from=link)

    steps = []
    for index, step in enumerate(trajectory.root.steps[before:], start=1):
        compaction = step.compaction
        if compaction and compaction.step_id_start and compaction.step_id_end:
            # A range crossing the session cut needs the earlier episode for replay.
            start = compaction.step_id_start - before
            end = compaction.step_id_end - before
            compaction = compaction.model_copy(
                update={
                    "step_id_start": start if start > 0 else None,
                    "step_id_end": end if start > 0 else None,
                }
            )
        steps.append(step.model_copy(update={"step_id": index, "compaction": compaction}))
    root_id = trajectory.root.trajectory_id
    children = []
    kept = set()
    for entry in trajectory.trajectories[1:]:
        meta = entry.trajectory
        if meta.parent_trajectory_id == root_id:
            if meta.parent_step_id is None or meta.parent_step_id <= before:
                continue
            meta = meta.model_copy(update={"parent_step_id": meta.parent_step_id - before})
            entry = entry.model_copy(update={"trajectory": meta})
        elif meta.parent_trajectory_id not in kept:
            continue
        children.append(entry)
        kept.add(entry.trajectory_id)
    segment = trajectory.with_root(steps=steps).with_metadata(
        child_trajectory_ids=[
            key for key in trajectory.root.trajectory.child_trajectory_ids if key in kept
        ],
        final_metrics=_segment_metrics(steps),
    )
    segment = segment.model_copy(update={"trajectories": [segment.root, *children]})
    return _with_orbit(segment, resumed_from={**link, "native_steps": before})


def _same_step(parsed: Step, recorded: Step) -> bool:
    # Local step numbers can differ across continuations. Neither a blank
    # compaction step nor a reused action ID identifies the prior session cut.
    if parsed.source != recorded.source or parsed.content != recorded.content:
        return False
    if parsed.compaction or recorded.compaction:
        if not parsed.compaction or not recorded.compaction:
            return False
        if (parsed.compaction.boundary, parsed.compaction.summary) != (
            recorded.compaction.boundary,
            recorded.compaction.summary,
        ):
            return False
        if not parsed.compaction.summary and not set(parsed.event_ids).intersection(
            recorded.event_ids
        ):
            return False
    return [(a.action_id, a.name, a.arguments) for a in parsed.actions] == [
        (a.action_id, a.name, a.arguments) for a in recorded.actions
    ]


def _segment_metrics(steps: list[Step]) -> FinalMetrics:
    """Token totals only when every model-backed step reported its usage."""
    agent = [
        step
        for step in steps
        if step.source == "agent" or (step.compaction and step.metrics is not None)
    ]
    if not agent or any(step.metrics is None for step in agent):
        return FinalMetrics(total_steps=len(steps))

    def total(name: str) -> int | None:
        values = [getattr(step.metrics, name) for step in agent]
        return None if any(value is None for value in values) else sum(values)

    return FinalMetrics(
        total_input_tokens=total("input_tokens"),
        total_output_tokens=total("output_tokens"),
        total_cache_read_tokens=total("cache_read_tokens"),
        total_cache_write_tokens=total("cache_write_tokens"),
        total_reasoning_tokens=total("reasoning_tokens"),
        total_steps=len(steps),
    )


def _with_orbit(trajectory: AtifTrajectory, **fields: object) -> AtifTrajectory:
    extra = dict(trajectory.root.trajectory.extensions or {})
    extra[ORBIT] = {**(extra.get(ORBIT) or {}), **fields}
    return trajectory.with_metadata(extensions=extra)


@contextlib.contextmanager
def _attributed(ctx: EpisodeContext) -> Iterator[None]:
    """Attribute an agent failure to what the Gateway saw cause it.

    Agent programs report a refused call, or a provider that failed their calls, as their own
    error: an API error, a provider limit, a failed turn. Whatever they say, an agent phase
    that fails after the Gateway refused a call was stopped by that limit, and one whose
    program fails while the provider fails its calls was stopped by the provider, which only
    the Gateway knows.
    """
    try:
        yield
    except (AgentError, EnvironmentError_) as error:
        refusal = ctx.limit_refusal() if ctx.limit_refusal is not None else None
        if refusal is not None:
            raise BudgetExceededError(
                refusal.name, float(refusal.configured_value), refusal.observed_value
            ) from error
        failure = ctx.model_provider_failure() if ctx.model_provider_failure is not None else None
        if failure is None or not _program_failed(error):
            raise
        raise ModelProviderError(
            f"the model provider was failing the agent's calls as its program stopped: "
            f"{failure}; {error}"
        ) from error


def _program_failed(error: Exception) -> bool:
    """Whether a Harness reported its program's own failure, in the program's words, behind
    which a model provider failing its calls may be: an AgentError of no narrower kind, or a
    subscription's login or entitlement as the CLI put it; not what Orbit found wrong
    itself, such as a missing native session or a trajectory it could not convert."""
    return type(error) is AgentError or isinstance(
        error, (SubscriptionAuthenticationError, SubscriptionEntitlementError)
    )


def _with_parse_issue(trajectory: AtifTrajectory, issue: dict[str, object]) -> AtifTrajectory:
    extra = dict(trajectory.root.trajectory.extensions or {})
    orbit = dict(extra.get(ORBIT) or {})
    orbit["parse_issues"] = [*orbit.get("parse_issues", ()), issue]
    extra[ORBIT] = orbit
    return trajectory.with_metadata(extensions=extra)


def _mark_incomplete(trajectory: AtifTrajectory, reason: str) -> AtifTrajectory:
    extra = dict(trajectory.root.trajectory.extensions or {})
    orbit = dict(extra.get(ORBIT) or {})
    orbit.update(incomplete=True, incomplete_reason=reason)
    extra[ORBIT] = orbit
    return trajectory.with_metadata(extensions=extra)


def _exact_token_metrics(path: Path) -> StepMetrics | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text())
        if not isinstance(payload, dict):
            raise TypeError("token evidence must be an object")
        known = {
            name: payload.get(name)
            for name in (
                "prompt_token_ids",
                "completion_token_ids",
                "logprobs",
            )
            if name in payload
        }
        extra = {
            name: value
            for name, value in payload.items()
            if name
            not in {
                "prompt_token_ids",
                "completion_token_ids",
                "logprobs",
            }
        }
        metrics = StepMetrics(
            **known,
            extensions={ORBIT: extra} if extra else None,
        )
    except (OSError, TypeError, ValueError) as exc:
        raise TrajectoryConversionError(
            f"invalid exact token evidence for {path.stem}: {exc}"
        ) from exc
    return metrics


def _merge_metrics(
    current: StepMetrics | None,
    exact: StepMetrics,
) -> StepMetrics:
    if current is None:
        return exact
    values = current.model_dump(exclude_none=True)
    exact_values = exact.model_dump(exclude_none=True)
    if "extensions" in exact_values:
        extensions = values.setdefault("extensions", {})
        for namespace, fields in exact_values.pop("extensions").items():
            extensions[namespace] = {**extensions.get(namespace, {}), **fields}
    values.update(exact_values)
    return StepMetrics.model_validate(values)


class _RecordedSandbox:
    """Record framework-issued harness commands while delegating every other operation."""

    def __init__(
        self,
        ctx: EpisodeContext,
        sandbox: Sandbox,
        *,
        component: str,
        actor: Literal["framework", "task"] = "framework",
        env: dict[str, str] | None = None,
    ) -> None:
        self._ctx = ctx
        self._sandbox = sandbox
        self._component = component
        self._actor = actor
        self._env = env or {}
        """The Task's variables, and for the agent the Run's, beneath each command's own."""

    def __getattr__(self, name: str):  # type: ignore[no-untyped-def]
        return getattr(self._sandbox, name)

    async def exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: float | None = None,
        identity: Identity = Identity.FRAMEWORK,
        output_sink: ExecOutputSink | None = None,
    ) -> ExecResult:
        assert self._ctx.execution is not None
        assert self._ctx.blobs is not None
        self._ctx.harness_execution_counter += 1
        counter = self._ctx.harness_execution_counter
        recorder = CommandRecorder(
            execution=self._ctx.execution,
            blobs=cast(BlobStore, self._ctx.blobs),
            episode_id=self._ctx.episode_id,
            phase=Phase.AGENT.value,
            component=self._component,
            execution_id=f"agent-harness-{counter}",
            actor=self._actor,
            argv=[str(part) for part in argv],
            cwd=cwd,
            secrets=self._ctx.secrets,
        )

        async def emit(stream: Literal["stdout", "stderr"], data: bytes) -> None:
            await recorder.write(stream, data)
            if output_sink is not None:
                await output_sink(stream, data)

        started = time.monotonic()
        try:
            result = await self._sandbox.exec(
                argv,
                cwd=cwd,
                env={**self._env, **(env or {})} or None,
                timeout_sec=timeout_sec,
                identity=identity,
                output_sink=emit,
            )
        except asyncio.CancelledError:
            recorder.finish(
                ExecResult(
                    exit_code=None,
                    duration_ms=int((time.monotonic() - started) * 1000),
                ),
                outcome="cancelled",
            )
            raise
        except BaseException:
            recorder.finish(
                ExecResult(
                    exit_code=None,
                    duration_ms=int((time.monotonic() - started) * 1000),
                ),
                outcome="failed",
            )
            raise
        recorder.finish(result)
        if result.timed_out and self._component == "harness-launch":
            raise PhaseTimeoutError(Phase.AGENT.value, timeout_sec or 0)
        return result
