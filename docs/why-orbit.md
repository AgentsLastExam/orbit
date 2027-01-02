# Why Orbit

**Would the same solution earn the same score on another machine?**

An agent can type the right totals into a spreadsheet or repair the
formulas. Both files look right until someone adds a row. A training script
can beat a baseline simply because one machine let it use twice the memory.
A credible score needs both a test of the intended outcome and evidence
that the agent worked within the rules.

Orbit puts the starting machine, allowed resources, instructions and grading
rules in a [Task](specs/task-authoring.md). Each attempt is an *episode*.
A *Run* groups episodes so you can compare agents, repeat a measurement or
investigate a failure.

| What you want to do | Where to start |
|---|---|
| Run an agent in a real application | [Choose a container or VM](#choose-the-machine-the-work-requires) |
| Enforce the same rules across machines | [Set resource and access limits](#make-the-task-rules-enforceable) and [protect the grader](#who-can-change-the-grade) |
| Measure the effect of feedback | [Design a controlled experiment](#one-experiment) and [compare trajectories](#compare-agent-behavior) |
| Scale up a batch or run past a job deadline | [Run parallel rollouts](#parallel-rollouts) or [continue one episode across jobs](#one-experiment-across-jobs) |
| Investigate a score or reuse prior work | [Inspect the result](#inspect-a-result), [resume a batch or regrade a submission](#when-work-stops) |
| Bring a Harbor benchmark | [Compare Orbit and Harbor](#why-choose-orbit-over-harbor) and [check Task compatibility](guides/harbor.md) |

## Choose the machine the work requires

**For a desktop Task**, start from a VM image with the application installed.
For example, give an agent a workbook in a [Windows VM](guides/windows-task-images.md).
Let it work through the desktop, then give a separate verifier the saved
workbook. Have the verifier add a row, recalculate and check the new total.
The Task rewards a working formula even if the agent used a different sequence
of clicks from the author.

Orbit can boot full Linux and Windows VMs with [QEMU](../packages/orbit-run/src/orbit/run/providers/qemu/README.md)
and [macOS VMs on Apple silicon](guides/macos-orchard.md). For computer use,
you can [inspect the screen the agent saw](#compare-agent-behavior) alongside
the action it took.

**For a Linux container Task**, use [Orbit's gVisor runtime](../images/runtimes/gvisor/README.md)
on Docker or rootless Podman. An agent can train on an NVIDIA GPU or, when
the Task requests nested containers, build and test a service with its own
Docker daemon. Orbit can save changes to the filesystem between turns.
Running processes stop when Orbit takes the snapshot.

## Make the Task rules enforceable

Suppose a Task allows 8 GiB of memory and no direct internet access. An agent
that can use the rest of a large server or fetch an answer online has a
different problem to solve. Put those constraints in the [Task specification](specs/task-authoring.md#resources-and-network)
so the runtime can enforce them outside the agent's account.

- **Compute.** On local Docker and Podman with gVisor, the 8 GiB includes
  gVisor itself. On Slurm, the limit applies to a job step. On Kubernetes,
  it applies to the Worker container. Orbit's controller runs outside that
  budget on both schedulers.
- **Access.** The Provider must enforce the requested network policy or
  refuse the Task. The model Gateway keeps credentials outside the agent's
  workspace. A [separate verifier](#who-can-change-the-grade) can check
  submitted files against private cases on a clean machine.
- **Evidence.** Compare `resources.requested` and `resources.effective` in
  `lock.json`. For example, a PBS or LSF site may limit memory for the whole
  job only. Orbit records `memory_limited = false` when the Sandbox lacks its
  own cap. Exclude those runs from a strict 8 GiB comparison or report them
  separately.

Try this after the [Quickstart](../README.md#quickstart). The default local
run requests 8192 MiB and reports 8192 MiB. Both network modes are `block`.

```bash
jq '{requested_mb: .resources.requested.memory_mb,
     effective_mb: .resources.effective.memory_mb,
     agent: .sandbox.network.mode, verifier: .verification.network.mode}' runs/first/*/lock.json
```

[Compare enforcement across clusters](../packages/orbit-run/src/orbit/run/providers/cluster/README.md#cluster-comparison) ·
[Inspect a result](#inspect-a-result)

## One experiment

**Does validation feedback help an agent improve a training algorithm?**

For a recursive self-improvement (RSI) experiment, give the same agent a
baseline training script, one GPU and a fixed time budget. Run one group
without feedback and a second with two validation rounds. Keep the image,
model, GPU type and final tests fixed. Repeat each condition to measure how
much results vary.

1. **Calibrate the grader.** Use `orbit calibrate` with the baseline, a known
   improvement and a broken script. Check that each earns the expected
   score before running agents.
2. **Return useful feedback.** After each draft, Orbit saves the submission.
   A separate verifier runs `validation/` and returns feedback to the same
   agent session. Its file changes stay out of the agent's next turn.
3. **Measure generalization.** Grade the final submission with `tests/` on
   held-out data. The agent's last draft can score worse than its best
   validation result. A later turn interrupted by a timeout can leave the
   previous submission as the one graded. Check `scored_round` alongside
   the final status.
4. **Report the cost of feedback.** Both groups get the same agent time.
   Validation can spend additional GPU time. Include that cost when comparing
   total compute.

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

Suppose two agents achieve the same held-out score. Did both run the
baseline before editing the training script? Orbit writes `trajectory.jsonl` in the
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
`output` to see whether the baseline finished. If the log lacks a
result, Orbit leaves it missing. A child trajectory identifies the
action that launched it. Tools without a common type keep their native
names, arguments and outputs.

For [computer use](../packages/orbit-run/src/orbit/run/harnesses/computer_use/README.md#decision-context),
follow an action to the screenshot the agent received. A desktop policy and a
CLI using Orbit's desktop tools share the `orbit:desktop` action vocabulary.
A batch can return a single image after several actions. The trajectory points
to the image in the episode's `blobs/` directory, so keep the two together.

## Parallel rollouts

Use `--episodes 20 --concurrency 4` to request 20 attempts per Task with
up to four episodes running at once. Start locally, pool machines with
[Fleet](guides/fleet.md) or select a [cluster](../packages/orbit-run/src/orbit/run/providers/cluster/README.md)
in the Run configuration. The Task and grader stay the same.

On a cluster, one builder can prepare independent images in parallel and
reuse layers. Later Runs can use cached archives. Before a GPU agent starts,
Orbit runs a small CUDA kernel on each assigned GPU. The agent Harness and
model Gateway run inside the job, so each action avoids a round trip to the
submission host.

- **Slurm** can choose among compatible partitions in one submission. A
  [multi-node Task](../packages/orbit-run/src/orbit/run/providers/cluster/README.md#slurm-nodes)
  gets a shared directory and a private network. The site controls isolation
  on the InfiniBand fabric.
- **Kubernetes** can schedule a Job or a bare Pod. Sequential stages with
  matching resources can reuse the Worker. If the next stage needs a different
  CPU, memory or GPU allocation, Orbit transfers the saved work to a new Pod.

## One experiment across jobs

**A 72-hour agent budget can span a series of 12-hour jobs.** The whole
session counts as one attempt. Shortly before each scheduled deadline,
Orbit saves the agent's files and session history.
The next job [resumes the native session](specs/episode-protocol.md#moves)
with the remaining budget. A hand-off consumes no validation round. Queue
time does not count against agent time. Use a Harness that can resume and
have training code write its own checkpoints. GPU memory and processes
do not survive the move.

**Unexpected preemption is different.** On single-node Slurm and Kubernetes,
[recovery](../packages/orbit-run/src/orbit/run/providers/cluster/README.md#recovering-a-submission)
is on by default. Keep the submitter running and allow space for saved
submissions on shared storage. If the scheduler confirms preemption during
validation, Orbit can rerun the verifier on the saved submission. If feedback
was already saved, the next turn can start from it. Work since the last save
can be lost. Completed rounds and time already spent still count.

## When work stops

A research run can lose a machine, reach a scheduler deadline or just need a better
grader. Each calls for a different action.

| Event | Action | What survives |
|---|---|---|
| The launcher stopped after 83 of 100 episodes completed | Repeat the same `orbit run` with the same `--run-id` and runs directory. | With matching inputs and reusable results, 83 count and 17 run. Interrupted work starts again. |
| The environment failed | Set `--episode-retries N` for eligible failures. The default is zero. | Fresh Sandboxes and sessions, same episode ID and seed. Replaced attempts remain under `attempts/`. A valid zero never buys an extra attempt. |
| A worker disappears | Check the scheduler reason and the last saved submission. | [Confirmed preemption or Slurm node failure](#one-experiment-across-jobs) can preserve the episode. Unexplained loss follows the ordinary failure policy. |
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
| **Separate** | A workbook, patch or model artifact | A fresh environment receives declared artifacts. Treat them as untrusted data, especially executable formats. |
| **Snapshot** | A large project with many modified files | Processes stop, but the agent can have changed programs on disk. |
| **Shared** | A live service that must answer requests | Agent processes can keep running while the verifier runs, including under its network policy. |

For a file submission, prefer a separate verifier, a narrow artifact list and explicit
network policies for the agent **and** verifier. The agent defaults to no network.
The verifier inherits the agent's policy unless configured separately.
Setup and Harness installation can use the network.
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
checkpoint. If grading never runs, the score stays missing.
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

## Why choose Orbit over Harbor?

**Choose Orbit if you need a full desktop on your own hardware, a GPU
experiment that outlives a cluster job, or evidence that two machines
enforced the same budget.** You can bring an existing benchmark and
check those conditions on one Task before moving the suite.

| Decision | Harbor | Orbit |
|---|---|---|
| Where will the agent work? | [Local runtimes and hosted sandboxes](https://docs.harborframework.com/sandboxes/pre-integrated-sandboxes), including Docker, Podman and Windows options. | Run Linux containers with [gVisor](../images/runtimes/gvisor/README.md) or boot full Linux, Windows and macOS VMs on your own machines. |
| How will the lab scale out? | [Built-in integrations](https://github.com/harbor-framework/harbor/blob/47efc985451cfd9f2a8708ad6162c3f999cecc41/docs-mintlify/sandboxes/pre-integrated-sandboxes.mdx#L97-L139) include hosted services and Kubernetes options such as GKE. | Fleet pools your machines. Orbit submits directly to Slurm, Kubernetes, PBS and LSF, including multi-node Slurm allocations. |
| How do I check the compute budget? | Harbor distinguishes [CPU and memory requests from limits](https://github.com/harbor-framework/harbor/blob/47efc985451cfd9f2a8708ad6162c3f999cecc41/docs-mintlify/sandboxes/pre-integrated-sandboxes.mdx#L212-L223) and checks declared capabilities before launch. | Compare requested and effective resources in each [RunLock](#inspect-a-result), including whether the Sandbox had an independent memory cap. |
| What carries over between steps? | [Multi-step Tasks](https://docs.harborframework.com/tasks/multi-step) keep the workspace and can resume a compatible agent between steps. | The same agent can revise a saved submission after isolated validation. Even a single turn can span scheduled jobs under one time budget. |

**What happens if the scheduler interrupts grading?** An agent spends 11 hours
improving a training script. The scheduler reclaims the GPU just as the
grader starts. Giving the agent another 11 hours changes the experiment.
Recording a zero charges the agent for a scheduling decision.

On single-node Slurm and Kubernetes, Orbit can [recover a saved submission](#one-experiment-across-jobs)
after confirmed preemption and restart grading without giving the agent
another turn. In a [Kubernetes CPU test](https://github.com/AgentsLastExam/orbit/pull/364),
the scheduler preempted the first Pod during verification and the second
during startup. The third finished grading the original submission with
ordinary episode retries disabled. **Three Pods, one episode, one score.**

**Bring an existing benchmark.** Orbit runs a [subset of single-step Linux
Harbor Tasks](guides/harbor.md) in place and writes [ATIF v2 trajectories](#compare-agent-behavior)
readable by the [official SDK](../tests/conformance/test_harbor_atif.py).
Check a reference solution, an empty submission and a plausible wrong answer
in both runners. Align time limits and network defaults before comparing
scores. Multi-step Harbor Tasks, Compose sidecars and TPU selection
require redesign. Use Harbor when the benchmark requires its official runner.
