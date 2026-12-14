# Orbit

Orbit runs agents against isolated Tasks, verifies their work, and records the evidence
needed to reproduce every result.

## Quickstart

Use a Linux x86-64 host with Git, [uv](https://docs.astral.sh/uv/), and
[just](https://just.systems/). The example needs a rootful Docker Engine with Buildx.
See [host requirements](docs/guides/development.md#host-prerequisites) for other backends.

```bash
git clone https://github.com/AgentsLastExam/orbit.git
cd orbit
just bootstrap
uv run orbit run tests/fixtures/tasks/subagent-smoke --agent oracle
uv run orbit run tests/fixtures/tasks/subagent-smoke --agent nop
```

Both runs should complete. The reference solution (`oracle`) earns 1 and doing
nothing (`nop`) earns 0. Neither calls a model. Each run prints the directory
containing its result (`result.json`) and the inputs it used (`lock.json`).

## Run an agent

Copy [`.env.example`](.env.example) to `.env` and fill in your provider's key, or
set up a [subscription login](docs/guides/subscription-auth.md). Point Orbit at a Task
folder from your benchmark.

```bash
uv run orbit run /path/to/task --agent claude-code --model claude-sonnet-5
```

For a one-off endpoint, name the `.env` variable holding its key:

```bash
uv run orbit run /path/to/task --agent claude-code --auth api-key \
  --model qwen3.7-max \
  --base-url https://dashscope.aliyuncs.com/apps/anthropic \
  --api-key-env ORBIT_QWEN_API_KEY
```

## Start here

| Need | Read |
|---|---|
| Understand the runtime and CLI | [`packages/orbit-run/README.md`](packages/orbit-run/README.md) |
| Understand contracts and persisted records | [`packages/orbit-core/README.md`](packages/orbit-core/README.md) |
| Write verification code | [`packages/orbit-verify/README.md`](packages/orbit-verify/README.md) |
| Configure subscription login | [`docs/guides/subscription-auth.md`](docs/guides/subscription-auth.md) |
| Design and author a Task | [`docs/specs/task-quality-standard.md`](docs/specs/task-quality-standard.md), [`docs/specs/task-authoring.md`](docs/specs/task-authoring.md) |
| Navigate specifications and guides | [`docs/README.md`](docs/README.md) |
| Run macOS Tasks | [`docs/guides/macos-orchard.md`](docs/guides/macos-orchard.md) |
| Develop Orbit | [`docs/guides/development.md`](docs/guides/development.md) |

## Repository layout

```text
packages/orbit-core/    public contracts and interfaces
packages/orbit-run/     orchestration, providers, harnesses, Gateway and CLI
packages/orbit-fleet/   the Fleet's control plane and node agent
packages/orbit-verify/  sandbox-local verification library
images/                 Sandbox bases, image builders and Provider runtimes
docs/                   maintained specifications and guides
tests/                  engine unit, conformance, integration and live acceptance tests
```

Task content lives in independent Task repositories. The engine repository contains
framework code and foundational images, not benchmark Tasks.

Before changing the repository, read [`AGENTS.md`](AGENTS.md).
