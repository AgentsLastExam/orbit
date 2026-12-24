# Why Orbit

**What can an agent accomplish with the tools, time and computing power you give it?**

Start with a piece of work someone does on a computer. Fix a failing build. Reconcile
two spreadsheets. Find a training recipe that beats a baseline on the same GPUs.
Turn it into an **Orbit Task** by specifying the starting machine, what the agent
can access and how to measure success.

Orbit powers **Agents’ Last Exam** and the **OpenRSI Index**. For each attempt,
or **episode**, Orbit provisions an isolated Sandbox, runs the agent, checks its
work and cleans up. A **Run** groups episodes so you can repeat an experiment
across agents or machines and inspect the conditions behind each result.

| Research question | Where to start |
|---|---|
| Can I reuse a benchmark across agents and machines? | [Define one Task](#one-experiment) or [bring a Harbor Task](#coming-from-harbor). |
| Two agents earned the same score. What did each do? | [Query their ATIF v2 trajectories](#compare-agent-behavior). |
| Could a change in hardware explain a gain? | [Check the allocation and failure rate](#inspect-a-result). |
| Can the agent influence how its work is graded? | [Trace the controls from setup through scoring](#who-can-change-the-grade). |
| Does feedback help under a fixed compute budget? | [Repeat trials](#parallel-rollouts), [run across jobs](#one-experiment-across-jobs) and [handle interruptions](#when-work-stops). |

## One experiment

**Keep the hard decisions in the Task. Make the rules for success public.**
Suppose an agent must fit as many meetings as possible into a day without double-booking
anyone. Give it everyone's availability. If two calendars schedule the same number of
meetings and satisfy every constraint, both deserve the same score, even if neither
matches the reference calendar.

In Knossos, domain experts propose and review [Tasks](specs/task-quality-standard.md)
alongside evidence from Orbit runs. A reviewer can ask whether the grader would accept
that second calendar and check the answer against the exact Task revision.

1. **Check the grader first.** Use `orbit calibrate` to test both valid calendars,
   a schedule with a conflict and a malformed file against their expected scores.
2. **Give useful feedback.** Let `validation/` explain the first conflict. Orbit
   saves the submission, runs validation away from the state the agent will resume,
   and returns the feedback. The agent can edit its calendar under the same time budget.
3. **Keep the final test independent.** Use private checks in `tests/` to enforce
   the published rules. A separate verifier receives the calendar in a clean Sandbox.
   Reusing `tests/` for validation can reveal hidden cases through the score.
4. **Read the outcome.** A completed final turn can do worse than its previous draft.
   Orbit grades that final work. If a later turn is interrupted and Orbit restores an
   earlier submission, `scored_round` identifies what was actually graded.

**What stays consistent when you switch agents or machines?** Claude Code and Codex
use different tools and logs. Their [Harnesses](specs/autonomous-harness.md) follow
the same episode lifecycle and turn native logs and failures into comparable records.
Each [Provider](specs/sandbox-image.md#provider-selection) must enforce the requested
network policy or refuse the Task. The same grader can use
[`orbit-verify`](../packages/orbit-verify/README.md) to check either calendar and
explain exactly where it lost points.

<details>
<summary>How to implement the feedback loop</summary>

Declare the number of rounds in `[agent].validation_rounds`. Two rounds allow up to
three agent turns. Time spent grading and booting between turns is excluded from the
agent budget. The agent's files survive, running processes stop, and validation changes
stay out of the next turn. A Harness with native session resume and a Provider with
sufficient snapshot support are required.

Read the [Task format](specs/task-authoring.md#validation), [calibration protocol](specs/episode-protocol.md#calibration)
and [validation tests](../tests/integration/test_validation_rounds.py).

</details>

## Compare agent behavior

Suppose Claude Code and Codex submit equally good calendars. Did both run a
conflict check before submitting? Orbit writes `trajectory.jsonl` in the
[Agent Trajectory Interchange Format (ATIF) v2](specs/trace.md#atif-trajectory)
for both. It pairs each tool call with its recorded output and gives recognized
actions a common type. Claude Code's `Bash` and Codex's `exec_command` both become
`shell_command` while keeping their original names and arguments.

Run this query from the directory containing `runs/`. It prints the file,
trajectory, step, native tool and command for each recorded shell call,
including calls by subagents.

```bash
jq -r '
  select(.type == "step")
  | .trajectory_id as $id
  | .step as $step
  | $step.actions[]?
  | select(.canonical.type == "shell_command")
  | [input_filename, $id, $step.step_id, .name, .canonical.shell_command.command]
  | @tsv
' runs/*/*/trajectory.jsonl
```

A row tells you which command the agent requested. Inspect the action's
`output` to see whether the check reported a conflict. If the log lacks a
result, Orbit leaves it missing. A child
trajectory identifies the action that launched it. An unfamiliar tool keeps
its native evidence even when it has no common type.

For [computer use](../packages/orbit-run/src/orbit/run/harnesses/computer_use/README.md#decision-context),
follow an action to the screenshot the agent received. A desktop policy and a
CLI using Orbit's desktop tools share the `orbit:desktop` action vocabulary.
A batch can return a single image after several actions. The trajectory points
to the image in the episode's `blobs/` directory, so keep the two together.

## Parallel rollouts

Use `--episodes` to choose how many times to run each Task and `--concurrency`
to limit how many episodes run at once. The same controls work on a single
machine and on a [cluster](../packages/orbit-run/src/orbit/run/providers/cluster/README.md).
Each episode gets its own Sandbox and result. For a mix of machines on a
private network, [Fleet](guides/fleet.md) can place each Sandbox on a compatible
machine, taking available capacity and cached images into account.

## One experiment across jobs

**Recursive self-improvement (RSI).** Give an agent three days on two GPU
nodes to beat a baseline training recipe. The best recipe may be unknown,
but each candidate can be measured. After each submission, Orbit can run
[validation](specs/task-authoring.md#validation) in a separate Sandbox and
return the score and feedback to the same agent session. The agent revises
its code under the original budget. Use a held-out dataset for final grading
to see whether the gains carry over.

What happens if the cluster grants just twelve hours at a time?

**One episode can span many jobs.** Before the deadline, Orbit saves the files
and session history. In the next job it [resumes the agent's native session](specs/episode-protocol.md#moves)
with the remaining budget. This requires a Harness that can resume. Processes
stop, so the training code must write checkpoints. Queue time between jobs
doesn't count against the agent's budget. The experiment stays one sample.

On [Slurm](../packages/orbit-run/src/orbit/run/providers/cluster/README.md#slurm-nodes),
the agent can use several nodes with a shared directory and a private network.
Orbit applies the Task's egress policy on each node. The site controls isolation
on the InfiniBand fabric.
[Kubernetes](../packages/orbit-run/src/orbit/run/providers/cluster/README.md#kubernetes)
currently runs each job in one Pod on one node.

On both systems the Harness and model Gateway run inside the job, so each agent
action avoids a round trip to the submission host. Validation can reuse local
snapshots without uploading the workspace or queuing another job. The tradeoff
is that the job holds enough resources for its largest stage throughout.

## When work stops

A research run can lose a machine, reach a scheduler deadline or just need a better
grader. Each calls for a different action.

| Event | Action | What survives |
|---|---|---|
| The launcher stopped after 83 of 100 episodes completed | Repeat the same `orbit run` with the same `--run-id` and runs directory. | With matching inputs and reusable results, 83 count and 17 run. Interrupted work starts again. |
| The environment failed | Set `--episode-retries N` for eligible failures. The default is zero. | Fresh Sandboxes and sessions, same episode ID and seed. Replaced attempts remain under `attempts/`. A valid zero never buys an extra attempt. |
| A node disappears without warning | Check the failed attempt and the retry policy. | A [hand-off](#one-experiment-across-jobs) needs advance warning. Orbit loses any work since the last durable save. |
| A researcher wants a follow-up | Use [`--continue-from`](specs/episode-protocol.md#continuation) with a retained solver or snapshot and compatible Harness. | A new episode links to the earlier one. Restoring native logs alone recovers conversation state only. |
| A grader needs correction | [Reverify](specs/episode-protocol.md#reverification) compatible retained submissions. | Orbit checks whether agent-visible inputs changed before reusing the work. A changed prompt or changed validation requires a new attempt. |

<details>
<summary>Which results count toward a resumed sample?</summary>

Orbit matches completed work by Task, assets, image, agent and effective experiment
settings. Increasing the requested sample count or changing concurrency can reuse
completed work. Dirty assets disable reuse. Keep the engine revision fixed for a
comparison and use a fresh run ID for an independent replicate.

A timeout can have a reward. It remains a timeout and receives no automatic retry in
that episode. Reopening a Run reuses completed rows only. Predeclare how to handle
these outcomes before collecting a sample. Retain failed attempts for the audit.

[Ledger](../packages/orbit-run/src/orbit/run/ledger.py) ·
[Retry tests](../tests/unit/test_episode_retries.py) ·
[Move tests](../tests/unit/test_solver_moves.py) ·
[End-to-end resume tests](../tests/integration/test_provenance_and_resume.py)

</details>

## Who can change the grade?

[Verina's study of nine agent sandboxes](https://blog.verina.io/agent-sandbox-layers/)
attributed 170 of 198 findings to policy, enforcement and trusted services.
In an evaluation, a model gateway can reach the internet and a grader can read
private tests. Each needs rules for what it can do on the agent's behalf.

- **Before the agent starts**, the Provider checks that it can enforce the
  requested network policy. Orbit keeps private tests and reference answers
  out of the working environment. Task authors can explicitly share a read-only
  copy of the validation material.
- **During the attempt**, the Provider enforces network access outside the
  agent's account. The Gateway holds model credentials, enforces the selected
  model and records requests, including refusals.
- **At submission**, Orbit records the trajectory before grading. With separate
  verification, Orbit passes only the declared artifacts to a fresh Sandbox.
  A Judge can change files while testing them. Those changes never replace
  the artifacts Orbit collected from the agent.

**How much of the agent's workspace should the grader trust?** Choose the
verification mode that fits the submission.

| Verification mode | Good fit | Exposure |
|---|---|---|
| **Separate** | A calendar, patch or model artifact | A fresh environment receives declared artifacts. Treat them as untrusted data, especially executable formats. |
| **Snapshot** | A large project with many modified files | Processes stop, but the agent can have changed programs on disk. |
| **Shared** | A live service that must answer requests | Agent processes can keep running while the verifier runs, including under its network policy. |

For a file submission, prefer a separate verifier, a narrow artifact list and explicit
network policies for the agent **and** verifier. The agent defaults to no network.
The verifier defaults to open. Setup and Harness installation can use the network.
Orbit routes model calls through a Host Gateway with episode credentials. Task authors
still control what they put in images, environment variables and feedback.

**Can an offline agent still search the web through its model?**
A hosted search runs on the model provider's network. Orbit checks requests in
[each supported format](../packages/orbit-run/src/orbit/run/gateway/README.md#provider-side-network-tools).
Unless the agent's network is `open`, the Gateway refuses recognized provider-side
network tools and records the refusal. [Gateway tests](../tests/unit/test_gateway_web_tools.py)
check that refused requests never reach the upstream service. Operators still
need to account for models with built-in search, newly introduced tools and
what the model service receives in prompts. Judges have separate permissions.

<details>
<summary>What is the security claim?</summary>

Orbit protects the integrity of the measurement. The Provider enforces the agent's
network policy outside the agent's account. Standard model credentials stay with the
Gateway. The verifier and reference solution are staged outside the evaluated phase,
except for the explicitly visible validation material.

Review build scripts before granting secrets. A malicious build can copy them. A
shared kernel, hardware side channels, compromised images and competing workloads
remain material. [gVisor's security model](https://gvisor.dev/docs/architecture_guide/security/)
describes its extra kernel boundary. The actual configuration and deployment still matter.

[Orbit threat model](specs/security.md) ·
[Gateway isolation tests](../tests/integration/test_gateway_isolation.py) ·
[Verifier network tests](../tests/integration/test_verifier_network.py)

</details>

## Inspect a result

**How the attempt ended and what it earned are separate facts.** An agent that
times out after saving a model can still earn credit if the grader can read the
checkpoint. If the machine disappears before grading, the score stays missing.
In the [Quickstart](../README.md#quickstart), inspect the idle agent's actual zero.

```bash
jq '{status, rewards, failure, verification_skipped, scored_round}' runs/empty/*/result.json
jq '{framework, task, image: .image.prepared_identity, actual: .resources.effective, verification}' runs/empty/*/lock.json
```

| Observation | Interpretation |
|---|---|
| `completed`, reward 0 | The grader ran and gave no credit. |
| `timeout`, reward present | The agent ran out of time and the grader could still measure its work. |
| `task_error`, missing rewards | Inspect setup or grading. A broken grader provides no evidence of a wrong answer. |
| `env_error`, missing rewards | Investigate infrastructure. Report the missing observation. |
| `verification_skipped` | The run deliberately produced no grade. |

For a paper, use versioned, retrievable Tasks, clean assets and a stamped engine build.
Pass `--require-reportable` to fail the command when required provenance is missing.
Compare the **observed** device, runtime, network, limits and image across machines.
An allocation that records `memory_limited = false` is a different experimental
condition from a per-Sandbox memory cap. A complete record helps audit a result.
It cannot make a model endpoint deterministic.

<details>
<summary>Why the same score can hide different experiments</summary>

In [Anthropic's Terminal-Bench 2.0 study](https://www.anthropic.com/research/infrastructure-noise),
scores differed by six percentage points across six resource settings with the
model, Harness and Tasks fixed. Extra headroom first reduced infrastructure
failures. With more room, agents could also use strategies that previously failed.
A resource request, a guaranteed allocation and a hard limit answer different
questions. Report the limits and failure rates alongside the score.

We checked a narrower question in Orbit. On one Linux machine, we added a read of
`/proc/meminfo` to the Quickstart solution. The same Task requested two CPUs and
8 GiB on both runs and earned 1 both times. Local Podman used to show the Host's
503.86 GiB. With a private scope it showed 8.11 GiB in that experiment.
Orbit now sets the [whole scope](../packages/orbit-run/src/orbit/run/providers/podman/README.md)
to the requested 8 GiB, including gVisor.

We also [applied memory pressure](../tests/conformance/test_provider_podman.py).
A process trying to allocate 1.5 GiB in a 1 GiB Sandbox was killed. Both that
Sandbox and its 2 GiB neighbor remained responsive. Only the first recorded an
out-of-memory kill. This checks enforcement. Measuring the effect on an agent's
score requires repeated trials.

</details>

<details>
<summary>Trace a surprising score back to a particular action</summary>

Read `verification.json` for the check, `trajectory.jsonl` for the conversation and
tools, `trace.transport.jsonl` for model traffic, and `trace.execution.jsonl` for
execution events. Use `result.json` to locate validation rounds and solver segments.
Keep raw logs and submitted artifacts private until reviewed for sensitive information.

[Record formats](specs/trace.md) · [Evidence tests](../tests/integration/test_episode_logging.py) ·
[Failure and grading tests](../tests/integration/test_episode_e2e.py)

</details>

## Coming from Harbor

**Task compatibility.** Orbit reads a [subset of Harbor Tasks](specs/task-authoring.md#harbor-compatibility)
directly, including `task.toml`, Docker image references, health checks and
[`reward.txt` scores](../tests/integration/test_harbor_fields.py). Multi-step Tasks,
Compose sidecars and TPU selection need redesign. Check defaults such as time
limits and network access before comparing scores.

**Trajectory compatibility.** Orbit writes [ATIF v2.0](#compare-agent-behavior)
directly. The [compatibility test](../tests/conformance/test_harbor_atif.py) reads
the same episode with the official SDK and the Task verifier, including tools,
images, audio and a subagent.

Keep [Harbor](https://github.com/harbor-framework/harbor/tree/b8879c5f53d6e50c594dfed252541cb615213876)
when you need the official Terminal-Bench 2.0 harness, its dataset registry, or an
existing adapter that already meets your requirements. Harbor supports
[job resume and retries](https://github.com/harbor-framework/harbor/blob/b8879c5f53d6e50c594dfed252541cb615213876/src/harbor/job.py#L298-L426),
[separate verification and network policies](https://github.com/harbor-framework/harbor/blob/b8879c5f53d6e50c594dfed252541cb615213876/src/harbor/trial/trial.py#L262-L359).
This comparison is scoped to the linked source revision.

**Pilot Orbit when the experiment depends on several guarantees together.** For example,
you want a session to span Slurm allocations, validation to run against saved work,
final grading in a separate Sandbox, and enough evidence to explain a partial score.
Try a single representative Task before moving a suite.

| Trial | What to compare in both systems |
|---|---|
| Port one Task | Keep the original. Run `uv run orbit lint TASK` on a copy. Check identity, user, image startup, network, resource limits, artifacts and verifier entry point. |
| Check scoring | Run a reference answer, an empty answer and a plausible wrong answer. Compare raw checks and rewards. Explain every difference. |
| Interrupt a batch | Record which attempts are reused, which are retried and what evidence is left after a failure. Measure wasted compute. |
| Decide | Compare engineering changes, compute cost, time to a verified result and the evidence needed to audit it. Keep the existing runner where the migration buys little. |
