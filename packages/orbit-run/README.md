# orbit-run

`orbit-run` is Orbit's executable engine. It loads Tasks, prepares images, provisions a
Sandbox, runs the selected Harness, verifies the result and writes the episode record.

```text
CLI → Task loading/image preparation → Episode → EpisodeProtocol
    → Provider/Sandbox → Harness/Gateway → Verification → Result/RunLock
```

## Main areas

| Path | Responsibility |
|---|---|
| `src/orbit/run/cli/main.py` | Typer command definitions and presentation |
| `src/orbit/run/cli/tasks.py` | Task run, calibration and image-preparation composition |
| `src/orbit/run/execution.py` | shared services and local or cluster dispatch for runs, calibration and reverification |
| `src/orbit/run/solver.py` | build a Harness and resolve solver resources |
| `src/orbit/run/retained.py` | find, continue, save and reverify retained episodes |
| `src/orbit/run/protocol/` | the episode protocol: phase ordering for one Task episode |
| `src/orbit/run/protocol/provisioning.py` | solver and verifier Sandbox requests |
| `src/orbit/run/providers/` | Sandbox backends and [Provider selection](src/orbit/run/providers/README.md) |
| `src/orbit/run/image_recipes.py` | build inputs for Providers with their own Linux container store |
| `src/orbit/run/harnesses/` | native agent adapters; see its local README |
| `src/orbit/run/gateway/` | authenticated model routing, limits and Transport Trace; see its local README |
| `src/orbit/run/guestd/` | dependency-free service running inside the Sandbox |
| `src/orbit/run/tasksets/` | Task-folder discovery and `task.toml` loading |
| `src/orbit/run/episode.py` | one episode's resources, recording and terminal result |

## Common commands

```bash
uv run orbit run TASK --agent claude-code
uv run orbit run NEXT_TASK --agent claude-code --continue-from runs/RUN/EPISODE
uv run orbit run TASK --agent claude-code --continue-from runs/RUN/EPISODE --message TEXT
uv run orbit run TASK --agent claude-code --continue-from runs/RUN/EPISODE --message-file FILE
uv run orbit run TASK --agent claude-code --continue-from runs/RUN/EPISODE --restore-native-logs
uv run orbit run TASK --agent claude-code --skip-verification
uv run orbit calibrate TASK
uv run orbit lint TASK
uv run orbit prepare TASK
uv run orbit sandbox list
uv run orbit sandbox save runs/RUN/EPISODE
uv run orbit sandbox destroy HANDLE
```

A Sandbox a `tests/` or `validation/` run failed in is kept as it is for debugging, whatever
the retention; `orbit sandbox list` lists it with the other kept ones. A Provider that cannot
list its own, as Docker where `docker` is Podman's emulation, is reported on stderr after the
others' and the command exits non-zero.

Configuration is layered as CLI overrides, run TOML, Harness preset and model defaults.
For `run`, `calibrate`, `prepare`, and `reverify`, `ORBIT_RUN_CONFIG` selects the default
run TOML when `--config` is absent. An explicit `--config` replaces that default file;
`--set` overrides values from the selected file. Use `--set section.key=value` for any
setting without a dedicated flag. `run` uses the configured `episodes` unless `-n` overrides
it. Only `--concurrency` raises parallelism above one in `run` and `calibrate`.
`sandbox.providers` lists the Providers that start a Run's
Sandboxes ([Choose Providers](../../docs/guides/development.md#choose-providers)).
`agent.instruction_prefix` and `agent.instruction_suffix` put the Run's text around every
Task's instruction in the agent's first prompt
([Episode protocol](../../docs/specs/episode-protocol.md#agent-or-oracle)).
Use `--set agent.append_run_info=false` to keep just that text and the instruction,
omitting the time limit, submission rules and machine details from the first prompt.
`[agent.env]` sets variables for every Task's agent
([Variables](../../docs/specs/task-authoring.md#variables)), and `agent.mcp_servers` adds
MCP servers, each `{ builtin = "cua-desktop" }` or `{ path = "server.toml" }`, a file
declaring one server's `name`, its `transport` (`stdio`, `streamable-http` or `sse`), and
its `command`, `args`, `cwd` and `environment` or its `url` and `headers`
([Skills and MCP servers](../../docs/specs/task-authoring.md#skills-and-mcp-servers)). Model
provider API keys belong in the checkout's gitignored `.env` under the `ORBIT_` names in
[`../../.env.example`](../../.env.example); subscription setup is documented in
[`../../docs/guides/subscription-auth.md`](../../docs/guides/subscription-auth.md).

For a one-off model endpoint, keep its key in the Host environment.

```bash
uv run orbit run TASK --agent claude-code --auth api-key \
  --model qwen3.7-max \
  --base-url https://dashscope.aliyuncs.com/apps/anthropic \
  --api-key-env ORBIT_QWEN_API_KEY
```

The durable runtime contracts are indexed by [`../../docs/README.md`](../../docs/README.md).
