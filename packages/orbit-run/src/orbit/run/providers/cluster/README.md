# Clusters

[All Providers](../README.md)

Orbit runs on the submitter, usually a login node or development Pod. It prepares images,
submits episodes and collects results. Sandboxes run only on compute nodes.

## Runtime inputs

Slurm, PBS Professional, Spectrum LSF and Kubernetes use the same
[read-only mounts](../../../../../../../docs/specs/task-assets.md#runtime-inputs).
Keep the Task and its adjacent `.orbit-cache/` together through verification.
On a batch cluster, use storage visible at the same absolute path on every assigned
node. On Kubernetes, download inside `shared_fs_dir` on the existing shared claim.
Orbit checks that path before submitting a Job or Pod.

Each worker checks for the directories and binds only the inputs declared for that
stage. Use paths without colons. Mounted data stays out of the image and the
worker's local storage. A missing directory stops startup.

## Cluster comparison

All four managers use a private POSIX directory visible at the same absolute path on the
submitter and workers. Run Orbit where both the mount and the scheduler identity work.
Only the submitter submits jobs. An episode may need successive jobs.

| Question | Slurm | PBS Professional | Spectrum LSF | Kubernetes |
| --- | --- | --- | --- | --- |
| What runs an episode? | One `sbatch` allocation, one `srun --exact` step per Sandbox | One `qsub` job | One `bsub` job | One Job with one Pod, or a bare Pod. Orbit and Worker run in separate containers |
| Who chooses the pool? | Slurm picks among fitting partitions with common QoS and constraint | First fitting queue | First fitting queue | Scheduler picks a node satisfying one complete eligible label set |
| What does the scheduler reserve? | Per node, the largest CPU, memory and GPU counts across stages plus management resources | Largest stage plus management, subject to select chunk rules | Largest stage plus management, subject to queue minima | Active Worker size plus Orbit. GPU goes only to Worker |
| CPU isolation | Step cpuset | Delegated CPU quota or assigned CPUs | As on PBS | Container quota, no Orbit core pinning |
| RAM isolation | Step cgroup (v2 or [v1 with a strict total limit](#slurm-compute-nodes)) | Per-Sandbox cgroup if delegated, else shared job limit | As on PBS | Dedicated Worker cgroup |
| Management budget | 1 CPU and 2048 MiB for Orbit, 512 MiB for the worker | Same as Slurm | Same as Slurm | 1 CPU and 2048 MiB for Orbit. Worker helpers fit inside the Task limit |
| Changes between stages | Reuse allocation, resize step | Reuse job, resize Sandbox where supported | As on PBS | Reuse matching Worker sequentially, transfer snapshot or output to a new Pod on CPU, RAM or GPU count change |
| [Recovery after preemption](#recovering-a-submission) | On by default, single node | No | No | On by default, Job or Pod |
| Nodes per Sandbox | Up to `max_nodes` | One | One | One |
| Sandbox writable disk | ptq, per node | ptq | ptq | ptq with devices, bounded gVisor overlay without them. Pod disk request is separate |
| Build disk request | Optional `--tmp` | No portable request | No portable request | Optional `ephemeral-storage` request on Worker |

**What the memory limit covers.** An 8192 MiB Sandbox gets an 8192 MiB step, cgroup or
Worker limit, including gVisor. The job totals are 10752 MiB for Slurm, PBS and LSF before
queue rounding, and 10240 MiB for Kubernetes. Local Docker and Podman also charge gVisor
inside the declared budget. A process's usable share can vary. A PBS or LSF job without
delegation still has a job limit but records `memory_limited = false` for its Sandbox.
The [memory guide](../README.md#memory) describes OOM evidence. gVisor reports a minimum
of two guest CPUs even under a one-CPU quota.

## Placement and waiting

1. List only pools this identity can use, with effective per-node limits. By default
   zero-GPU requests use CPU pools where configured, otherwise GPU pools. Set
   `allow_cpu_jobs = true` **on a specific GPU partition** to include it in a mixed
   cluster, or `false` to exclude it. Check site policy, charges and GPU-node contention.
   Slurm and Kubernetes request no GPU for such a job. Kubernetes excludes pools with
   positive `min_gpus`. PBS and LSF may charge a minimum or a whole node.
2. Orbit checks capacity including management, node count, Task capabilities and GPU
   requirements. On [Slurm](https://slurm.schedmd.com/sbatch.html#OPT_partition) the
   first fitting partition determines QoS and constraint. Matching candidates enter
   one submission, e.g. `--partition=cpu,cpu-large,h100`, with one job ID. Slurm chooses
   by priority and availability. List order gives no preference within that group.
3. Kubernetes keeps the OS and architecture selector. Multiple pools become
   [required node affinity](https://kubernetes.io/docs/concepts/scheduling-eviction/assign-pod-node/).
   All labels within a pool apply. Pools are alternatives. Give each pool distinguishing
   labels. An empty selector admits every platform-compatible node. GPU requests group
   only pools with the same declared GPU model. This selects nodes within one submission
   queue and does not add tolerations, grant access or bypass site admission.
4. Queue waits are unlimited by default. An explicit positive `queue_timeout_sec`
   bounds each builder's and the first episode job's queue wait. Continuation jobs
   always wait. Remove an old `queue_timeout_sec = 900` to adopt the default.
   Scheduler wall time and Task timeouts still apply once running.

## Runtime files on shared storage

On the first cache miss the submitter installs the engine in local temporary storage
and publishes a compressed archive on the private shared filesystem. It packs the
framework build inputs separately. Use local scratch for the submitter's `TMPDIR` and
package caches on filesystems where creating small files is slow. Keep the same private
`shared_fs_dir` for subsequent Runs. Task images and results keep their existing paths.

Each job verifies and unpacks its engine on the first node under `node_local_dir`.
That disk must allow execution. A Kubernetes episode gives the Orbit container its
own emptyDir there, separate from the Worker's store. A builder also unpacks each
framework once for all its builds. Budget local space for the extracted trees and
one temporary compressed copy during extraction. The job removes the engine on
exit and the framework leaves with the builder store. If a checksum fails, stop
jobs using that bundle and remove only the affected cache directory before retrying.

## Sizing image builds for a Run

GPU Sandboxes check the assigned UUIDs and run a small CUDA kernel on each device
before starting work. Ask the scheduler for whole physical GPUs. The scheduler and
device plugin determine whether another job can share a GPU.

A CPU queue can prepare a collection for several GPU models. Use `orbit prepare PATH`
with the build site's configuration. It targets Linux containers for the configured
architecture. Only the build itself can require a GPU here (`build_gpus`). At the
execution site, `run` and `calibrate` check each stage against real queue limits
even on cache hits. Check CUDA libraries and compiled extensions on each target GPU
before starting a large Run.

Use this procedure when setting up a Run for someone. A cold `orbit prepare`, `orbit run`
or calibration starts one builder on the first cache miss. It uses one node, one rootless
Podman store and, on Kubernetes, one Worker container. Independent Tasks can build
concurrently. Solver preparation precedes its verifier. Each recipe has its own context,
secret mounts, output files and cache lock. [Podman layers](https://docs.podman.io/en/latest/markdown/podman-build.1.html)
are reused within the allocation. Simultaneous cold builds can both execute a common
step. Only completed archives and metadata persist on the shared disk for later Runs.
All hits require no builder. Episodes start after image preparation and preflight.

1. Inspect a representative cold subset. Count distinct Dockerfiles, base images and
   large downloads. Check pool CPU, memory, local disk, shared quota, wall time and
   admission policy. On Slurm use `sinfo` and `scontrol show partition`. On Kubernetes
   use the namespace quotas and approved pool limits, or ask for them when reads are
   restricted. Start with the defaults of one build, up to 8 CPUs and 32768 MiB,
   capped at the first eligible pool's limits. Pin `build_queue` only when needed.
2. Run `orbit prepare PATH --config run.toml`. Sample peak memory and CPU with
   `kubectl top pod POD --containers` if available, or Slurm `sacct -j ID --format=JobID,MaxRSS,Elapsed,TotalCPU`.
   Include pulls, framework layers, compression and temporary copies. Allow disk for
   **all** distinct expanded layers retained by the job plus concurrent scratch space,
   and shared space for archives. Use a GPU only if the build itself needs one.
3. Size the **total allocation**. For example, with 16 CPUs, 64 GiB RAM, 120 GiB
   local disk, a 60 GiB layer store and measured peaks of 4 CPUs, 12 GiB RAM and
   15 GiB scratch per build, start at three parallel builds. This leaves 4 CPUs
   and 15 GiB scratch headroom. Set these keys inside the selected manager
   table before its partitions, here for Kubernetes.

   ```toml
   [sandbox.kubernetes]
   build_cpus = 16
   build_memory_mb = 65536
   build_storage_mb = 122880
   build_concurrency = 3
   ```

   Explicit CPU and memory requests must fit. Omit disk unless the site supports
   the request. Kubernetes requests ephemeral storage. Slurm's
   [temporary disk](https://slurm.schedmd.com/sbatch.html#OPT_tmp) selects nodes
   by advertised capacity. Neither enforces a per-image quota. PBS and LSF reject
   this option. Task `storage_mb` applies to running Sandboxes.
4. Compare elapsed time and peak use on a second cold subset. Increase concurrency
   only if CPU, memory and disk have headroom and throughput improves. Reduce it
   on OOM or disk pressure. The builder uses `walltime_minutes`. Budget each recipe's
   `build_timeout_sec` plus 30 minutes for pulling, framing and saving. When the
   next budget no longer fits, Orbit drains the builder and starts a fresh one.
   Keep wall time comfortably above one such budget. Rerun after a failure to reuse
   completed archives. Repeat the same command to verify cache hits. Episode
   `--concurrency` is independent.

## Recovering a submission

Single-node agent runs on Slurm and Kubernetes recover by default. There is
no retry count to set. Each submission writes to shared storage even when no
job is preempted. To skip these extra exports, set `recover_preemptions = false`
under `[sandbox.slurm]` or `[sandbox.kubernetes]`.

Before verification, each validation exports the sanitized solver's current
writable layers to shared storage. Feedback reuses that export. Task files and
the normal allocation sequence stay the same.

Each snapshot hard-links the matching prepared image into its own directory
entry. Deleting the cache entry or another snapshot leaves it usable. If the
archive is unavailable, being rebuilt, different or cannot be linked, the worker
saves its local image instead. Allow shared storage for that fallback and for
all current writable files, including large model checkpoints.

After Slurm reports `PREEMPTED` or `NODE_FAIL`, or a failed Kubernetes Pod reports
scheduler preemption, the submitter can resume the same episode. An interrupted
verifier runs again on the fixed submission, including any external calls it makes.
A turn following completed validation restarts from that feedback and the saved
native session. Work since that save is lost. Time and model usage already spent
still count. Keep the submitter running.

The submitter stages a recoverable submission before queuing the next job.
It can recover again even if that job is preempted during startup. Each
confirmed loss with a usable checkpoint can trigger another job without
spending an `episode_retries` attempt. On a pool that keeps preempting
the verifier, this can continue indefinitely. Cancel the Run to stop it.
If recovery ends in failure, the submitter releases temporary snapshots
after confirming shutdown and respects retention for the final solver.

Kubernetes can remove a preempted Pod between polls. If the submitter can list
Events in the namespace, Orbit can also confirm preemption from a retained
`Preempted` event for that Pod's UID issued by its scheduler. Without either
signal, a missing Pod or a failed Job alone cannot trigger recovery.

Before the first durable submission, during final verification in a shared solver,
and on cancellation, timeout or an unknown termination, normal failure and
`episode_retries` rules apply. A full episode retry starts over. Calibration,
reverification and multi-node jobs do not write recovery checkpoints.

## Slurm

- **Dispatch** ([`cluster/episodes.py`](episodes.py)). For each attempt of an
  episode, a Run's, a calibration case's or a reverification's, Orbit writes a directory
  below the cache, readable by the account alone, with the episode and the Run's `.env`,
  submits the job and waits for its `outcome.json`: a result, a continuation, which a job
  submitted at once takes up, or an error. The job's Orbit runs the Gateway with the
  `.env`'s credentials. The dispatcher omits build and search keys unless explicitly
  selected for the episode. Workers receive no Gateway credentials beyond episode tokens.
  A job loss without a [recoverable submission](#recovering-a-submission) or a first job
  waiting past `queue_timeout_sec` ends the attempt as `env_error`. The Run retries it up
  to `episode_retries` times.
  Later jobs wait indefinitely. The Run's directory (`--runs-dir`) and its Tasks belong on
  the shared file system. `--concurrency` is how many episodes have a job at once;
  interrupting Orbit cancels them, and `orbit run --run-id` restarts the episodes the
  ledger does not record complete.
- **The Slurm job.** Orbit's process on the job's first node runs the episode whole, its
  protocol, Harness and a Gateway on `127.0.0.1`, and holds the job as the allocation of
  every Sandbox of the episode. The login node sizes the job for its episode
  (`ClusterProvider.episode_job`): as many alike nodes as the most its solver or a
  verifier spans, each with room for the largest of them, one at a time, plus 512 MiB for
  the worker and 2048 MiB and a CPU for Orbit's own process. Each Sandbox runs in a job
  step of its own (`srun --exact`), which Slurm holds to its CPUs, memory and GPUs on each
  node; one that asks for no GPU sees none of the job's. As the episode ends, the worker
  removes every node's store; snapshots written out stay.
- **Images** use the [shared builder](#sizing-image-builds-for-a-run) and the
  engine's Python for compute nodes ([engine.py](engine.py)). A
  named image is pinned by its registry's digest and pulled. The job stages each Task context
  on local disk for Podman's overlay and frees it before applying the shared framework
  inputs. Allow room for the [runtime files](#runtime-files-on-shared-storage) as well
  as concurrent Task contexts. Podman's Buildah refuses what only BuildKit reads, such
  as a heredoc in `RUN`. A private registry's credentials are those `~/.docker/config.json` saves, so the compute
  nodes must share the account's home for one. A build's `RUN` steps get the node's proxy
  only while no proxy variable holds credentials. The first job of an engine pulls the
  gVisor build `docker:gvisor` runs from GHCR into the cache. Cluster and local Podman
  Workers pull the native tag `<version>-<build>-<arch>` and verify its build label.
  A queued Run can still fill a cold cache after the version tag advances.
- **Podman.** The submitter caches two checksum-pinned static builds for Slurm.
  Each compute node selects Podman 6 for cgroup v2 or Podman 5 for a v1 memory
  controller. This covers image builds and episodes, even when the login node
  uses a different version of cgroups. Leave `podman` unset for automatic selection.
  An explicit absolute path always wins and needs its own compatible helpers.
- **On cgroup v1**, Slurm must bind the requested CPUs and enforce the exact RAM
  limit in a private `job_<id>/step_<id>` under `/sys/fs/cgroup/memory`. On nodes
  with swap, RAM plus swap must have that same limit. The kernel can page memory
  out, but a 2 GiB step still has 2 GiB in total. A `task_<id>` below the step
  may inherit these limits with hierarchical accounting. Orbit refuses the step
  if it cannot verify the [limits and counters](#slurm-compute-nodes). A job-wide
  limit alone cannot protect the process running the episode. The
  [local Podman Provider](../podman/README.md) still requires cgroup v2.
- **Network.** The login node needs `uv` and the internet to install the engine; compute
  nodes need neither, but must reach the agent's model and every Judge's endpoint,
  directly or through the proxy their environment names. Blocking drops packets on the
  sandbox's private tap, outside gVisor; `allowlist` and `blocklist` use the same seal and
  the Run's proxy through the tunnel. Tasks run without the login node's home, agent
  socket or Slurm credentials.

```toml
[sandbox]
providers = ["slurm"]

[sandbox.slurm]
walltime_minutes = 180
drain_minutes = 10
# queue_timeout_sec = 86400           # optional, omit to wait indefinitely
account = "project-a"                # sbatch --account; none by default
shared_fs_dir = "/scratch/me/orbit"  # on the shared file system; ~/.cache/orbit/slurm
node_local_dir = "/local/$USER"      # each node's own disk's; $SLURM_TMPDIR, else /tmp

[[sandbox.slurm.partitions]]
name = "cpu"
qos = "normal"
max_cpus = 64
max_memory_mb = 262144

[[sandbox.slurm.partitions]]
name = "gpu"
qos = "normal"
max_cpus = 192
max_memory_mb = 1572864
gpu_model = { name = "NVIDIA H100 80GB HBM3", memory_mb = 81559 }
max_gpus = 8
max_nodes = 2
constraint = "ib"                    # sbatch --constraint; none by default
```

Each entry gives a homogeneous partition's effective per-node limits for its QoS
and the maximum number of nodes per job (`max_nodes`, one by default). See
[placement](#placement-and-waiting) for multi-partition requests. A GPU job requests
whole cards. A CPU step inside it sees none. Jobs use their partition's QoS, constraint
and the configured `account`, where set. `shared_fs_dir` holds the images
prepared for the cluster, the engine, each job's files, snapshots written out and the shared
directories of Sandboxes of several nodes, so it belongs on a shared file system with room,
such as a scratch one, not a home with a small quota. `node_local_dir`, expanded on each
node, is where on the node's own disk each job keeps its Podman store, its images and what
its Sandboxes write. A profile's memory limit is the largest Sandbox that fits its partition
beside the job's overhead, and its CPUs leave Orbit its own. The step receives exactly
the Task's memory. A Sandbox that fits beside what runs starts. One that must wait
for a running Sandbox to end gets `ProviderCapacityError`. Orbit refuses a Sandbox
larger than the job. `sandbox_id` is
the job ID and the Sandbox's index in the job; the allocation records the compute node, or
every node, and the runtime.

**Wall time.** A job ends at its `walltime_minutes`, within the QoS's limit, even when Orbit
is lost. Orbit in the job takes the job's end from Slurm's `SLURM_JOB_END_TIME`, or its
start and wall time, and keeps `drain_minutes` of it to save a solver and write it out. Each
profile holds a Sandbox for `walltime_minutes` less `drain_minutes` at most, so a Run whose
verifier's limit is longer is refused before anything is prepared. A Sandbox starts only
while the deadline leaves the time its request names, a verifier's limit, or five minutes
for a solver. A solver whose turn the deadline cuts, or whose job would not last the
verifier after it, is saved and written out to `snapshots` in the cache: the Provider raises
`SandboxHandOff`, the job's Orbit exits, and the episode's next job boots from the snapshot
and goes on ([Moves](../../../../../../../docs/specs/episode-protocol.md#moves)). Where Slurm
ends a job itself, at its wall time, by preemption or as its node fails, what the job held
since its last snapshot written out is lost.

**Snapshots** keep each node's prepared image and a gVisor filesystem checkpoint
in its own store ([Snapshots](../README.md#snapshots)). A verifier booted from one
and the next turn's solver restore their own writable copies on the node.
A separate verifier mounts only the solver's candidate volumes. A
[validation round](../../../../../../../docs/specs/episode-protocol.md#validation-rounds)
normally stays in the job. By default the snapshot stays on the node,
so nothing waits in the queue again. The cost is that the job holds the larger of its
solver and verifier for its whole life: a solver of one GPU for eight hours, verified on
eight GPUs for one, holds eight for nine hours. A snapshot the Run keeps
(`sandbox_retention.solver = "snapshot"`) is written out as it is saved, since the job's
stores end with the episode; `orbit sandbox list` lists those in the cache, with `--config`
naming a Run configuration that sets another `shared_fs_dir`, and `orbit sandbox destroy
slurm:<allocation>/<index>` removes one. Slurm keeps no running Sandbox: a moved solver that
`keep` asks for is kept as its written-out snapshot.

To confirm a site, run the tests from inside a job of it, on the job's first node, as a
job's script runs: `ORBIT_TEST_SLURM_CONFIG=run.toml uv run pytest -m needs_slurm tests`;
the tests of [several nodes](#slurm-nodes) need a job of two.

### Slurm nodes

A Sandbox of several [nodes](../../../../../../../docs/specs/task-authoring.md#nodes) runs one
gVisor container on each, from the same image; node `k` is the job's `k`-th node, and
commands and files go to node 0. Every node gets the Task's resources, its account's sudo,
the Gateway tunnel and, while sealed, the egress relay and the seal, so every node has the
network its Task asks for.

- **Network.** The nodes share a network of their own, `10.214.0.0/24`, node `k` at
  `10.214.0.<k+1>` on an interface `peers`, with `/etc/hosts` naming each `node<k>`
  ([`cluster/worker.py`](worker.py)). It runs over WireGuard between routers that
  only the worker enters, which forward from the Sandbox only to the nodes' addresses, so
  nothing reaches a node's uplink. Through pasta it carries 0.1 to 0.3 GB/s, enough to
  rendezvous and bootstrap.
- **InfiniBand.** A node's container gets the verbs devices of HCAs with an active
  InfiniBand port, none of an Ethernet one, nor `rdma_cm`, `umad` or `issm`, and runs with
  gVisor's RDMA proxy (`--rdmaproxy`) where it has any; every container gets unlimited
  locked memory.
  InfiniBand traffic passes no network filter of the nodes; its boundary is the fabric's
  partition, which the site sets. A container that Docker starts in the Sandbox reaches the
  node's GPUs and InfiniBand when it is given their devices (`--device /dev/nvidia<k>`,
  `/dev/nvidiactl`, `/dev/nvidia-uvm` and `/dev/infiniband/uverbs<k>`), the driver's
  libraries (`libcuda.so.*` and `libnvidia-*.so.*` from `/usr/lib/x86_64-linux-gnu`), the
  host network and the Sandbox's own `/sys` (`-v /sys:/sys:ro`), without which NCCL finds
  no place for the HCA (`Could not find NET with id 0`).
- **Variables.** Every command on a node gets `ORBIT_NODES`, `ORBIT_NODE_RANK`,
  `NCCL_SOCKET_IFNAME` and `GLOO_SOCKET_IFNAME` naming `peers` and, where every node has
  InfiniBand, `NCCL_NET=IB`, so NCCL's fallback to sockets is an error rather than a slow
  job. A command's own variables override them.
- **ssh.** The nodes reach one another with `ssh node<k>`, as nodes of a cluster do. The
  framework layer of a Task one of whose Sandboxes spans several nodes adds Orbit's static
  OpenSSH at `/opt/orbit-ssh`, from
  [`orbit-multinode-ssh`](../../../../../../../images/framework/multinode-ssh/Dockerfile), and
  [`guestd/nodes.py`](../../guestd/nodes.py) starts sshd on each node's `peers` address and
  gives root and the agent account keys that work on every node. A session gets the
  container's variables, its node's and, while sealed, its relay's proxy variables.
- **`/shared`** is a directory of the Sandbox on the cluster's shared file system, which
  every node mounts there and gVisor shows as the agent account's. It is outside every
  node's `storage_mb`: `df /shared` shows the cluster's file system, of whatever size and
  quota the site gives it. It is as slow as that file system, so a venv or a build belongs
  on a node's own disk, and a file another node creates may take 10 to 25 s to appear,
  though edits, renames and deletions show at once. A snapshot keeps it as it is: a verifier
  booted from the snapshot mounts it read-only on every node, and any other Sandbox booted
  from it gets a copy of its own.
- **Snapshots** restore node `k` from node `k`'s checkpoint. A separate verifier
  gets node 0's artifacts.

Measured on two nodes of eight H100s each, gVisor's containers on this network all-reduced
1 GiB with NCCL at 421.7 GB/s against 442.2 GB/s on the bare nodes, and trained a model
with DDP at the bare nodes' speed. Compute nodes need, for a Sandbox of several nodes, the
kernel's WireGuard module ([Slurm compute nodes](#slurm-compute-nodes)).

### Slurm writable storage

Each node of a Sandbox has a disk of its own, as a rootless `docker:gvisor` Sandbox has
([Docker writable storage](../docker/README.md#docker-writable-storage)): ptq serves a directory of the job's
store, run by the Sandbox's step in Podman's namespace
([`cluster/worker.py`](worker.py)). gVisor overlays the root and every volume; a
container engine's storage is a plain directory of the disk, and `/shared` and `/dev/shm`
are outside it. A job refuses a `node_local_dir` without a block map (FIEMAP), as on tmpfs.

Each snapshot stores the filesystem changes since the initial image, including
sparse files and deletions. The next Sandbox can reuse space from a deleted or
truncated file. Each node measures live bytes above its own initial disk usage.
Plan local space for the running disk, any snapshots still in use and the new
checkpoint while it is saved. Each volume candidate also has a separate export
for verifiers on another image. Unreferenced generations are collected.
The shared cache must support hard links to publish completed snapshot archives
without overwriting an existing generation.

## PBS Professional and Spectrum LSF

Run Orbit on the submit host with `providers = ["pbs"]` or `["lsf"]` under `[sandbox]`. As
on Slurm, each episode runs in a batch job of its own, which the submit host sizes for it,
and Orbit runs the episode in the job, on its one node; images are prepared in batch jobs;
the solver and verifiers run in rootless gVisor. A job holds one compute node or a share of
one. The Task does not need a workload manager's commands or a site name.

Describe a site's queues in preference order. A PBS site of ARM64 nodes of four GB200s
each, which one queue shares one GPU at a time and another gives whole, for example:

```toml
[sandbox]
providers = ["pbs"]

[sandbox.pbs]
architecture = "arm64"
shared_fs_dir = "/shared/${USER}/orbit"
node_local_dir = "/tmp"
build_queue = "gpu-share"
build_gpus = 1

[[sandbox.pbs.partitions]]
name = "gpu-share"
max_cpus = 36
max_memory_mb = 221184
gpu_model = { name = "NVIDIA GB200" }
min_gpus = 1
max_gpus = 1
chunk_resources = ["ngpus"]

[[sandbox.pbs.partitions]]
name = "gpu-node"
max_cpus = 144
max_memory_mb = 884736
gpu_model = { name = "NVIDIA GB200" }
max_gpus = 4
chunk_resources = []
```

A job of no GPU or one goes to `gpu-share` and requests `select=1:ngpus=1`; a larger one, up
to four GPUs, goes to `gpu-node` and requests `select=1`, and the queue assigns the node's
four GPUs. Builds use one GPU in `gpu-share`. Run `uv run orbit prepare TASK --config
run.toml` before `uv run orbit run TASK --agent oracle --config run.toml`. The Task image
and any binaries it installs must run on ARM64. An LSF site of one CPU queue:

```toml
[sandbox]
providers = ["lsf"]

[sandbox.lsf]
shared_fs_dir = "/shared/home/me/orbit"
# account = "project"     # bsub -P (qsub -A on PBS)
build_queue = "cpu"

[[sandbox.lsf.partitions]]
name = "cpu"
max_cpus = 32
max_memory_mb = 65536
```

`shared_fs_dir` must resolve to the same path on the submit and compute nodes. Each queue
declares its effective per-job CPU, memory and whole-GPU capacity. PBS `chunk_resources`
names which of `ncpus`, `mem` and `ngpus` appear in the select chunk; leave out those the
queue supplies itself, and the job holds, and Orbit admits Sandboxes to, the queue's whole
of each one left out. `min_gpus` declares GPUs the queue charges even a CPU-only job. Set
`build_queue` and `build_gpus` when builds need a particular queue or GPU reservation, and
`podman` to the site's own Podman where a job must run it rather than Orbit's. LSF uses
one-host placement, and its jobs get none of the submit host's environment (`bsub -env
none`).

The submit host needs the workload manager's commands. Each compute node needs Python 3.9 or
newer and `newuidmap` and `newgidmap` (setuid root or with file capabilities) with a
subordinate UID and GID range for the account. Both `/etc/subuid` and `/etc/subgid` can
name the account by its numeric UID, including for SSSD accounts absent from `/etc/passwd`.
Where the job's cgroup v2 hierarchy is delegated to the job's account, with the
memory and CPU controllers, Orbit moves its own process into a cgroup of its own below the
job's, `orbit-engine`, and gives the worker another, `orbit-sandboxes`, where it holds each
Sandbox to its CPUs, memory and no swap. GPU jobs also need NVIDIA CDI devices and a driver
Orbit's gVisor build supports. Qualify these in a job of the site's, running the solver and
its snapshot verifier:

```sh
ORBIT_TEST_PBS_CONFIG=run.toml ORBIT_TEST_BATCH_GPUS=1 \
  uv run pytest -q -m needs_pbs tests/integration/test_batch_episodes.py
```

Use four GPUs to exercise the whole-node queue. For LSF, set `ORBIT_TEST_LSF_CONFIG` to the
site's Run TOML and select `-m needs_lsf`.

Where Orbit cannot split the job's cgroup so, it logs why and runs each Sandbox in the job's
own cgroup, pinned to CPUs and GPUs of its own. The Sandbox then has no memory limit of its
own: it shares the job's with Orbit's own process, and can take the 2.5 GiB the job adds for
Orbit and its worker, leaving them short. Only the Sentry's own OOM evidence explains a lost
guest, and the RunLock records `memory_limited = false`. This needs a job that sees only its
own CPUs, and the smallest cgroup v2 `memory.max` on its cgroup or one above it must be the
memory the queue grants the job; on a node with swap, that cgroup also needs
`memory.swap.max = 0` for gVisor to watch its limit. A job that allows neither way is
refused, naming both reasons.

## Kubernetes

Run Orbit where `kubectl` works and the private POSIX claim is mounted at the same
absolute path as in the Pods. Keep the Tasks and Run directory there. For example,
on a queue that accepts bare Pods and provides neither FUSE nor TUN, use the following
Run TOML.

```toml
[sandbox]
providers = ["kubernetes"]

[sandbox.kubernetes]
namespace = "orbit"
shared_claim = "orbit-shared"
shared_fs_dir = "/srv/orbit"
kind = "Pod"                # omit for a Job with one Pod
deviceless = true
# context = "research"

[[sandbox.kubernetes.partitions]]
name = "cpu"
max_cpus = 32
max_memory_mb = 131072
node_selector = { "node-pool" = "cpu" }

[[sandbox.kubernetes.partitions]]
name = "h100"
max_cpus = 64
max_memory_mb = 524288
gpu_model = { name = "NVIDIA H100 80GB HBM3", memory_mb = 81559 }
max_gpus = 8
node_selector = { "node-pool" = "h100" }
```

**Why two containers?** A rootless process often cannot subdivide a Pod's cgroups.
Sharing a single limit lets a busy Sandbox starve Orbit or cause the kernel to kill
the process saving its result. Kubernetes gives each container its own CPU and memory
limits. This also keeps the GPU and the extra permissions for Podman on the Worker.

- **Orbit** runs the episode, Harness and Gateway with 1 CPU, 2048 MiB, no GPU and
  RuntimeDefault seccomp. **Worker** runs rootless Podman and runsc. Its requests and
  limits equal the active Sandbox's CPUs, memory and whole GPUs. For a 2 CPU, 8192 MiB
  solver the Pod needs 3 CPUs and 10240 MiB in total. The Worker checks cgroup v2
  `cpu.max`, `memory.max` and swap. Its limit includes runsc and helpers. Orbit never
  chooses host cores. The kernel schedules within the allowed set, and gVisor still
  shows at least two guest CPUs. Image preparation uses a single Worker.
- Both containers run with the submitter's UID and GID. They share the private claim
  and a local Unix socket for commands and stdio. Keep the claim private to **one
  trusted account**. Both containers can see staged files. Neither the control socket
  nor the claim is mounted into the guest. No Pod needs an API token or `kubectl exec`.
- A Worker serves one Sandbox at a time. Equal CPU, memory and GPU counts reuse the
  local image store with fresh writable state. Different counts require a new Pod.
  Separate verifiers receive the declared artifacts. Snapshot verifiers boot from
  the exported disk. A round preserves the solver snapshot and returns feedback to
  the next solver. A final shared verifier stays in its live solver.
- The submitter needs create, get and delete on the submitted kind. Job mode also
  lists Jobs and Pods. Preflight checks these verbs. Mounting the claim proves
  access to files without reading the PVC object. Use the default worker image or
  specify `worker_image` by digest. Include Python 3, catatonit, Podman, uidmap and
  the networking tools in any replacement. GPU pools also need allocated NVIDIA
  devices, compatible drivers and CDI entries for those devices in the Worker.
- The Pod deadline includes startup and cleanup. Set `walltime_minutes` plus
  `drain_minutes` within the queue limit. A verifier needs one uninterrupted window.
  After a submitter crash rerun `orbit run` with the same Task, settings, runs directory
  and `--run-id`, with resume enabled. Orbit reconnects to a pending job by name and
  reads its published outcome. Explicit cancellation clears the pending marker.
  A failed Pod marked `DisruptionTarget` with reason `PreemptionByScheduler` can
  [recover a submission](#recovering-a-submission) if Orbit observes its terminal
  status before deletion. Disappearance alone follows the Run's ordinary retry policy.
- The Worker uses disk-backed `emptyDir` for the Podman store, on a local filesystem
  supporting FIEMAP. The `ephemeral-storage` request covers loaded images, Sandbox
  disks and up to two overlapping saves, including a volume export per save on
  Workers with FUSE. Orbit adds 20% for staging and filesystem overhead. A kubelet
  storage limit can evict the entire Pod. Sandbox storage is enforced separately
  so a write past the budget gets ENOSPC and the task can delete files and continue.

### Workers without device mounts

With `deviceless = true`, the Worker needs user and network namespaces, veth,
`ip`, `nsenter`, `unshare`, `passt` and permission to run with Unconfined seccomp.
AppArmor follows the site default. A site denying these operations cannot use this
path. Orbit never requests a privileged container or changes node policy.
The local link allows public IPv4 and DNS when open. Use an approved resolver
that does not expose internal Service names. Network controls stay in the Worker.

runsc limits each writable overlay independently. Orbit therefore keeps image
`VOLUME` paths and artifact directories in one root overlay, including on restore.
A separate verifier gets copied artifacts. Independently layered volume snapshots
and nested container storage require the device-backed path.

### Workers with device mounts (default)

Use an existing `runtime_class` supplying `/dev/fuse` and `/dev/net/tun` where available.
This path uses ptq for a single budget across independent layers and supports volume
views. It needs unprivileged user namespaces and permits Unconfined seccomp and
AppArmor on the Worker. Both paths use the same container limits and control protocol.

Check the cluster from the submitter with the Run TOML its episodes use.

```sh
ORBIT_TEST_KUBERNETES_CONFIG=/path/to/run.toml \
  uv run pytest -m needs_kubernetes tests/integration/test_kubernetes_episodes.py
```

For individual checks in `tests/conformance/test_provider_cluster.py`, run pytest
in the Orbit container of a matching allocation. Set `ORBIT_TEST_KUBERNETES_CONFIG`
to the mounted Run TOML. Prepare the base image from the submitter first.

## Slurm compute nodes

Every compute node needs, for the account that runs Orbit: Python 3.9 or newer;
`newuidmap` and `newgidmap` (setuid root or with file capabilities), with a range of
subordinate uids and gids of the account's own;
iproute2; the kernel's WireGuard module for a Sandbox of several nodes; and Slurm's
`task/cgroup` plugin holding each step to its CPUs (`ConstrainCores`) and memory
(`ConstrainRAMSpace`). On v2 each step also needs `memory.swap.max=0`
(`ConstrainSwapSpace`, `AllowedSwapSpace=0`).
On v1, the step's `memory.limit_in_bytes` and the task's `hierarchical_memory_limit`
in `memory.stat` must equal the requested bytes. With swap enabled, the same
check applies to `memory.memsw.limit_in_bytes` and `hierarchical_memsw_limit`.
Orbit reads the step's live `memory.memsw.usage_in_bytes` so pages moved to swap
still count. Nodes without swap need only the RAM counters.

GPU nodes need the NVIDIA Container Toolkit's CDI specification and a
driver the gVisor build supports (`runsc nvproxy list-supported-drivers`). Podman comes
with Orbit ([Clusters](#clusters)). A site administrator installs the packages and the uid
range once:

```bash
# Debian and Ubuntu
sudo apt-get install -y uidmap iproute2 python3
# RHEL, Rocky and Alma
sudo dnf install -y shadow-utils iproute python3
# 65,536 ids that no other account's range overlaps, the same on every node
sudo usermod --add-subuids 200000-265535 --add-subgids 200000-265535 ACCOUNT
# On GPU nodes
sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml
```

Then `grep ACCOUNT /etc/subuid /etc/subgid` on a node shows the range; a job refuses a node
whose Podman maps the account alone, naming what is missing.
