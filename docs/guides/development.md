# Development

## Set up

```bash
just bootstrap        # uv sync --frozen --all-groups, then the pre-commit hooks
uv run pytest -m unit
uv run orbit --help
```

Every command runs through `uv run`; [`AGENTS.md`](../../AGENTS.md) holds the working rules
and the checks to run before merging.

## Worktrees

```bash
just wt my-change     # ../orbit-worktrees/my-change, its branch and its own .venv
cd ../orbit-worktrees/my-change
just doctor
```

Each tree has its own `.venv`: workspace members are installed as editables at absolute
paths, so a shared one would import another tree's source. A new tree still installs in
seconds, because uv hardlinks the wheels from its cache, which must therefore be on the
checkout's filesystem; `just doctor` checks that.

### Shared state, by default

| What | Where | Note |
|---|---|---|
| Built wheels | `~/.cache/uv` (uv default) | shared by every tree |
| VM disks, agent downloads and other runtime caches | `~/.cache/orbit` (`ORBIT_CACHE_DIR`) | shared by every tree |
| Task image build logs | under `ORBIT_CACHE_DIR`, one per image | latest build, except when using [build secrets](#gated-models) |
| Task asset sync state | each Task repository's `.orbit-cache/` | ignored by Git |
| Task assets | each Task's [asset roots](../specs/task-assets.md) | pulled and pushed explicitly, with `ORBIT_HF_TOKEN` |
| Secrets | checkout `.env` (`ORBIT_ENV_FILE` overrides) | `ORBIT_`-prefixed names from [`.env.example`](../../.env.example) and the [variables](../specs/task-authoring.md#variables) the selected Tasks refer to; model and Judge keys stay on the Host Gateway |
| Default run configuration | the run TOML `ORBIT_RUN_CONFIG` names | used when `--config` is absent ([`orbit-run`](../../packages/orbit-run/README.md)) |

## Gated models

Request access on the model's Hugging Face page. Put a narrowly scoped read token in
`ORBIT_HF_TOKEN` in the checkout's `.env`. Review every selected Dockerfile and the scripts
it runs before granting access for a command. Pull ordinary Task assets if it has any.

```bash
uv run orbit assets pull TASK
ORBIT_BUILD_SECRETS=hf_token uv run orbit prepare TASK
```

Use the same grant for other commands that prepare images, including `orbit run`. Putting
the comma-separated grant in `.env` applies it to every selected Task in that checkout.

As a Task author, add `build_secrets = ["hf_token"]` to the environment table that owns
the Dockerfile. With a pinned `hf` CLI installed, replace the model, commit and hash below.

```dockerfile
RUN --mount=type=secret,id=hf_token,required=true \
    HF_TOKEN="$(cat /run/secrets/hf_token)" hf download ORG/MODEL model.safetensors \
        --revision COMMIT_SHA --local-dir /opt/model && \
    echo "FILE_SHA256  /opt/model/model.safetensors" | sha256sum -c -
```

Keep the token out of `ARG`, `ENV`, login state and command tracing. Keep gated weights
out of `assets/`. Restrict access to the builder, caches and any destination registry
as required by the model's terms.

## When something looks wrong

Run `just doctor` first. It checks the tools, interpreter, lockfile, caches, secrets,
container runtime, KVM and QEMU, and prints the command that fixes each failure. It uses
only the standard library, so it works before `uv sync`.

## Host prerequisites

| Backend | Requirement | Status check |
|---|---|---|
| container (`docker:runc`, default) | a rootful Docker Engine reachable, with its `runc` runtime | `just doctor`; a Run passes over it under a rootless daemon |
| container on gVisor (`docker:gvisor`) | Docker with Orbit's `runsc` registered as `runsc`, `runsc-net-raw` and `runsc-nested` ([install](../../images/runtimes/gvisor/README.md#install-on-a-host)) | the Run's preflight names what is missing |
| container on rootless Podman (`podman:gvisor`) | setuid `newuidmap` and `newgidmap`, a subordinate ID range for the account, and a store on the machine's own disk; for GPUs, a CDI spec naming them and a driver Orbit's runsc supports; Orbit fetches Podman and runsc itself ([Podman](../../packages/orbit-run/src/orbit/run/providers/README.md#podman)) | the Run's preflight names what is missing |
| virtual machine (`qemu`, default) | Docker, `/dev/kvm` and `qemu-img` | `just doctor`; the Run's preflight names what is missing |
| microVM (`firecracker`) | Docker, `/dev/kvm`, `/dev/net/tun` and the runner image `images/build.sh orbit-firecracker-runner` builds | `just doctor` for KVM; the Provider names anything else missing |
| macOS VM (`orchard`, default) | an Apple Silicon Mac running the local Orchard of `scripts/setup_macos.py` | `uv run scripts/setup_macos.py --check` |

An x86-64 machine without KVM still runs every Linux container Task that `docker:runc` or
`docker:gvisor` serves, but not one that needs `perf`, `bpf` or `io_uring`, which only
Firecracker gives here; one without a container runtime cannot run the default path.
The Linux Tasks of Agents' Last Exam are x86-64, so Docker on an arm64 machine, such as an
Apple silicon Mac, runs none of them.

## Choose Providers

A Run starts its Sandboxes through the Providers its run configuration lists by provider id,
most preferred first, as [Provider selection](../specs/sandbox-image.md#provider-selection)
says. The default sends container Tasks to Docker under runc, Linux and Windows VMs to QEMU
and macOS VMs to the local Orchard:

```toml
[sandbox]
providers = ["docker:runc", "qemu", "orchard"]  # the default

[sandbox.docker]
gpus = [0, 1]  # the Host GPU indices a Docker leaf may lease; default all
gpu_memory_margin_mb = 4096  # free beyond a shared Sandbox's gpu_memory_mb; default 4096
```

A Task that names `gpu_memory_mb` shares each of its GPUs with other such Sandboxes under
`docker:gvisor`, which limits each to its share, and under `docker:runc`, which only watches
it and kills a process past it; the Run names each Task it watches at its start. On a Host
whose GPUs other users' jobs share, raise the margin to what their jobs grow by after they
start ([GPU memory](../../packages/orbit-run/src/orbit/run/providers/README.md#gpu-memory)).

A rootful Docker daemon's Sandbox takes a sparse disk of its own on the Host's disk, which
takes the Host's blocks as it is written. Its backing file must not be on ZFS.
If Docker stores volumes on ZFS, set `disk_dir = "/srv/orbit-disks"` under
`[sandbox.docker]` to an existing directory on another filesystem on the Docker daemon's Host.
Leave room for what each Sandbox writes, up to its `storage_mb`. Orbit refuses a new disk
when either location has less than 10 GiB free. A rootless
daemon gives `docker:runc` no disk, so it serves no Task there: list `docker:gvisor` after
it or in its place
([Docker writable storage](../../packages/orbit-run/src/orbit/run/providers/README.md#docker-writable-storage)).

| Provider id | Starts |
|---|---|
| `docker:runc` | Linux containers in local Docker |
| `pbs`, `lsf` | Linux containers in the single-node batch job each episode runs in, on PBS Professional or Spectrum LSF ([queue configuration](../../packages/orbit-run/src/orbit/run/providers/README.md#pbs-professional-and-spectrum-lsf)) |
| `kubernetes` | Linux containers in the Job of one Pod each episode runs in, on a Kubernetes cluster ([cluster requirements](../../packages/orbit-run/src/orbit/run/providers/README.md#kubernetes)) |
| `slurm` | Linux containers, on one node or several, in the batch job each episode runs in, submitted from the login node Orbit runs on ([configure partitions](../../packages/orbit-run/src/orbit/run/providers/README.md#clusters)) |
| `docker:gvisor` | each Linux container on gVisor's kernel in user space, in local Docker |
| `podman:gvisor` | each Linux container on gVisor's kernel, in rootless Podman on this machine, without root or Docker |
| `firecracker` | each Linux container as a Firecracker microVM |
| `qemu` | Linux and Windows VMs |
| `gce` | Linux and Windows VMs on Google Compute Engine; see [GCE](gce.md) |
| `orchard` | macOS VMs on this Mac's local Orchard |
| `daytona` | Linux containers on Daytona's cloud; see [Daytona](daytona.md) |
| `fleet` | any Sandbox, on the Nodes of a Fleet; see [Fleet](fleet.md) |
| `station` | a Task's solver in a Lane of a machine reached over SSH; see [Station](station.md) |

What each one gives, [container features](../specs/task-authoring.md#container-features)
included, is in
[Providers](../../packages/orbit-run/src/orbit/run/providers/README.md#provider-ids-and-profiles).
With `["docker:runc", "firecracker", "qemu", "orchard"]`, a Task that needs a feature runc
lacks, such as `perf`, runs on Firecracker while every other container Task stays on runc.
`--set 'sandbox.providers=["docker:gvisor", "qemu"]'` replaces the list for one command.

A Run with a Sandbox that no listed Provider serves is refused before anything is
prepared, with each Provider's reason. `orbit prepare` prints the Provider chosen for each
image.

## Workflow

This repository is developed primarily by one maintainer, so the process is light:

- **Commit straight to `main`.** No pull request is required for your own work; CI is the
  safety net. A pull request runs lint and the unit suites; a push to `main` that changes
  code also runs the container, VM and desktop suites, and
  `gh workflow run ci.yml --ref BRANCH` runs them on demand.
- Use a worktree (`just wt <name>`) for parallel tracks or a risky change.
- A commit that adds an abstraction says what it buys and what it replaces; one that borrows
  from an existing implementation says what it changed deliberately.
- Run the checks [`AGENTS.md`](../../AGENTS.md#checks) lists before pushing.

## Task repository CI

A Task repository's `tasks` workflow calls the reusable
[`task-check.yml`](../../.github/workflows/task-check.yml):

```yaml
on: [push, pull_request]
permissions:
  contents: read
jobs:
  check:
    uses: AgentsLastExam/orbit/.github/workflows/task-check.yml@main
```

GitHub reports it as `check / check`, the name a required-check rule uses. It runs
`orbit lint` and compiles the Tasks' Python on Python 3.12. It runs no Task code, pulls no
image, downloads no asset and calls no model, so it is no substitute for `orbit prepare` or
`orbit calibrate`.
