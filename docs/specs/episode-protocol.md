# Episode protocol

The episode protocol (`EpisodeProtocol`) turns one prepared Task instance into one Episode
with the same phase order for container and VM sandboxes.

## Inputs

Before the protocol starts, the engine has already:

- loaded the Task folder into `TaskSpec` and resolved its
  [variables](task-authoring.md#variables);
- linted the Task, decided any image kind its folder leaves open
  ([Source selection](sandbox-image.md#source-selection-and-identity)), selected the
  Provider of each of its Sandboxes
  ([Provider selection](sandbox-image.md#provider-selection)), and prepared the solver
  image and any dedicated verifier image for those Providers, or for the Fleet named them
  for its Nodes to prepare;
- run each selected leaf's preflight and container-feature probes;
- resolved the Harness, its effective Skill and MCP resources and its authentication path,
  and created the episode's capabilities, evidence sinks and RunLock inputs.

Image acquisition and building are preparation, not a protocol phase. `orbit prepare`
stops at that boundary: it builds images, in a build VM where a VM image needs one, and
runs no episode.

## Phase order

```text
provision -> setup -> agent/oracle -> final evidence capture
          -> shared, snapshot or separate verify -> teardown/retention -> result
```

An agent that receives [validation rounds](#validation-rounds) repeats one step,
`agent -> save, validate, boot`, once per round before its last turn. A turn whose Sandbox
reaches its deadline [moves](#moves), `save, boot`, and goes on.

Every phase is timed and attributed on its own. Agent and verify default to the Task's
`[agent].timeout_sec` and `[verifier].timeout_sec`; setup has a fixed framework bound of
1800 s, a guard against a hung setup rather than a scored budget. Run policy may override
`timeouts.agent` and `timeouts.verify` with positive seconds, and `validation_rounds` with a
count. Neither time nor rounds is ever unlimited, so every agent and verifier ends and frees
its Sandbox; a Run that needs no practical limit sets a large number. Overrides enter the
RunLock and the configuration hash without changing the Task identity.

An autonomous agent's deadline starts at Harness launch, after installation, resource
staging and network policy, and a Policy Harness's covers its whole rollout; evidence
capture, verification and cleanup consume none of it. An agent timeout is final: it is not
retried, and no retention keeps its Sandbox but a failed verifier stage's
([Teardown and retention](#teardown-and-retention)). Teardown is shielded from cancellation
on every exit path, and SIGTERM cancels a command as Ctrl-C does, so a supervisor that stops
`orbit` still lets it release every Sandbox it created.

### Provision

When a local Run can satisfy a whole GPU request but all suitable devices are busy, it
waits for capacity. Queue time counts toward elapsed wall time and is excluded from
the verifier's deadline so another episode cannot consume the scoring budget.
An impossible device count or model fails before waiting.

Each Sandbox comes from the Provider the Run selected for its Task and role; a
continuation continues on the Provider that kept its solver. The Provider admits the
requested resources, creates the sandbox, and returns the image and allocation it actually
started, which enter the RunLock rather than the request.

Shared verification provisions one Sandbox with role `shared`. Separate and snapshot
verification provision a `solver` first and a `verifier` only after the solver's evidence
is captured. The image declares the agent account and home; Orbit adds no Task path prefix
and pre-creates no artifact.

### Setup

If `environment/setup/` exists, Orbit uploads it to the root-only staging directory, opens
egress, and runs its entry once with that directory as cwd. Where
`[verifier.validation].visibility` is true, the stage that validates is in place read-only
for the agent by the time setup ends ([Task authoring](task-authoring.md#validation)).

### Agent or oracle

Orbit rejects an unsupported Harness and OS combination before provisioning. It installs
the selected Harness and its declared resources, checks staged stdio MCP commands, then
applies the agent's network policy. Autonomous Harnesses launch inside the sandbox, in
`[agent].workdir` or else the agent's home; Policy Harnesses drive the framework-owned
`TaskEnv`. The evaluated solver and the oracle, which runs a calibration case, both run as
the image's agent account.

The agent's first prompt is the Task's instruction, verbatim, between the Run's
`[agent].instruction_prefix` and `instruction_suffix` where it sets them; a Policy Harness
receives the same text as its first observation's instruction. The framework composes it,
so every Harness receives it alike. A [continuation](#continuation) given a message has the
message alone, verbatim, in place of all three. Later prompts, the oracle and the
verifier's `instruction.md` never carry the prefix or suffix.

A Policy Harness can request a screenshot with that instruction or after an action batch.
The environment records each ordered batch as one step with at most one final
image. It crops a requested region before fitting the image to the policy's size
limits. Subsequent input still uses full desktop coordinates so inspecting a region
cannot change the target of a click. An empty batch ends the rollout.
An unchanged screen can be intentional, so only an explicit stall limit treats it as
a reason to stop. A Policy Harness declares the extra tools it grants and maps
each named call and its validated arguments to a command. The protocol runs that
command in the same Sandbox with the agent identity and network policy so tool use
stays within the Task's execution boundary. The first failure stops the
batch so dependent actions cannot run against an unexpected state. The trajectory
retains the witnessed prefix on interruption.

By default, Orbit appends the time limit and the terms of submission to an autonomous
Harness's first prompt. It explains what ending a turn submits, what each
[validation round](#validation-rounds) gives the agent and what is scored on timeout.
Only the Task's instruction can say what the work is checked against, since the agent
could game a disclosed check. A Run that [skips verification](#verify) omits the
submission and scoring rules.

The same prompt describes the Sandbox's CPUs, memory, writable disk space at startup
and GPUs per [node](task-authoring.md#nodes), since tools in a container may report the
Host's resources. Setting `agent.append_run_info = false` in the Run omits the separator
and everything Orbit appends, including multi-node access instructions. Limits, scoring
and later prompts are unchanged.

Only the oracle's calibration case is uploaded, and only for an oracle episode. `tests/`
and `validation/` are absent in every turn but for the read-only copy that `visibility`
gives. Answers are withheld by when they are staged and by the root-only staging directory,
not by a conventional path or a flag a Task must remember.

An agent run that ends early, by a timeout, a limit, a failure or a refusal, still goes on
to evidence capture and verification, because what it left is its work; the Episode keeps
the status that stopped the agent, with `rewards` from verification. An agent phase that
never reached its run, or a guest that stopped replying, ends the Episode without
verification. So does a run whose program fails while the model provider fails its calls,
as the Gateway saw ([Transport trace](trace.md#transport-trace)): the Episode ends
`env_error` (`ModelProviderError`) and nothing scores it.

A Sandbox lost to memory or storage ends the Episode at once, without verification, unless
what stopped the agent before stands as above. The loss is `MemoryExhaustedError` after an
OOM kill in it, whether the Task's memory or the Host's ran out, and `StorageExhaustedError`
once Orbit's write finds its disk full. In the Sandbox the agent ran in, during its phase or
shared verification, that is the agent's own [final](trace.md#result-and-run-status) status,
`memory_exhausted` or `storage_exhausted`, since what the agent left still holds memory and
disk. In setup and in a separate or snapshot verifier it is the Task's: `task_error`. A
process the kernel ends while the Sandbox goes on, and a write that fails as on a full disk,
are no loss. Which evidence counts is in the
[Provider contract](sandbox-image.md#provider-contract).

### Evidence capture

While the agent runs, Orbit periodically copies the files the Harness declares in
`Harness.logs` into `logs/<harness>/`, transferring what each file gained, over a second
guest connection, so the evidence outlives a Sandbox lost before the agent finishes and a
running command never blocks it. Nothing is converted while the agent runs. The guest stops
the agent's process tree at its deadline, after which Orbit makes a final copy that also
recopies a file the CLI rewrote and drops one the guest removed from a declared log that
still lists files, such as a SQLite write-ahead log folded back into its store. Conversion
is a pure function of the copied bytes and runs after the final copy, and after each turn a
validation round follows; an interrupted run or an incomplete copy yields a trajectory
marked incomplete.

Once the agent's work is done, the Task's
[collect hooks](task-authoring.md#collecting-runtime-state) run in the solver before
anything is copied or saved; a failed one is only recorded. With separate
verification, or when run policy sets `artifacts.collect = "host"`, every Task-declared
artifact is captured as an immutable snapshot, without following links
([Artifact copying](task-authoring.md#artifact-copying)); a volume artifact that a separate
verifier views is copied only when the Run keeps it. With the default `"none"`, the copy
lives only as long as the episode. Shared and snapshot verification copy nothing.

Under snapshot verification, and under separate verification where the verifier views the
solver's [volumes](task-authoring.md#volumes), Orbit then sanitizes the solver as for
retention and saves it as a snapshot within the 1800 s framework bound, so the verifier's
budget covers only booting the verifier and its tests. A failure here is the solver's.

### Verify

Shared verification uploads `tests/` into the completed solver. Separate verification
releases or retains the solver per run policy, provisions a fresh verifier, restores the
captured artifacts to their original absolute paths and uploads `tests/`. A dedicated
[Harbor verifier image](../guides/harbor.md) supplies its own tests, which Orbit leaves
intact. Separate verification never reruns setup or copies the solver's filesystem.
Where the solver's leaf serves it, the verifier mounts views of the solver's volumes
from its snapshot instead of copies. Where the leaf
then refuses that verifier, Orbit copies the volumes and starts one without views, since
views only spare a copy. Snapshot verification boots the verifier from the solver's
snapshot, on the leaf that saved it, with the verifier's resources and the solver's
account: the solver's whole disk is there, without copying it through the Host or changing
the solver.

Releasing the solver before a verifier of its own boots, and each verifier when it is done,
a validation round's included, spends none of a verifier's budget, since a Provider may
take a minute to destroy a Sandbox. Like teardown, it has no limit of its own: a guest or
Provider that stops answering leaves the episode for a person to debug, rather than Orbit
giving up on its Sandbox.

Verification runs as framework-controlled Task code in every mode, as the framework's
elevated identity unless the Task names a `[verifier].user`, and with the verifier's network
([Task authoring](task-authoring.md#resources-and-network)), which Orbit applies just before
`tests/` or `validation/` runs and records in the trace. In a shared solver it replaces the
agent's, which is why such a solver is created able to apply both
([Security](security.md#1-a-sandbox-has-only-declared-ways-out)). Before each attempt Orbit
clears the [verification runtime](verification.md#runtime) and the result directory,
stages the Task and its inputs, and runs the OS entry.
[Task authoring](task-authoring.md#tests) describes the entry, its Python and its
[result](verification.md#result).

A Run with nothing to check, such as one that collects trajectories or a continuation's
intermediate turns, sets `verification.skip` (`orbit run --skip-verification`). Its agent
receives no validation rounds; once the agent's evidence is captured, no verifier runs and
nothing is saved for one, so the solver is kept, saved or destroyed only as its retention
asks. Its results have no rewards and record `verification_skipped`, since a reward no
verifier gave would be read as the agent's score, and are not
[reportable](security.md#7-a-result-carries-what-produced-it). Its solver is selected
and requested as a verifying Run's, so one it kept as the Task's verification needs can be
[reverified](#reverification), or continued by a verifying Run, later.

### Teardown and retention

`sandbox_retention.solver` and `.verifier` default to `destroy`. `keep` leaves the Sandbox
running. For the solver, `snapshot` saves its disk and destroys the Sandbox so later
Sandboxes can boot from the disk. For separate verification, Orbit saves this snapshot
before starting the verifier so both stages can use the same GPUs in turn.
Shared verification still needs the solver running until scoring ends. A snapshot holds
files, not processes, memory or a desktop session. Before either, Orbit removes the stages
it staged (setup, `validation/`, `tests/` and the oracle's calibration case), verification
data, the result directory and known credentials. A kept solver or snapshot holds only
what the agent had and, under shared verification, what verification then left in the
workspace. A failure of required sanitation forces destruction.

A setting that cannot hold is refused before anything is prepared. Under snapshot
verification the solver is saved whatever its retention, and the snapshot it keeps is the
one its verifier booted from, so it cannot be kept running, and a kept verifier needs the
snapshot kept. With validation rounds no solver is kept running, since each after the first
runs on a round's snapshot; `snapshot` keeps the last one's disk. A moved solver that `keep`
asks for is kept as a snapshot.

`orbit sandbox save EPISODE_DIR` later saves an episode's kept solver as a snapshot and
destroys it, so a solver kept for follow-up turns need not hold its machine between them.
The episode's result then records the snapshot in place of the kept Sandbox, which a
continuation boots from; a kept solver that a later episode continued holds that episode's
agent state, and is saved only for it.

A run of `tests/` or `validation/` that ends in an error, not its time limit, keeps the
Sandbox it ran in as it left it, whatever the retention, recorded `unsanitized` so no Run
continues from or reverifies it, and copies the end of each file it left in the verifier
directory into its records' `logs/verifier`: a crash is the Task's to debug. An episode
keeps at most one failed round this way. A kept Sandbox holds what admitted it, such as GPUs
and memory, until it is destroyed, so a Run that fills its Host with kept Sandboxes waits.
The result and RunLock record the requested policy, the Provider's outcome, the retained
handle, its cleanup command and any reason.

### Validation rounds

`[agent].validation_rounds`, or the Run's `validation_rounds`, is `N`, how many results of
[`validation/`](task-authoring.md#validation), or of `tests/` for a Task without it, the
agent receives. With `N > 0` the agent works in up to `N + 1` turns, a round follows each
turn but the last, its result is the agent's next prompt, and `tests/` scores the final
state once. Only the evaluated agent receives rounds.

A turn ends when the Harness's program exits zero with no limit, timeout or failure, so the
agent submits by ending its turn and any Harness that resumes its session can take part. A
turn that anything else ends is the last, but for one its Sandbox's deadline cuts, which
[moves](#moves). Only work the agent submitted counts: after a round, `tests/` scores the
agent's last submission, in a solver booted from that round's snapshot, so an edit its time
cuts short never costs it a state it validated. Each round, whatever the verification mode:

1. copies the agent's logs and converts its trajectory so far, runs the collect hooks, and
   under separate verification captures the artifacts;
2. sanitizes the solver and saves it as a snapshot, which stops it; the previous round's
   snapshot is then released, so the agent's last submission is always kept;
3. runs `validation/`, or else `tests/`, with that trajectory in the round's verifier, a new
   Sandbox placed by `[verifier.validation]` over `[verifier]`: shared, booted from the
   snapshot with the solver's resources and no sudo; snapshot, booted from it with the
   verifier's resources; separate, of the verifier's image with the artifacts restored. It
   has that verifier's network, account, variables and limit, and Run retention never keeps
   it;
4. boots the next turn's solver from the snapshot on the same leaf, without setup, and the
   Harness resumes its native session with the round's prompt.

The rounds are the same in every mode so that nothing a verifier does reaches the state the
agent continues from. The agent's time covers all its turns, and saves, validation and boots
spend none of it, so a Task's time limit means the same with and without rounds. Gateway
limits count across the turns, which share one session, closed between turns. A round
whose verifier produces no score is given to the agent as unscored and the episode goes on;
a save or boot that fails ends the episode without a score.

The prompts are framework-owned and minimal: the first states the terms by default
([Agent or oracle](#agent-or-oracle)), and each round's gives which round it was, its score
or why it has none, the stage's [feedback](verification.md#feedback) verbatim, the rounds
left and the time left. Neither says what the work is checked against. Rounds need a
Harness with native resume and a leaf that saves as many snapshots in a row as the solver
plans ([Provider selection](sandbox-image.md#provider-selection)); a Run that lacks either
is refused before provisioning.

### Changing allocations

A Provider with fixed resources can return a collected submission to the
dispatcher when the next Sandbox requires a different allocation. Verification
then begins directly from that submission. This prevents a smaller verifier from
receiving the solver's larger budget or having to boot that solver first.
A validation round also preserves the solver snapshot for the following turn.
Every handoff belongs to the same episode, trajectory and budget. If the agent
stopped early, final verification adds the score to its original failure status.

### Moves

A Provider that holds a Sandbox only until a set time, as a scheduler holds an allocation
for its wall time, gives the Sandbox a deadline, the latest time to begin saving it
([Providers](../../packages/orbit-run/src/orbit/run/providers/cluster/README.md#clusters)). A run of
the agent is bounded by that deadline, less a margin for stopping the agent and saving the
solver, as by the agent's time. Where the deadline ends a run first the turn is not over:
the solver **moves**, so an episode can last longer than any one Sandbox.

1. The agent's logs are copied, and the solver is sanitized and saved as a snapshot.
2. A solver boots from the snapshot where its Provider holds it, with the solver's
   resources and network, without setup.
3. The Harness resumes the cut session with a neutral framework prompt: the work was moved
   to another machine, the files are as the agent left them, every process was stopped, and
   the time left.

The run's time until the cut is the agent's; the save, any wait for room and the boot are
not. A move ends no turn and spends no round, and a turn that would start too close to the
deadline moves first. A run that leaves no native session cannot go on, and the episode ends
with the environment's error, unscored. Each verifier gets a Sandbox that lasts its limit:
where the solver's would not, the solver moves first.

A Provider may recover from confirmed allocation loss at a durable submission boundary.
Before validation completes, the same submission is validated again. After feedback is
committed, the next turn can restart from the saved session. Only the fixed final
submission can resume final verification. Recovery keeps the episode identity, completed
rounds and spent budget. If no safe continuation exists, the usual lost-guest rules apply.

A Provider that holds no Sandbox past the process that runs the episode, as a batch job
holds none past its wall time, hands the episode off: it makes the snapshot durable and
ends this process's part unverified, with a continuation record of the snapshot, the
agent's time and limits spent, and the episode's progress so far. A later process continues
the same episode from that record, and its result, RunLock and trajectory describe the
whole episode, so it stays one sample however long its agent works. The result records each
solver Sandbox the agent worked in as a [segment](trace.md#result-and-run-status), and the
trajectory marks each resuming prompt with `moved` in the
[Orbit extension](trace.md#atif-trajectory).

## Reverification

`orbit reverify TASK SOURCE_RUN` reruns the current verification against a retained solver
without its agent, an internal authoring optimization. It reuses an answer only when
nothing that reaches an evaluated agent changed. A Task run records
`task.non_verifier_digest`, a hash of every Task file outside `tests/`, `solution/`,
`calibration/` and the asset roots, with `task.toml` read without its `[solution]` and
`[[calibration]]` tables; `validation/` is part of it, because the agent receives its
results, and so is `tests/` where the agent reads a copy of it. Reverification requires
this digest, the declared image and the asset observation to match the source episode's,
clean on both sides, and refuses a source whose rounds `tests/` validated once the Task has
changed at all. Anything else needs a fresh solver run.

The source must also be kept as the current verification needs: running for shared
verification, as a snapshot for snapshot verification, and either for separate verification;
a kept shared Sandbox serves neither of the others, since its disk holds what its verifier
changed. Orbit attaches the retained solver under the source RunLock's exact image identity
without building or resolving it again, prepares only a separate verifier image when
needed, removes previously staged verifier files, and runs the current `tests/` as the
episode would.
The Harness, setup and agent phases do not run again. The new episode copies the trajectory
of the retained work, up to [the scored round](trace.md#result-and-run-status) when the
last turn was interrupted. It records its own verification, result, execution trace and
RunLock, with the source's seed. Each episode follows the Run's path, on a cluster a
batch job of its own, as a [calibration](#calibration) case's does: only the agent step
differs.

`--episode-retries N` retries incomplete separate or snapshot reverification with a new
verifier each time. Shared reverification is a single attempt, since verification may
modify the source Sandbox; a clean retry needs a new `orbit run`.

## Continuation

`orbit run TASK --continue-from EPISODE_DIR` gives the Task's instruction to the agent of an
earlier episode whose solver was kept or snapshotted, in that Sandbox or one booted from the
snapshot, and in its native session, for follow-up turns on one workspace. The earlier
episode must have recorded a `continuation`; the run uses the same Harness at the same CLI
version and the same prepared solver image. A kept solver also needs the same resources,
role and desktop resolution, because a running Sandbox keeps them; one booted from a
snapshot takes the Task's and the Run's. A kept solver cannot be continued under snapshot
verification or with validation rounds, since saving it would stop it; its snapshot can. The
model, settings, instruction and verification may differ; the RunLock records this episode's
own and names the earlier one in `resumed_from`. After shared verification the agent goes on
from the state verification left.

`--message TEXT` tells the agent `TEXT` in place of the Task's instruction, so a follow-up
turn needs no Task of its own; `resumed_from` records it, and the Task's verification,
`instruction.md` included, stays as it is, since the message is the Run's, not the Task's.
`--message-file PATH` gives a file's text instead, since a command line holds no argument
over 128 KiB and other accounts on the machine may read it.

A kept solver is adopted, so this episode's retention decides its fate; a snapshot is left
as it was, so it can be continued any number of times, concurrently. Setup runs again, the
Harness is given this episode's Gateway session at the address the agent already knows, and
it resumes the native session with the instruction or the message. A continuation of a
kept solver is not retried, since its attempt already changed the solver.

`--restore-native-logs` continues an episode whose solver is gone, as when a kept Sandbox
stopped before it was saved. The episode begins a new solver of the same prepared image and
writes back, as the agent, the copies of the Harness's logs the earlier episode recorded,
which a Run keeps with `logging.native_logs = "debug"`; `resumed_from` records the retention
`native-logs` and omits the handle that identifies a kept solver or snapshot. Only the
native session carries over: every file the earlier agent wrote
elsewhere is lost, so a caller that needs them gives them back itself, as through the Task's
setup. A Harness whose logs hold only an export of its session, which it keeps in a
database, is refused. The new solver takes this Task's resources and verification mode, as
one booted from a snapshot does, and the episode is retried like any other.

## Calibration

`orbit calibrate` runs every [calibration case](task-authoring.md#calibration) of a Task
through this same protocol as the oracle, each a complete episode in fresh Sandboxes,
`solution` first and then the others in `task.toml`'s order. Each case is an episode of a
Run of the oracle and takes the path every Run's episode takes, on a cluster a batch job of
its own; only the agent step differs, so a case scores what an agent's episode that ends in
the same state would. Only `--concurrency`, never a run configuration's `concurrency`, runs
several at once, since a VM guest takes gigabytes. When the Task has `validation/`, or
`[agent].validation_rounds` above 0, each case also runs a validation check: the stage that
validates, once on the case's final state, in a verifier placed as a round's is, before
`tests/` scores the same saved state.

A case passes when its episode completes and meets its
[expectation](task-authoring.md#calibration), and its validation check, where it has one,
meets the expectation for that stage. Setup, image, resource, artifact, verifier, Judge,
timeout and infrastructure failures fail the case rather than becoming scores.
`calibration.json` records each case and whether each case and Task passed.
`episode_retries` applies to each case separately, and only each case's last result counts;
a completed result outside its expectation fails the case without a retry.

## Extension boundary

This is the only episode protocol. A Task that needs a different phase graph, several
cooperating solver sandboxes, or a human gate needs an engine change; it must not overload
fields in this contract.
