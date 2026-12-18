# Set up Orbit on this machine

For people and coding agents starting in a checkout. The goal is one verified episode
on the intended machine. Record the selected Provider, actual resources and score.
A green tool check alone cannot establish that a Sandbox starts.

## 1. Identify the target

Ask where the work should run and what the Task needs. Read `task.toml` for the OS,
image type, CPUs, memory, storage, GPUs, nodes and verifier. A login node, a Fleet client
and a laptop connected to a remote Docker daemon can describe a different machine from
the one that executes code.

From the checkout, use Git, [uv](https://docs.astral.sh/uv/getting-started/installation/)
and [just](https://just.systems/man/en/chapter_4.html). Run `uv tool install rust-just`
if only `just` is missing. Skip bootstrap if the checkout is already prepared.

```bash
just bootstrap
just doctor
uname -sm
df -h . "$HOME"
```

On Linux, check the intended execution host. Missing tools are useful evidence.
Inspect only the relevant paths. Keep keys, environment dumps and full daemon
configuration out of the report.

```bash
nproc
free -h
findmnt -T "${ORBIT_CACHE_DIR:-$HOME/.cache/orbit}" -no TARGET,FSTYPE
for tool in sbatch srun qsub bsub kubectl docker podman systemd-run newuidmap newgidmap tc ip nsenter
do
  command -v "$tool" || printf '%s missing from PATH\n' "$tool"
done
ls -l /dev/fuse /dev/kvm
nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv
```

If the cache does not exist, check its closest existing parent. Orbit also searches
`/usr/sbin` and `/sbin` for system tools. On a scheduled machine
use the allocation's limits. Host totals can exceed the job's limits. For Docker,
check `docker context show`, `docker info --format '{{json .SecurityOptions}}'`
and `docker buildx version`. For rootless Podman check the account's ranges.

```bash
awk -F: -v u="$(id -un)" -v n="$(id -u)" '$1==u || $1==n {sum[FILENAME]+=$3}
  END {print "subuids", sum["/etc/subuid"]+0, "subgids", sum["/etc/subgid"]+0}' /etc/subuid /etc/subgid
```

## 2. Choose where to run

| Situation | Select | First check |
|---|---|---|
| Managed Linux host, including a Docker leaf on a Fleet Node | **`docker:gvisor`** | [Install the matching runtime](#managed-linux) and check Buildx. |
| Linux account with user scopes, including a Podman Fleet Node | **`podman:gvisor`** | [Rootless requirements](#rootless-linux), especially cgroup v2 and local storage. |
| Slurm, PBS, LSF or Kubernetes submits and owns the allocation | **Only** `slurm`, `pbs`, `lsf` or `kubernetes` | Use the [site recipe](../../packages/orbit-run/src/orbit/run/providers/cluster/README.md) from the submission host. Verify queues, shared paths, node-local disk and model connectivity. |
| A pool of always-on machines running Orbit Node agents | **`fleet`** | Follow [Fleet setup](fleet.md). Each Node lends Docker or Podman, QEMU or Orchard. |
| Trusted local smoke test with rootful Docker only | `docker:runc` | This is the CLI's container default. It shares the Host kernel. |
| Linux or Windows VM | `qemu` | Docker, KVM and `qemu-img`. See [QEMU](../../packages/orbit-run/src/orbit/run/providers/qemu/README.md). |
| macOS VM | `orchard` | Use the [Apple Silicon setup](macos-orchard.md). For x86-64 Linux Tasks, connect to a Linux host. |

[Other Providers and features](../../packages/orbit-run/src/orbit/run/providers/README.md)
cover cloud VMs, Daytona and Firecracker. Check image architecture and CPU features.
A GPU listed by the driver still needs a supported runtime and device access.

### Managed Linux

Our recommended baseline for Linux container evaluations is Docker with Orbit's gVisor.
Docker can enforce a per-Sandbox memory limit and the same runtime works on Fleet Nodes.
Use a rootful Engine with Buildx for the simplest installation. With authority to change
the daemon, run `images/runtimes/gvisor/install.sh` on the Docker Host. It needs `sudo`
and `jq`, writes runtime registrations and reloads Docker. For a rootless daemon,
follow the [manual installation](../../images/runtimes/gvisor/README.md#install-on-a-host).

A rootful Docker daemon sets memory limits through the Host's cgroups without
using your account's systemd manager. [Rootless Docker](https://docs.docker.com/engine/security/rootless/tips/#limiting-resources)
needs systemd and cgroup v2 for resource limits. Check the daemon's Host.
If `docker info` reports `Cgroup Driver: none`, the daemon ignores memory limits.

A registered `runsc` can still be the wrong build. Compare the build in its path with
`uv run python -c 'from orbit.run.providers.docker.gvisor import BUILD; print(BUILD)'`.
The Run checks the actual binary. Check [writable disk limits](../../packages/orbit-run/src/orbit/run/providers/docker/README.md#docker-writable-storage)
on the daemon's machine, especially on ZFS. Keep VM disks and Sandbox storage on disk.

### Rootless Linux

[Podman](../../packages/orbit-run/src/orbit/run/providers/podman/README.md) uses the
cluster worker's container operations locally. Orbit can fetch Podman and its gVisor
build. Check `newuidmap`, `newgidmap`, 65,536 subordinate IDs of each kind, `tc`, `ip`,
`nsenter`, `/dev/fuse` and a local disk. With a network home, set
`[sandbox.podman].store_dir` to a private local directory. GPUs also need CDI and a
supported driver.

For standalone `podman:gvisor`, Orbit asks your account's systemd manager to
create a cgroup v2 scope for each Sandbox so one agent cannot spend another's
memory budget. Run this probe as the account that will run Orbit or the Fleet
Node agent. It requests a temporary limit of 256 MiB with swap disabled.

```bash
systemd-run --user --scope --quiet -p MemoryMax=256M -p MemorySwapMax=0 true
```

If the probe fails, check that the account has a running systemd user manager
and permission to set memory and swap limits. Orbit also reads back the limits
and checks the running Sandbox. In a managed job, use the scheduler's Provider
to keep Sandboxes inside the allocation.
[Why resource limits matter](../why-orbit.md#inspect-a-result).

## 3. Prove the choice

For a local x86-64 container, resume the [Quickstart](../../README.md#quickstart) at
`new-task`, setting `provider` to the chosen id. Keep that choice explicit. Orbit picks
the first capable Provider and can stop on preflight failure. Listing a weaker runtime
as a fallback changes which Tasks may run there.

To reuse the choice, put the following in a local run TOML and pass `--config PATH`
or set `ORBIT_RUN_CONFIG` to its absolute path. Replace the id for another backend.
Fleet and cluster sites need the extra settings in their guides.

```toml
[sandbox]
providers = ["docker:gvisor"]
```

Run `uv run orbit prepare TASK --config PATH` on a trusted Task to check selection and
build images. This can run build code and submit jobs. Then use a small matching Task
with `uv run orbit run TASK --agent oracle --config PATH`. A container smoke test says
nothing about GPU access, a VM or a desktop. Exercise the capability the real Task needs.

Report the machine and role, selected configuration, evidence directory, score and
`lock.json` fields `resources.effective` and `verification.resources` when present.
Check `result.json` for retained Sandboxes. If blocked, give the exact failing check and
the smallest site change needed. Never silently weaken isolation or change a shared daemon.
