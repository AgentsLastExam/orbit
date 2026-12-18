# Orbit

**Give agents real work. Verify what they achieve.**

Orbit is the agent evaluation and rollout infrastructure for **Agents’ Last Exam**
and the **OpenRSI Index**.

Ask an agent to repair a spreadsheet or find a better way to train a model.
An Orbit Task describes the computer the agent starts with, what it may access and
[how to measure success](docs/why-orbit.md#one-experiment). Orbit prepares the
Sandbox, runs the agent, checks its work and releases the resources.

[Quickstart](#quickstart) · [Set up a machine](docs/guides/setup.md) · [Researcher's guide](docs/why-orbit.md) · [Documentation](docs/README.md) · [Roadmap](ROADMAP.md)

## Why Orbit?

**Compare agents on equal terms.** Run a Linux, Windows or macOS Task with
different [agent harnesses](packages/orbit-run/src/orbit/run/harnesses/README.md).
Each result [records](docs/why-orbit.md#inspect-a-result) the image, actual
resources, model calls and grading evidence so you can see what changed.

**Protect the evaluation.** Orbit enforces [network access](docs/specs/security.md)
outside the agent's control and keeps model keys on the Host. Test your grader
against known answers, then [grade submitted files in a clean Sandbox](docs/why-orbit.md#who-can-change-the-grade).

**Run many trials in parallel or one experiment for days.** Run batches on one
machine, Slurm or Kubernetes. On Slurm, a single agent can use multiple GPU nodes.
[Resume interrupted batches](docs/why-orbit.md#when-work-stops) or carry a compatible
agent session [across scheduled job deadlines](docs/why-orbit.md#one-experiment-across-jobs).

**Study recursive self-improvement (RSI).** How much faster can an agent make a
GPU kernel without changing its output? Use [validation rounds](docs/specs/episode-protocol.md#validation-rounds)
to give it timing and correctness feedback as it revises its code under one time
budget. Reserve unseen inputs for the final test.

**Coming from Harbor?** [Check Task compatibility](docs/why-orbit.md#coming-from-harbor)
to see which images and tests you can reuse. Orbit also exports Harbor ATIF trajectories.

## Quickstart

On Linux x86-64 with Git, [uv](https://docs.astral.sh/uv/), [just](https://just.systems/)
and Docker Engine with Buildx and [Orbit's gVisor build](images/runtimes/gvisor/README.md#install-on-a-host),
run the following from a fresh checkout. No model key is needed.
**New machine or coding agent?** Start with the [setup guide](docs/guides/setup.md)
for installation, rootless Podman, clusters and alternatives.

```bash
git clone https://github.com/AgentsLastExam/orbit.git
cd orbit
just bootstrap
uv run orbit new-task runs/hello
provider=docker:gvisor
uv run orbit run runs/hello --agent oracle --run-id first --set "sandbox.providers=[\"$provider\"]"
uv run orbit run runs/hello --agent nop --run-id empty --set "sandbox.providers=[\"$provider\"]"
```

Open `runs/hello/instruction.md`. The Task asks for a file containing `hello`.
The reference solution (`oracle`) writes it and earns **1**. The idle agent (`nop`)
does nothing and earns **0**. Both episodes complete. Repeat the first run command
unchanged and Orbit prints `skip` for the completed episode.

In the printed episode directory, read `result.json` for status and rewards,
`verification.json` for the check, and `lock.json` for what ran. Compare
`sandbox.network` and `verification.network` in the lock. This example blocks
direct internet access during the agent turn and allows it during grading.

Expect a `not reportable` warning because the example is uncommitted. Use a fetchable,
versioned Task and `--require-reportable` for a
[research run](docs/why-orbit.md#inspect-a-result).

## Run an agent

Choose a [Harness](packages/orbit-run/src/orbit/run/harnesses/README.md) and configure
its Host credentials using [environment variables](.env.example) or a
[subscription login](docs/guides/subscription-auth.md). This command uses a model.

```bash
uv run orbit run runs/hello --agent claude-code --model claude-sonnet-5 \
  --set "sandbox.providers=[\"$provider\"]"
```

## Where to go next

| Goal | Start here |
|---|---|
| Decide whether to adopt Orbit | [A researcher's guide, including Harbor tradeoffs and a migration trial](docs/why-orbit.md) |
| Build a benchmark | [Task design](docs/specs/task-quality-standard.md) · [Task format](docs/specs/task-authoring.md) · [Verification API](packages/orbit-verify/README.md) |
| Run on your infrastructure | [Provider choices](docs/guides/setup.md) · [Fleet](docs/guides/fleet.md) · [Clusters](packages/orbit-run/src/orbit/run/providers/cluster/README.md) · [macOS](docs/guides/macos-orchard.md) |
| Develop Orbit | [Engine map](packages/orbit-run/README.md) · [Public contracts](packages/orbit-core/README.md) · [Development workflow](docs/guides/development.md) · [Agent instructions](AGENTS.md) |
