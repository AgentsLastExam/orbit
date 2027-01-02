# Orbit

**Five minutes on your desktop. Five days on your GPU cluster.**<br>
**One framework to evaluate and improve agents.**

Use Orbit to benchmark agents on real tasks, collect rollouts at scale and
study recursive self-improvement (RSI) on your own hardware.

Define the software, data, resource limits and grading rules once in a Task.
Run it on any compatible machine in an isolated Linux container or a full
Linux, Windows or macOS virtual machine. Orbit records the conditions behind
each score.

Orbit powers **Agents’ Last Exam** and the **OpenRSI Index**.

[Quickstart](#quickstart) · [Why Orbit?](docs/why-orbit.md) · [Documentation](docs/README.md) · [Roadmap](ROADMAP.md)

## Why Orbit?

- **Evaluate agents in the applications people use.** Have a computer-use
  agent repair a spreadsheet on Windows or edit a video on macOS. Give a
  coding agent a Linux service to deploy. Check the resulting files,
  application state or live service with tests, simulations or model judges.
- **Make scores comparable across machines.** Define compute limits and
  network access in the Task. Orbit [applies those controls](docs/why-orbit.md#make-the-task-rules-enforceable)
  outside the agent's account and keeps model credentials and private tests
  out of its workspace. Calibrate the grader against shortcuts and check
  the effective limits before attributing a score difference to the model.
- **Run more rollouts on the same hardware.** Pool idle machines with
  Fleet or let your scheduler choose among eligible nodes. Build images in
  parallel, reuse cached layers and [resume interrupted batches](docs/why-orbit.md#when-work-stops)
  without repeating completed work when inputs match.
- **Measure the effect of feedback.** Let an agent refine a training
  algorithm over [multiple rounds](docs/why-orbit.md#one-experiment) under
  one time budget. Grade its final submission on held-out data, even when
  the session [spans multiple jobs](docs/why-orbit.md#one-experiment-across-jobs).
- **Inspect and reuse every experiment.** Trace a score back to the agent's
  tool calls, screenshots and subagents in its [ATIF v2 trajectory](docs/why-orbit.md#compare-agent-behavior).
  [Regrade a retained submission](docs/specs/episode-protocol.md#reverification)
  after fixing a grader, or [branch a saved session](docs/specs/episode-protocol.md#continuation)
  to try another approach.

## Run on your own infrastructure

| Where you run | What Orbit provides |
|---|---|
| [Linux containers](docs/guides/setup.md) | Orbit's [gVisor runtime](images/runtimes/gvisor/README.md) isolates workloads on Docker or rootless Podman. It supports NVIDIA GPUs, Docker-in-Docker and limits on CPU, memory and writable storage. |
| [Linux and Windows VMs](packages/orbit-run/src/orbit/run/providers/qemu/README.md) | Boot a complete operating system from a prepared disk, run desktop applications and capture the screen as the agent works. |
| [macOS VMs](docs/guides/macos-orchard.md) | Start each attempt from a fresh clone on Apple silicon with the Task's applications and desktop settings. |
| [Fleet](docs/guides/fleet.md) | Pool machines across a lab and place work using available capacity and cached images. |
| [Slurm, Kubernetes, PBS and LSF](packages/orbit-run/src/orbit/run/providers/cluster/README.md) | Submit through the scheduler, build images in parallel and reuse them across runs. Slurm also supports multi-node GPU Tasks. |

[All Providers](packages/orbit-run/src/orbit/run/providers/README.md) ·
[Why choose Orbit over Harbor?](docs/why-orbit.md#why-choose-orbit-over-harbor)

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
`sandbox.network` and `verification.network` in the lock. Here the verifier inherits
the agent's network policy. Both phases block direct internet access.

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
| Bring a Harbor benchmark | [Check compatibility and run a Harbor Task](docs/guides/harbor.md) |
| Build a benchmark | [Task design](docs/specs/task-quality-standard.md) · [Task format](docs/specs/task-authoring.md) · [Verification API](packages/orbit-verify/README.md) |
| Analyze agent behavior | [Compare ATIF v2 trajectories](docs/why-orbit.md#compare-agent-behavior) · [Record formats](docs/specs/trace.md) |
| Run on your infrastructure | [Provider choices](docs/guides/setup.md) · [Fleet](docs/guides/fleet.md) · [Clusters](packages/orbit-run/src/orbit/run/providers/cluster/README.md) · [macOS](docs/guides/macos-orchard.md) |
| Develop Orbit | [Engine map](packages/orbit-run/README.md) · [Public contracts](packages/orbit-core/README.md) · [Development workflow](docs/guides/development.md) · [Agent instructions](AGENTS.md) |
