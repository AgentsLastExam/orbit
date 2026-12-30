# Running Harbor Tasks in Orbit

Use a local single-step Linux Task directory or a directory containing several Tasks.
Orbit imports the folder in memory. Keep the original layout and run the same commands
as for an Orbit Task.

```bash
uv run orbit lint ./tasks
uv run orbit prepare ./tasks
uv run orbit run ./tasks/hello-world --agent oracle
```

Start with `lint`. It reads files without executing Task programs. Review errors and
warnings before building images or spending model credits. Loading a collection reports
errors across Tasks and stops the selection if any Task fails. Orbit does not drop failed
Tasks from a batch. The same import checks apply to `run`, `prepare`, `calibrate` and
`reverify`. No automatic calibration runs. The last command above is an optional manual
check for a Task with a reference solution.

## What the importer does

Orbit recognizes Harbor Task versions 1.0 through 1.4, including the old `version` key.
An unversioned Task uses Harbor defaults where supported. Use `schema_version = "0.2"`
for Orbit's native layout. The RunLock records the source format with `task.harbor` and
records the warnings for that Task. Keep the source revision alongside the Run.

| Input | Effect |
|---|---|
| Name, source and instruction | A missing name comes from the repository and folder. Root-level `source` becomes `metadata.source`. The leading canary comment block and following blank lines are removed from the prompt. |
| Resources | Legacy `memory` and `storage` use K, M or G with binary units, truncated to whole MiB. Conflicting declarations fail. Integral values such as `2.0` CPUs are accepted. |
| Images | `docker_image` aliases `image`. When the image and Dockerfile coexist, the prebuilt image wins. A failed pull stops preparation so a retry cannot silently run a different environment. |
| Agent and oracle | An explicit working directory wins. Otherwise the container's build-time working directory applies, including for a prebuilt image. Only the oracle receives `/solution`. Ordinary runs can omit the solution. |
| Shared verifier | Orbit uploads `tests/` to `/tests` after the agent finishes. The stage runs with its configured working directory or the image default. |
| Separate verifier | A dedicated image from `[verifier.environment]` or `tests/Dockerfile` must provide `/tests/test.sh` itself. Orbit leaves that directory in place. When reusing the solver image, Orbit uploads the tests instead. |
| Files | Uploads under `tests/` and `solution/` follow nested `.harborignore` rules, including negation. The ignore files stay on the Host. Use regular files. Docker builds use their own context rules. |
| Artifacts | Orbit includes `/logs/artifacts` even when omitted. An explicit declaration replaces that default, including its exclusions. The main service can also use declared artifacts, destinations and collect hooks. Separate verification restores files at their source paths. |
| Health checks and tools | The solver health check runs during setup. Skills and MCP servers require a compatible Harness and any programs they reference. A successful import cannot establish that a service is available. |

Environment-level `network_mode` and `allow_internet` supply defaults that a phase can
override. Without an explicit policy or environment default, the verifier inherits the
agent's network. Host access stays blocked. A collect hook with no user runs as root.
An empty variable in the checkout's `.env` counts as unset. Check that `skills_dir`
exists. MCP accepts `sse` (the default) and `http` as an alias for `streamable-http`.
GKE accelerator names such as `nvidia-tesla-t4` work in `gpu_types`, which requires a
positive GPU count.

To select Dockerfiles wherever both sources exist, use the same Run setting for
preparation and execution. This preserves normal build caches and leaves image-only
Tasks alone.

```bash
uv run orbit prepare ./tasks --set force_build=true
uv run orbit run ./tasks/hello-world --agent oracle --set force_build=true
```

Uploaded `/tests` and `/solution` require free target paths. Orbit refuses to overwrite
an existing file, directory or link. This protects image contents and keeps a solver
from supplying its own tests. Native Orbit keeps its private `/opt/orbit/tests` path.
Some native grading images already store independent assets under `/tests`.

## Why a reward file can still mean verification failed

Harbor [clears stale rewards and reads the new file](https://github.com/harbor-framework/harbor/blob/421c5f123bf34be9ed7f2611e11c5d6d361144d1/src/harbor/verifier/verifier.py#L168-L312)
without requiring the test script to return zero. Orbit requires the outer verifier to
complete successfully. In a [real grading script](https://github.com/harbor-framework/harbor-datasets/blob/86723674f04e4209ac479d0fb75d9d9f44b4377e/datasets/swebench-verified/django__django-15098/tests/test.sh#L127-L195),
an incorrect solution and a parser crash can both produce `reward.txt = 0` and `exit 1`.
Counting both would penalize the agent for a broken grader. Dropping every failed
episode could inflate the reported score.

A failed verifier never produces an official score. When the Sandbox is still reachable,
look in the episode's `logs/verifier/` for the redacted reward file and other diagnostics.

The static check flags common shell wrappers in `tests/test.sh` that redirect or tee a
reward and then exit with a nonzero literal or a status saved from `$?`. It reports the
line and blocks the import. It uses no dataset names. Review the control flow, including
any subprocess that actually grades the submission. This check is heuristic. It can
miss generated scripts, functions, other languages or code inside an image, and it may
flag mutually exclusive branches.

When converting a grader, separate its own success from the answer's correctness.

1. Validate the current instance and the expected test outcomes in a fresh report.
   A report can exist even when the parser found no tests.
2. On a completed evaluation write the score and exit zero, including for a wrong answer.
3. On an unexpected error, missing grading input or failed parser, exit nonzero. Never
   append an unconditional `exit 0` or infer correctness from an arbitrary subprocess code.
4. Manually check a known answer, a wrong answer and a broken grader before a large run.
   Report incomplete episodes separately when comparing results.

Orbit accepts a finite `reward` between 0 and 1. JSON takes priority over the single
number in `reward.txt`. Extra numeric metrics can accompany `reward`. Choose a primary
metric or an explicit reduction in the Task when several scores have different meanings.
Orbit never guesses weights or clips scores. Set `[verifier].reward_decimals` if three
decimal places would lose meaningful differences. See [verification](../specs/verification.md#result).

## Intentional limits

| Difference | Reason and action |
|---|---|
| Multi-step Tasks and prior trajectories | Steps may share state and have their own scoring rules. Validation rounds cannot preserve them. Orbit rejects steps and unsupported initial context. |
| Compose, sidecars, TPU and Windows containers | A single Linux container cannot reproduce the service graph or platform. Use a self-contained Linux Task or author a native VM Task for a supported OS. |
| Agent account | Orbit needs a named account with a home. UID 0 maps to root. For other UIDs supply the name. A local final-stage literal USER can supply the name. For inherited, variable or prebuilt users, set `[agent].user` explicitly. The fallback is root. |
| Network and credentials | Omitted agent networking defaults to blocked. Import must not grant Internet access or forward the Host environment. Check network requirements and declare variables via the project's `.env`. |
| Resource defaults | Orbit uses 2 CPUs, 8192 MiB of memory, 16384 MiB of storage, an 1800-second agent budget and a 3600-second build timeout when omitted. Specify values for comparisons. Fractional CPUs are rejected to avoid changing the budget by rounding. |
| Prebuilt image with loose files | Harbor can upload a nonempty `environment/` without a Dockerfile to the working directory. Orbit refuses this implicit overlay to avoid overwriting image files. Package the inputs in the image and remove the loose files. |
| Image command | The Linux image needs Bash for the stage scripts. Orbit replaces the container command with a keep-alive command. Images relying on their default command to start a desktop or service need an explicit startup mechanism. |
| New versions and unsupported fields | Unknown execution semantics could change the experiment. Review them before adapting a Task. Changing only the schema version can change paths, permissions and results. |

See [Task authoring](../specs/task-authoring.md) for native conventions and
[security](../specs/security.md) for the limits of shared verification.
