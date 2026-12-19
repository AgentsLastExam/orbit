# Clusters

[All Providers](../README.md)

On a cluster of Slurm, PBS Professional, Spectrum LSF or Kubernetes, one Provider,
`ClusterProvider`, named by the workload manager, runs each episode in a batch job of its
own; each workload manager's commands are its module's (`cluster/slurm.py`,
`cluster/pbs.py`, `cluster/lsf.py`, `cluster/kubernetes.py`). Orbit runs on a login node,
where the workload manager's commands work, and keeps its files in `shared_fs_dir`, a
directory of the cluster's shared file system that every compute node sees at the same
path; a Run drives that one cluster. The login node starts no Sandbox. Slurm stands for all
four below; [PBS Professional and Spectrum LSF](#pbs-professional-and-spectrum-lsf) and
[Kubernetes](#kubernetes) say what differs.

- **Dispatch** ([`cluster/episodes.py`](episodes.py)). For each attempt of an
  episode, a Run's, a calibration case's or a reverification's, Orbit writes a directory
  below the cache, readable by the account alone, with the episode and the Run's `.env`,
  submits the job and waits for its `outcome.json`: a result, a continuation, which a job
  submitted at once takes up, or an error. The job's Orbit runs the Gateway with the
  `.env`'s credentials; nothing else Orbit starts on the cluster gets them. An attempt
  fails as `env_error`, which `episode_retries` retries, when its job ends without an
  outcome or its first job waits in the queue past `queue_timeout_sec`; a later job waits
  as long as the queue takes. The Run's directory (`--runs-dir`) and its Tasks belong on
  the shared file system. `--concurrency` is how many episodes have a job at once;
  interrupting Orbit cancels them, and `orbit run --run-id` restarts the episodes the
  ledger does not record complete.
- **The job.** Orbit's process on the job's first node runs the episode whole, its
  protocol, Harness and a Gateway on `127.0.0.1`, and holds the job as the allocation of
  every Sandbox of the episode. The login node sizes the job for its episode
  (`ClusterProvider.episode_job`): as many alike nodes as the most its solver or a
  verifier spans, each with room for the largest of them, one at a time, plus 512 MiB for
  the worker and 2048 MiB and a CPU for Orbit's own process. Each Sandbox runs in a job
  step of its own (`srun --exact`), which Slurm holds to its CPUs, memory and GPUs on each
  node; one that asks for no GPU sees none of the job's. As the episode ends, the worker
  removes every node's store; snapshots written out stay.
- **Images** are prepared on the cluster ([`cluster/images.py`](images.py)), once
  per key of what goes into them, each in a job of its own on `build_queue`, by default the
  first partition without GPUs, else the first, of 8 CPUs and 32 GiB at most, which runs the
  engine's own Python for the compute nodes ([`cluster/engine.py`](engine.py)). A
  named image is pinned by its registry's digest and pulled. The job copies each build's
  contexts to `node_local_dir` for Podman's overlay and frees them after that build. Allow
  space for the Task context or the framework and Python contexts together, whichever is
  larger. Podman's Buildah refuses what only BuildKit reads, such as a heredoc in `RUN`. A
  private registry's credentials are those `~/.docker/config.json` saves, so the compute
  nodes must share the account's home for one. A build's `RUN` steps get the node's proxy
  only while no proxy variable holds credentials. The first job of an engine pulls the
  gVisor build `docker:gvisor` runs from GHCR into the cache.
- **Podman** is the static build the [Podman](../podman/README.md#podman) Provider downloads, which the login
  node puts in the cache with the engine and every job runs with Orbit's own configuration
  of it, so a compute node needs no Podman of its own and none of the site's configuration
  of Podman reaches a job. A site whose jobs must run its own Podman names its absolute
  path (`podman`), with pasta and catatonit beside it; a Kubernetes Pod runs the Podman its
  worker image carries.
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
queue_timeout_sec = 900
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

Each partition entry gives a homogeneous partition's effective per-node limits for its QoS,
and how many of its nodes one job may span (`max_nodes`, one by default). An episode without
GPUs runs in a job of the first entry without GPUs, where the cluster has one; one whose
solver or verifier needs GPUs in a job of the first matching GPU entry, as whole cards,
where a verifier without GPUs runs too and sees none. Every job goes to its partition's QoS
and `constraint` and the configured `account`, where set. `shared_fs_dir` holds the images
prepared for the cluster, the engine, each job's files, snapshots written out and the shared
directories of Sandboxes of several nodes, so it belongs on a shared file system with room,
such as a scratch one, not a home with a small quota. `node_local_dir`, expanded on each
node, is where on the node's own disk each job keeps its Podman store, its images and what
its Sandboxes write. A profile's memory limit is the largest Sandbox that fits its partition
beside the job's overhead, and its CPUs leave Orbit its own; a Sandbox's step gets the
Task's memory, what `docker:gvisor` adds for the Sentry and 32 MiB. Within the job, a
Sandbox that fits beside what runs starts, one that only waits for what runs beside it to
end gets `ProviderCapacityError`, and one larger than the job is refused. `sandbox_id` is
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

**Snapshots** are the stopped container committed to the job's store on its node, each
node's to its own ([Snapshots](../README.md#snapshots)). The verifier booted from one, a [validation
round](../../../../../../../docs/specs/episode-protocol.md#validation-rounds)'s, the next
turn's solver and a separate verifier start in steps of the same job, so nothing is copied
and nothing waits in the queue again. The cost is that the job holds the larger of its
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
- **Snapshots** commit every node to its own store, and node `k` of a Sandbox booted from
  one starts from node `k`'s commit; a separate verifier gets node 0's artifacts.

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

### PBS Professional and Spectrum LSF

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

### Kubernetes

Run Orbit with `providers = ["kubernetes"]` on a host whose `kubectl` reaches the cluster.
Each episode and each image preparation runs on one node. By default Orbit submits a
Job with one worker Pod. Set `kind = "Pod"` to submit that Pod directly on sites that
do not accept Jobs. Both use `orbit-kubernetes-worker` at the engine's
version unless `worker_image` names another, and the Sandboxes in rootless gVisor. The Pod
runs with the submitting account's UID and GID.

```toml
[sandbox]
providers = ["kubernetes"]

[sandbox.kubernetes]
namespace = "orbit"
shared_claim = "orbit-shared"
shared_fs_dir = "/srv/orbit"
runtime_class = "orbit-worker"
# context = "research"     # kubectl --context; by default its current one

[[sandbox.kubernetes.partitions]]
name = "h100"
max_cpus = 64
max_memory_mb = 524288
gpu_model = { name = "NVIDIA H100 80GB HBM3", memory_mb = 81559 }
max_gpus = 8
node_selector = { "node-pool" = "h100" }
```

- **Pools.** Each partition is a node pool, picked by its `node_selector`, with what one Pod
  may hold of one node. The Pod requests, and is limited to, its episode's CPUs, memory and
  whole GPUs (`nvidia.com/gpu`). Under the kubelet's static CPU manager policy
  (`cpuManagerPolicy: static`) the Pod has CPUs of its own, and the worker pins each Sandbox
  to its share of them; otherwise the Pod sees every CPU of the node, and each Sandbox is
  held to its share by its CPU quota, whose CPUs its programs count (2 at least, gVisor's
  minimum).
- **Disk.** The Pod requests `ephemeral-storage` for its images and every Sandbox's
  `storage_mb` and sets no limit: past one the kubelet evicts the Pod, while a Sandbox past
  its `storage_mb` gets ENOSPC from its own disk and goes on. An evicted Pod's episode fails
  with the kubelet's reason, such as `EVICTED: The node was low on resource:
  ephemeral-storage`. The Podman store is an `emptyDir` at `node_local_dir` (`/scratch`) on
  the node's disk, which needs a block map, as ext4, XFS and Btrfs have: a kubelet
  directory on tmpfs, like an `emptyDir` of `medium: Memory`, fails the worker's FIEMAP
  check.
- **Shared volume.** `shared_claim` is a PersistentVolumeClaim of a POSIX file system that
  every Pod mounts at `shared_fs_dir`, where the submitting host sees it too; the Run's
  directory and its Tasks belong on it. A Pod sees no registry credentials, so a Task image
  from a private registry is not supported.
- **Access.** The account that runs Orbit needs `create`, `get`, `list` and `delete` on Jobs,
  `list` on Pods and `get` on the claim. For direct Pods it needs only `create`, `get` and
  `delete` on Pods and `get` on the claim. A Pod gets no service account token. A Sandbox of
  an `open` Task normally reaches what its Pod reaches. The deviceless network below
  allows only public IPv4 destinations and DNS through the configured resolver.
- **Wall time.** The Pod's `activeDeadlineSeconds` is `walltime_minutes` and
  `drain_minutes`, as it runs from before the worker image is pulled. A Job whose node is
  lost ends its episode once the Job controller fails it. Direct Pods have no Job
  controller or automatic Job expiry. Orbit deletes the Pod when the run ends.

#### Workers without device mounts

For either kind, omit `runtime_class` and set `deviceless = true` in
`[sandbox.kubernetes]` where Pods have neither `/dev/fuse` nor `/dev/net/tun`. This uses
the same worker, shared claim, image preparation and snapshot flow. The worker still
needs unprivileged user and network namespaces, veth pairs, unconfined seccomp and
AppArmor, and a local store with FIEMAP. Custom worker images must supply `ip`,
`unshare`, `nsenter` and `passt`. gVisor limits each writable overlay individually.
Nested container storage needs ptq and is unavailable in this mode.

With a read-only cgroup v2 mount the worker verifies the Pod's effective memory limit
and requires zero swap on hosts with swap. The Sandboxes share that limit with Orbit
and report `memory_limited = false`. If the kubelet provides only a CPU quota, Orbit
checks it against the request and pins disjoint CPU sets within the Pod. Other Pods
may use the same CPUs.

#### Workers with device mounts (default)

The worker needs nested user namespaces for rootless Podman, a writable cgroup v2 tree in
which it holds each Sandbox to its share of the Pod, `/dev/net/tun` and `/dev/fuse`. Orbit
runs the Pod with seccomp and AppArmor unconfined, and the nodes must allow unprivileged
user namespaces (on Ubuntu, `kernel.apparmor_restrict_unprivileged_userns=0`). The rest is a
RuntimeClass: a containerd 2.1 or later runtime handler with a writable cgroup and a base
spec that adds the two devices, without the default spec's limit of 1024 open files, which
a Sandbox's gVisor exhausts. On each node:

```sh
ctr oci spec | jq '
  del(.process.rlimits)
  | .linux.devices += [
    {path: "/dev/fuse", type: "c", major: 10, minor: 229, fileMode: 438},
    {path: "/dev/net/tun", type: "c", major: 10, minor: 200, fileMode: 438}]
  | .linux.resources.devices += [
    {allow: true, type: "c", major: 10, minor: 229, access: "rwm"},
    {allow: true, type: "c", major: 10, minor: 200, access: "rwm"}]' \
  | sudo tee /etc/containerd/orbit-worker.json >/dev/null
sudo tee -a /etc/containerd/config.toml >/dev/null <<'EOF'
[plugins.'io.containerd.cri.v1.runtime'.containerd.runtimes.orbit-worker]
  runtime_type = "io.containerd.runc.v2"
  base_runtime_spec = "/etc/containerd/orbit-worker.json"
  cgroup_writable = true
  [plugins.'io.containerd.cri.v1.runtime'.containerd.runtimes.orbit-worker.options]
    SystemdCgroup = true
EOF
sudo systemctl restart containerd
```

and once for the cluster:

```sh
kubectl apply -f - <<'EOF'
apiVersion: node.k8s.io/v1
kind: RuntimeClass
metadata: {name: orbit-worker}
handler: orbit-worker
EOF
```

GPU nodes also need the NVIDIA device plugin and Container Toolkit, which put a Pod's GPUs,
their driver libraries and `nvidia-smi` in its worker container; a driver Orbit's gVisor
supports (`runsc nvproxy list-supported-drivers`); and the node's CDI specification
(`nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml`) in the worker container, as Podman
gives each Sandbox its GPUs by UUID: add a read-only bind of `/etc/cdi` to the base spec's
`mounts`.

Check a cluster from the submitting host with the Run TOML its episodes use:

```sh
ORBIT_TEST_KUBERNETES_CONFIG=/path/to/run.toml \
  uv run pytest -m needs_kubernetes tests/integration/test_kubernetes_episodes.py
```

The conformance suite, `tests/conformance/test_provider_cluster.py`, runs in a Pod like a
Job's, as its one process, with `ORBIT_KUBERNETES_JOB`, `ORBIT_KUBERNETES_QUEUE` and
`ORBIT_TEST_KUBERNETES_CONFIG` set and the checkout mounted at its path; its base image is
prepared from the submitting host first, as a Pod submits no Job.

### Slurm compute nodes

Every compute node needs, for the account that runs Orbit: Python 3.9 or newer;
`newuidmap` and `newgidmap` (setuid root or with file capabilities), with a range of
subordinate uids and gids of the account's own;
iproute2; the kernel's WireGuard module for a Sandbox of several nodes; and Slurm's cgroup
v2 task plugin holding each step to its CPUs
(`ConstrainCores`), its memory (`ConstrainRAMSpace`) and no swap (`ConstrainSwapSpace`,
`AllowedSwapSpace=0`). GPU nodes need the NVIDIA Container Toolkit's CDI specification and a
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
