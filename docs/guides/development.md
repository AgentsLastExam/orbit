# Development

## Set up

Start with the [Quickstart](../../README.md#quickstart). For a change, work in a dedicated
checkout with its own environment. From the main checkout, run

```bash
just wt fix/example
cd ../orbit-worktrees/fix/example
just doctor
```

Run Python commands through `uv run`. Each tree installs its own editable packages into
`.venv`, so it imports its own code. The uv cache can share the installed dependencies.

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
| container on rootless Podman (`podman:gvisor`) | setuid `newuidmap` and `newgidmap`, a subordinate ID range for the account, and a store on the machine's own disk; for GPUs, a CDI spec naming them and a driver Orbit's runsc supports; Orbit fetches Podman and runsc itself ([Podman](../../packages/orbit-run/src/orbit/run/providers/podman/README.md#podman)) | the Run's preflight names what is missing |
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
([Docker writable storage](../../packages/orbit-run/src/orbit/run/providers/docker/README.md#docker-writable-storage)).

See [Provider capabilities](../../packages/orbit-run/src/orbit/run/providers/README.md#provider-ids-and-profiles)
for the full list. For example, add `firecracker` after `docker:runc` for Tasks that need
`perf`. Run `uv run orbit prepare TASK` to check selection and prepare the images.
If none of the listed Providers can serve a Sandbox, Orbit explains why before preparation.

## Before merging

1. Describe the user-visible change. Fix a bug with a test that fails on the original
   code. Exercise the public contract, including the relevant failure or cleanup path.
2. Keep the change in its owner. A new abstraction should replace duplicated behavior
   in concrete callers. Update the [owning spec](../README.md) for contract changes.
3. Run the [checks](../../tests/README.md#checks) on the final revision. For a behavior
   change, exercise the affected path end to end. For example, after changing resume,
   interrupt a Run and repeat its command with the same `--run-id`. Check that only
   missing episodes run and that the results and scores match the requested sample.
4. Review the full diff. In the pull request, include the commands, platform, expected
   and observed results, and relevant skips. Exclude secrets and raw session logs.
   Resolve failures and obtain missing evidence for the affected path before merging.

[CI](../../.github/workflows/ci.yml) runs fast checks on pull requests, plus a Docker
smoke test for code changes. The full backend jobs run on code pushes to `main` or on
manual dispatch. Check VM and desktop results individually because those jobs may fail
without failing the workflow.

## Build a release

Run `just dist` to build all packages into `dist/` from the committed revision.
It embeds that revision so installed copies can identify the engine. Install the
wheels together outside the checkout and run the Quickstart's reference solution
with `--require-reportable`. Check that the recorded framework commit matches `git rev-parse HEAD`.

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
