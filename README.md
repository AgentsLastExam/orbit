# Orbit

**Agent evaluation and rollout infrastructure for Agents’ Last Exam and the OpenRSI Index.**

From a terminal task to a desktop workflow or a multi-node GPU experiment, you define
the working conditions and [what counts as success](docs/why-orbit.md#one-experiment).
Orbit runs the agent, grades its work and records the evidence behind the score.

[Quickstart](#quickstart) · [Set up a machine](docs/guides/setup.md) · [Why Orbit](docs/why-orbit.md) · [Coming from Harbor](docs/why-orbit.md#coming-from-harbor) · [Documentation](docs/README.md) · [Roadmap](ROADMAP.md)

## What happened to the run?

An agent spends six hours training a model. It writes a checkpoint, then times out.
Did it solve the task? Did the machine fail? Should you spend another six hours?

Orbit keeps **how the attempt ended** separate from **what the submission earned**.
If the workspace is still usable, the verifier can score the checkpoint. The result
keeps the timeout and the score. If the machine disappears before grading, the missing
score stays missing. You decide how that affects the benchmark.

| What you need | What Orbit does |
|---|---|
| Recover a long run | [Reuse completed episodes](docs/specs/trace.md#result-and-run-status), retry eligible failures in fresh Sandboxes, or [move a live agent session](docs/specs/episode-protocol.md#moves) before a scheduled deadline. |
| Trust the grade | Keep model keys on the Host, control network access by phase, and [grade declared files in a separate Sandbox](docs/specs/security.md). |
| Study improvement | Give the agent [validation feedback](docs/specs/task-authoring.md#validation) under one time budget. Reserve hidden tests for the final submission. |
| Audit a comparison | Inspect the [RunLock and traces](docs/specs/trace.md) for the Task revision, image, actual allocation, model calls and grading evidence. |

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
`verification.json` for the check, and `lock.json` for what ran. Expect a
`not reportable` warning because the example is uncommitted. Use a fetchable,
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
