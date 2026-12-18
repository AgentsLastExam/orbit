# Why Orbit

**Could someone else tell whether the agent failed, the grader broke, or the machine
disappeared?** For a benchmark, the answer changes the leaderboard. For a research
agent, it changes which experiment to run next.

Orbit is the evaluation and rollout infrastructure for Agents’ Last Exam and the
OpenRSI Index. A Task specifies the working machine, the problem and the checks.
An **episode** is one attempt by one agent. A **Run** can contain many episodes.
A rollout is the recorded interaction that led to an outcome.

[Follow one experiment](#one-experiment) · [Handle interruptions](#when-work-stops) ·
[Trust the score](#who-can-change-the-grade) · [Audit the evidence](#inspect-a-result) ·
[Compare with Harbor](#coming-from-harbor)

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

## When work stops

A research run can lose a machine, reach a scheduler deadline or just need a better
grader. Each calls for a different action.

| Event | Action | What survives |
|---|---|---|
| The launcher stopped after 83 of 100 episodes completed | Repeat the same `orbit run` with the same `--run-id` and runs directory. | With matching inputs and reusable results, 83 count and 17 run. Interrupted work starts again. |
| The environment failed | Set `--episode-retries N` for eligible failures. The default is zero. | Fresh Sandboxes and sessions, same episode ID and seed. Replaced attempts remain under `attempts/`. A valid zero never buys an extra attempt. |
| The allocation has a known deadline | On a supported [move](specs/episode-protocol.md#moves), Orbit saves the solver and resumes the native session on another allocation. | Files, session and remaining agent time survive. Processes stop. A training program needs its own checkpoint. Sudden node loss gives no chance to save. |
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

The agent controls its workspace. Decide how much of that workspace the grader should trust.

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

Start with the [Quickstart](../README.md#quickstart). The idle agent shows what a real
zero looks like. From the checkout, inspect its episode with `jq`.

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
<summary>Same machine, same score, different memory budgets</summary>

We ran the Quickstart solution twice on one Linux x86-64 host with Orbit
`d9735e94`. We added a read of `/proc/meminfo` to the solution. Both runs
requested two CPUs and 8 GiB, used Orbit's gVisor and blocked agent network
access. The Task content digest matched. The prepared image digests differed.

| Observation | `docker:gvisor` | `podman:gvisor` |
|---|---|---|
| Solution reward | 1 | 1 |
| CPUs reported by `nproc` | 2 | 2 |
| Memory visible to the solution | 8.11 GiB | 963.88 GiB |
| Memory limit per Sandbox | Yes | No |

[Docker](../packages/orbit-run/src/orbit/run/providers/docker/README.md#docker-on-gvisor)
includes an allowance for gVisor. [Local Podman](../packages/orbit-run/src/orbit/run/providers/podman/README.md)
shared the Host's memory. The [allocation](../packages/orbit-core/src/orbit/core/sandbox.py)
records `memory_limited = false` in that case and omits the field when true.
This probe measured visible limits, without attempting to exhaust memory. An agent
that sizes a cache from available RAM could choose different strategies before
writing a single answer.

</details>

<details>
<summary>Trace a surprising score back to a particular action</summary>

Read `verification.json` for the check, `trajectory.json` for the conversation and
tools, `trace.transport.jsonl` for model traffic, and `trace.execution.jsonl` for
execution events. Use `result.json` to locate validation rounds and solver segments.
Keep raw logs and submitted artifacts private until reviewed for sensitive information.

[Record formats](specs/trace.md) · [Evidence tests](../tests/integration/test_episode_logging.py) ·
[Failure and grading tests](../tests/integration/test_episode_e2e.py)

</details>

## Coming from Harbor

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

Orbit reads a [subset of Harbor Tasks](specs/task-authoring.md#harbor-compatibility).
Multi-step Tasks, Compose sidecars and TPU selection need redesign. A successful parse
alone does not establish equivalent semantics. Orbit exports
[Harbor ATIF v1.8 trajectories](specs/trace.md#atif-trajectory), checked against a
[pinned schema](../tests/conformance/test_harbor_atif.py). This comparison makes no
performance or leaderboard-equivalence claim.
