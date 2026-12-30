# Orbit

**Turn real-world work into rigorous, reproducible evaluations for AI agents.**

Orbit provides unified infrastructure for **agent evaluation, rollouts, and
recursive self-improvement (RSI)**. It powers **Agents’ Last Exam** and the
**OpenRSI Index**.

From reconstructing a 3D building from architectural drawings to deploying a
distributed application or discovering a better training algorithm, Orbit gives
researchers the building blocks to define complex tasks, run agents in realistic
computing environments, and verify what they accomplish.

[Quickstart](#quickstart) · [Documentation](docs/README.md) · [Roadmap](ROADMAP.md)

## Why Orbit?

Real-world work spans thousands of applications, specialized tools, operating
systems and computing environments. Building a rigorous evaluation for each
workflow can take as much infrastructure engineering as domain expertise.

Orbit brings that engineering into a shared framework. Domain experts define the
work and what counts as success. Agent developers bring their own agents.
Researchers run experiments on the infrastructure available to them.

**Capture the full complexity of real work.** Package instructions, software,
data, machine state and verification logic into a self-contained Task. Use real
applications on Linux, Windows and macOS, from desktop software to multi-node GPU
workloads. Combine executable tests, simulations and model-based judges to
evaluate outcomes that go beyond a single correct answer.

**Compare agents through a common experimental protocol.** Evaluate native
coding agents, computer-use models and custom policies on the same tasks. Vary
the model, tools, agent implementation or resource budget while keeping the
grading criteria fixed. Orbit can run a subset of Harbor Tasks directly and
records agent behavior in ATIF v2, giving the community a common format for
studying actions, observations, tool calls and subagents.

**Keep experiments consistent across infrastructure.** Orbit uses a common
execution protocol across containers and virtual machines. It checks each
machine against the Task’s requirements, enforces execution budgets and records
the hardware and limits each agent actually received. Run locally, pool machines
across your lab, or scale out to cloud and HPC clusters.

**Protect the integrity of the evaluation.** Isolation extends from the operating
system to model access, task data and grading. Control network access, protect
credentials and private tests, and grade submissions in a fresh environment.
Calibrate graders against known solutions and deliberate shortcuts before
trusting their scores.

**Run large experiments reliably.** Resume interrupted batches, recover from
transient failures, and let a single agent session span multiple scheduled jobs.
Orbit tracks task revisions, images, agent versions and execution settings so
that completed work can be safely reused and experimental changes remain visible.
Infrastructure and grading failures are recorded separately from agent performance.

**Build on every experiment.** Inspect the evidence behind a score, regrade
retained submissions, or branch an agent's session to investigate a different
approach. For RSI research, give agents repeated opportunities to improve their
work under controlled budgets and measure progress against held-out tests.
The same infrastructure supports one-off evaluations and large-scale rollout
collection.

Read the [researcher’s guide](docs/why-orbit.md) to follow an evaluation from
task design to the final score.

## Quickstart

On Linux x86-64, start with Git, [uv](https://docs.astral.sh/uv/) and
[just](https://just.systems/). The default for local containers is **rootless
Podman with gVisor**. Orbit can fetch both. Check the [Host requirements](docs/guides/setup.md#rootless-linux)
first, especially user namespaces and cgroup v2.

`new-task` creates a [self-contained example](packages/orbit-run/src/orbit/run/scaffold.py)
in `runs/hello` from Orbit's built-in template. No benchmark checkout or model key is needed.

```bash
git clone https://github.com/AgentsLastExam/orbit.git
cd orbit
just bootstrap
uv run orbit new-task runs/hello
uv run orbit run runs/hello --agent oracle --run-id first
uv run orbit run runs/hello --agent nop --run-id empty
```

Using [Docker with Orbit's gVisor](docs/guides/setup.md#managed-linux)? Append
`--set 'sandbox.providers=["docker:gvisor"]'` to each `orbit run` command.

Open `runs/hello/instruction.md`. The Task asks for a file containing `hello`.
The reference solution (`oracle`) writes it and earns **1**. The idle agent (`nop`)
does nothing and earns **0**. Both episodes complete. Repeat the first run command
unchanged and Orbit prints `skip` for the completed episode.

In the printed episode directory, read `result.json` for status and rewards,
`verification.json` for the check, and `lock.json` for what ran. Compare
`sandbox.network` and `verification.network` in the lock. This example blocks
direct internet access during the agent turn and allows it during grading.

Open `trajectory.jsonl` in both episodes. Each starts with the same instruction.
The oracle writes the file silently, so its trajectory ends there. The idle
agent adds a message saying it took no action.

Expect a `not reportable` warning because the example is uncommitted. Use a fetchable,
versioned Task and `--require-reportable` for a
[research run](docs/why-orbit.md#inspect-a-result).

## Run an agent

Choose a [Harness](packages/orbit-run/src/orbit/run/harnesses/README.md) and configure
its Host credentials using [environment variables](.env.example) or a
[subscription login](docs/guides/subscription-auth.md). This command uses a model.

```bash
uv run orbit run runs/hello --agent claude-code --model claude-sonnet-5
```

## Where to go next

| Goal | Start here |
|---|---|
| Bring a Harbor benchmark | [Check compatibility and try a migration](docs/why-orbit.md#coming-from-harbor) |
| Build a benchmark | [Task design](docs/specs/task-quality-standard.md) · [Task format](docs/specs/task-authoring.md) · [Verification API](packages/orbit-verify/README.md) |
| Analyze agent behavior | [Compare ATIF v2 trajectories](docs/why-orbit.md#compare-agent-behavior) · [Record formats](docs/specs/trace.md) |
| Run on your infrastructure | [Provider choices](docs/guides/setup.md) · [Fleet](docs/guides/fleet.md) · [Clusters](packages/orbit-run/src/orbit/run/providers/cluster/README.md) · [macOS](docs/guides/macos-orchard.md) |
| Develop Orbit | [Engine map](packages/orbit-run/README.md) · [Public contracts](packages/orbit-core/README.md) · [Development workflow](docs/guides/development.md) · [Agent instructions](AGENTS.md) |
