# Cluster Provider: problems and decisions

How this Provider works is in the Providers README: [Clusters](README.md#clusters), a
Sandbox of several nodes in [Slurm nodes](README.md#slurm-nodes) and its disk in [Slurm
writable storage](README.md#slurm-writable-storage). This file records the problems
peculiar to clusters and what we decided. Unless an entry says otherwise, measurements were
made on Slurm clusters' compute nodes with rootless Podman 4.9.3 on Linux 6.8, in November
2026.

## One Provider for every workload manager

**Decision.** One Provider, `ClusterProvider`, serves Slurm, PBS, LSF and Kubernetes, named
by the one a Run's configuration selects (`slurm`, `pbs`, `lsf`, `kubernetes`): everything
but a job's commands and how a Sandbox is held to its share of the job is the same on each.
A workload manager's module (`slurm.py`, `pbs.py`, `lsf.py`, `kubernetes.py`) submits,
watches, finds and cancels a job. Slurm holds each Sandbox in a job step. On PBS and
LSF, `delegated.py` and `delegated_worker.py` split the job's cgroup where permitted.
Kubernetes gives the Worker a container of its own. A configuration names common
settings and adds those of its workload manager, such as Slurm's `qos` and PBS's
`chunk_resources`. Orbit runs `runsc` under rootless Podman, as Ubuntu 24.04's AppArmor forbids an
unconfined program a user namespace of its own, and Podman makes one.

## Orbit ships Podman to the nodes

**Problem.** A cluster's compute nodes may have no Podman, and where they have one, its
version and the site's configuration of it are the site's: Podman 4.9.3 refused a long
runroot and shared one lock among every Podman of the account
([`podman/AGENTS.md`](../podman/AGENTS.md)).

**Decision.** The login node downloads the static build the Podman Provider runs
(`static_podman.py`) into the cache with the engine, and every job runs it with Orbit's own
configuration of it, which the job's directory holds (`podman.json`): a node then needs only
the ID mappers and the account's subordinate IDs, which no download gives, and each
node runs a pinned Podman build. A site that must run its own names it
(`podman`), and a Kubernetes Pod runs the one its worker image carries and configures.
- Podman 6 dropped cgroup v1. Slurm stages both builds because a login node can
  differ from its compute nodes, which may be offline. Select by the memory
  controller inside each worker. Podman 5 looks for policy.json under HOME, so
  scope its private home to Podman commands and preserve Docker registry lookup.
- Static Podman looks up an account in `/etc/passwd`, which can omit SSSD accounts.
  Where only the numeric UID names both subordinate ranges, the worker gives Podman
  that UID as `USER` for Podman alone. Each node still expands `$USER` in storage paths
  with the login name and checks both mappings in Podman's namespace.
- The build has no AppArmor profile, so under Ubuntu 24.04's restriction its first command
  fails to make the user namespace (`failed to reexec`) and the next makes it; the worker
  runs it again once, as the Podman Provider does.
- It carries pasta and no slirp4netns, which Podman 6 dropped, so a Sandbox's network is
  pasta's, with `--no-map-gw`, as the Podman Provider's: the node's loopback stays out of
  its reach, as slirp4netns's `allow_host_loopback=false` kept it.

## The episode runs in its job

**Decision.** A Run is driven from a login node of the one cluster it uses; joining clusters
or other machines is not this Provider's. Each episode runs in a batch job of its own: the
login node's Orbit submits it and waits for its result, and Orbit's process in the job, on
its first node, runs the protocol, Harness and Gateway until completion or handoff. No
control channel from the login node into the job is needed, nor its latency over the shared
file system.

Outside Kubernetes the job's worker is a child process of Orbit's. It changes its
environment and its signal handling, blocks as it waits, and alone holds the stores until
Orbit closes the job's allocation. Orbit keeps the Host's credentials out of the environment
of every process it starts on the cluster. Both `sbatch` and `srun` hand the environment
they are given to the job's processes. The checkout may hold credentials for several
search services. Include only explicitly selected search keys in the private episode
credential file, since the job runs the Gateway for just that Run.

## Scheduler and resource boundaries

A fixed first partition can leave a job queued beside idle nodes. Keep one submission,
one allocation and one cancellation. Group only compatible Slurm flags or Kubernetes
pool selectors. On mixed sites require explicit permission to borrow GPU nodes for CPU
jobs. A queue wait spends no agent time. Leave it unlimited unless configured.

Keep the Task limit identical in the Sandbox step, delegated cgroup and Worker. Runtime
overhead counts inside it. Reserve management resources separately. The PBS and LSF
fallback reports the shared limit in the RunLock. See the [comparison](README.md#cluster-comparison).

## Stage the runtime on local disk

**Problem.** Creating thousands of Python files on a shared claim took about 40 minutes
on a cold prepare. The builder also copied the framework tree from the claim per image.

**Decision.** Publish each compressed runtime and its checksum together by rename
under the existing input lock. The staged worker verifies the archive on local disk.
The job replaces itself with the unpacked Python so PBS and LSF can still move the
sole engine process out of the parent cgroup. Preserve the executable path checked
by submitters that reconstruct the Kubernetes command. Keep framework inputs local
to a single builder and share them across concurrent recipes.

## Images are prepared on the cluster

A build queue may have no GPU of a model required at execution time. Route standalone
preparation by image kind and platform, leaving allocation checks to the builder.
Keep the full selection before preparing any image for an episode.

**Problem.** A cluster's login nodes may have no Docker, no Podman and no subordinate ID
range for the account, so no container runs there.

**Decision.** Reuse one builder per preparation pass until its wall time runs short.
A single node-local Podman store keeps intermediate layers. Separate processes own
the working directories, contexts and build secrets. Only the submitter publishes
the archive under the cache lock, so a cancelled worker cannot replace a newer image.
Keep the concurrency bound independent of episode count. See [sizing](README.md#sizing-image-builds-for-a-run).

Podman's Buildah takes
what the framework layer uses but not what only BuildKit reads, such as a heredoc in `RUN`;
none of about 50 Tasks' Dockerfiles used one. A tag is pinned by digest before the image's
key is taken, since the cache keeps an image by its key and a moved tag is another image.

**Problem.** Podman 6 mounts an overlay over each build context. On PBS the kernel
rejected a lower directory on Lustre, even with Podman's store on the node's disk.

**Decision.** A preparation job copies each build's inputs to the node's disk, keeping
symlinks intact. It releases each Task context before using the builder's framework and
named Python contexts. A failure to stage the inputs belongs to the cluster.

**Problem.** On a PBS node that reaches package mirrors only through a proxy, the
framework build could not install packages. Podman takes its build default from the
same `http_proxy = false` that keeps the node's proxy out of a Sandbox.

**Decision.** Set `--http-proxy` explicitly for both builds. Allow the node's proxies
only when none carries credentials. Registry pulls still use the node's environment.

**Problem.** A Task build may need a credential on the compute node. A scheduler can
log the submission environment, and a Dockerfile can print its inputs to the job log.

**Decision.** The job directory holds each approved secret in a private file outside the
build contexts. The worker gives Podman these files by `--secret` for the Task build
alone, suppresses that build's output and removes the files before framing. The submitter
also removes them on exit, including cancellation while the job is queued.

## NFS hides a file another machine just made

**Problem.** A cluster's home is often NFS, whose client trusts its cached listing of a
directory, so a file another machine just made can be missing to a lookup for up to a
minute: a file a job wrote showed on the login node 20 s later.

**Background.** Opening a directory makes the client read it again: listed first, the file
showed at once.

**Decision.** Every file Orbit waits for in a job's directory is looked up after its
directory is listed, and a preparation job's result, which it writes as it ends, is still
looked for 90 s after the job ends before its absence is a failure.

## A job's deadline and its loss

**Problem.** A site's QoS bounds a job's wall time, often to a few hours, and one QoS may
preempt another's jobs after a grace period (`PreemptMode=REQUEUE`, which cancels Orbit's
`--no-requeue` jobs).

**Decision.** A job's deadline is the end Slurm states in its environment as it starts
(`SLURM_JOB_END_TIME`), else its start and wall time, less `drain_minutes`; the job computes
it, asking Slurm nothing. `--signal` is not used: everything before the save is Orbit's, in
the job, and the end is known exactly from the start, so a signal would only be a second,
later path. A job that Slurm ends first loses its node's store and Orbit's own process.

**Decision.** Single-node Slurm and Kubernetes jobs export submissions by default.
A Run can disable this to save shared storage traffic. Publish the private
continuation only after export and replace it with the next turn after validation. Wait
for the job's late outcome before acting on a confirmed scheduler loss. Stage the durable
submission before queuing each successor so another confirmed loss during startup
can resume it. Repeated preemptions do not reset the agent budget or spend full
episode retries. If there is no successor, read the checkpoint before removing
the job directory and release abandoned exports only after confirmed shutdown.
During a running turn an in-flight request counts against a call limit. If token
usage is uncertain under a token limit, refuse recovery.

## One job holds every Sandbox of its episode

**Decision.** One job serves its episode: the solver and every Sandbox booted from its
snapshots, a validation round's verifier and next solver or a snapshot verifier, start one
at a time from the node's own Podman store, with no copy and no second wait in the queue.
The job is sized for the largest of them and holds that while the episode works there, a
cost accepted for large checkpoints and rounds on a busy queue. No Sandbox gets an
allocation of its own, and the job's allocation ends with the episode: the Provider in the
job never submits a job, so a Sandbox that does not fit beside what runs gets
`ProviderCapacityError`, on which a booted solver waits for room, and one the job would not
last is refused. A Sandbox booted from a snapshot this job saved is the exception: the
snapshot is written out instead, and the episode's next job boots from it
(`SandboxHandOff`). A snapshot an earlier job wrote out that this one would not last is
refused, as a later job would not last it either and the episode would never end.

## Reuse the prepared archive and avoid compression during export

**Problem.** A move writes each node's snapshot, its `podman save` archive and its volume
layers, to the shared file system within `drain_minutes`, and the next job loads it.

**Background.** For a 15.5 GB solver on 8 CPUs, `podman save | gzip -1` took 378 s, as one
gzip process writes 41 MB/s, and its load 321 s; uncompressed, the save took 46 s and the
load 189 s.

**Decision.** Pin the matching prepared archive by hard link while holding the recipe
lock for reading. Each snapshot owns a name even after cache eviction. On contention
or a cache or link failure, save the node's image. Keep that fallback and all writable
layers uncompressed. Loading the prepared archive can take longer, but repeated
validation exports on one allocation avoid writing the base image entirely.

## Slurm holds each Sandbox in a step

**Background.** Compute nodes may run rootless Podman without a delegated user cgroup, but
Slurm limits each step of a job on its own (memory and a cpuset narrowed to the
step), below the job's limit, and a step that asks for no GPU in a GPU job sees none.

**Decision.** The worker, not Orbit, starts each Sandbox's step (`srun --exact`), which
Slurm holds to its resources, bound to threads, since Slurm can give a request of one CPU
both hardware threads of a core. runsc runs with `--ignore-cgroups` and reads the limit of
the nearest cgroup above it that has a `memory.max` (Orbit's `--enclosing-cgroup`), without
joining or changing it: with `--ignore-cgroups` alone, one allocating process could take
down the whole Sentry. Where that cgroup has a CPU quota, as a delegated job's Sandbox's
does, the Sandbox counts its quota's CPUs; otherwise its affinity's. Each job has private
XDG, graph, run and temporary directories, and the worker holds Podman's pause namespace
through cleanup, so concurrent jobs of one account end independently. A guest session's step
on another node is unbuffered, as `srun` otherwise passes output on at newlines, which a
binary protocol's frames need not hold.

On v1, verify the exact Slurm step's local RAM limit and the task's effective
limit. With a child task cgroup, require hierarchical accounting. Read usage
across the step but reclaimable file cache from the task, since v1 reports
`active_file` and `inactive_file` locally and we launch one task per node.
On a host with swap, also require both the local and effective RAM plus swap
limits to match the request. Paging can lower resident usage while the step
still owns the pages. Give runsc the step's live `memory.memsw.usage_in_bytes`
and `memory.memsw.limit_in_bytes` through private symlinks in the store.
Use the RAM counters alone on swap-free nodes. Keep v2's zero swap requirement.
Slurm still owns the cgroup. Read `oom_kill` from
`memory.oom_control`, since a charge failure alone does not imply a kill.

## A job's store outlives it

**Problem.** Jobs' stores on a node's own disk outlived them, 88 on two nodes: Podman sets
an empty store up again at its path as `podman unshare` exits, Python ends at once on the
SIGTERM Slurm sends a cancelled or preempted job, and a job Slurm kills at its wall time, or
whose node goes down, cleans up nothing.

**Decision.** The worker removes what Podman left after its release, turns SIGTERM into an
exit so that its cleanup runs, and, as it starts, removes the stores on its node of this
account's jobs that have ended, which each store names in its `job` file. The step that
holds another node's store removes it once the job is stopped, or, when the worker fails,
once a file it polls releases it, since `srun` turns a SIGTERM into SIGKILL for its tasks; a
store's directory that comes back empty, naming no job, is removed by a later job once it is
ten minutes old.

## A site's epilog writes as root into the job's directory

**Problem.** A site's epilog may write each GPU job's statistics as root into a directory
beside the job's Slurm output file, or into its working directory. In the job's directory on
the shared file system, the account could not remove that directory, and so not the job's
directory (`PermissionError`), after any GPU job.

**Decision.** A job's Slurm working directory and output file are on the node's `/tmp`
(`/tmp/orbit-<account>.out`, which stays empty, as the job's command writes its own log),
and Slurm's own messages about the job, such as its cancellation at its wall time, reach
`job.log` as its error file.

## A Sandbox's `/dev/shm`

**Problem.** Podman gives a container a 64 MiB `/dev/shm` whatever its memory, in which
PyTorch's DataLoader with 8 workers dies at its first batch.

**Background.** Podman's `--shm-size` makes it a tmpfs on the node bound into the container,
which runsc reaches through its gofer, its pages charged to the step's cgroup. A POSIX
semaphore there wakes a process that opened it by name only with Orbit's gVisor, which
gives the gofer's file one mappable; without that, a Task that served a model with
SGLang-Omni never became ready. A `--tmpfs`, the Sentry's own, needs no change but passed
less than half as many DataLoader samples (about 2,100 a second against 4,700 on H100
nodes).

**Decision.** A Sandbox's `/dev/shm` is Podman's `--shm-size` of half its Task's memory
([`memory.shm_mb`](../memory.py)), under Orbit's gVisor.

## A Sandbox's processes keep `oom_score_adj` 0

**Problem.** Docker gives its gVisor containers an `oom_score_adj` of 500 (`gvisor.FLAGS`).
Under it every process's stub ranks above the Sentry, which stays at 0, for the Host's OOM
killer, and killing a stub frees nothing, as the memory is the Sentry's.

**Background.** With 400 processes of 16 MiB filling a Sandbox, under 500 its Sentry stopped
answering in 12 of 21 runs while the Host's OOM killer went on taking stubs at the step's
limit, so Podman's removal waited without end and the job held its node; under 0 the Host's
OOM killer took the Sentry, the largest process, and the Sandbox ended as
`MemoryExhaustedError`, in 10 of 10. Docker's gVisor Sandboxes filled the same way all
lived, 6 of 6.

**Decision.** A Sandbox's processes keep the 0 they inherit; Docker keeps 500. One process
past the memory still dies alone, to the Sentry's own OOM killer.

## GPUs under Podman

**Decision.** A Sandbox's GPUs are NVIDIA's CDI devices, named by UUID, with
`NVIDIA_VISIBLE_DEVICES=void`, which keeps NVIDIA's hook from adding them a second time.

## A Sandbox's disk

**Problem.** Rootless Podman gives a container no disk of a fixed size (its overlay takes a
size only on xfs, and the account has no loop device), and a volume of Podman's is a
directory of the node's, outside `storage_mb`.

**Decision.** Each node of a Sandbox has a disk of its own: ptq, built and shipped with
Orbit's runsc, serves a directory of the node's store, sized as `storage.disk_mb` sizes
Docker's. The Sandbox's step starts it in Podman's namespace, so the page cache it writes is
the Sandbox's. gVisor overlays the root and every volume with its file store on the disk:
one budget, which `df` shows on each and a write past fails with ENOSPC wherever it lands. A
container engine's storage is a plain directory of the disk, as an inner engine needs one.
- No kernel overlay has a FUSE layer, so a volume's lowers stay on the node's own
  filesystem: a kernel overlay whose upper was on ptq held a descriptor in ptq for every
  file it had seen, until every operation on the disk failed with EMFILE.
- Orbit's gVisor reserves its file store in blocks of 4 MiB, as finer ones cost a FUSE
  round trip each; one large write still passes through ptq, at 2.5 to 3.5 times a plain
  disk's time.
- A Sandbox's step unmounts its disk as it ends, and `Allocation.end` waits ten minutes:
  Linux 6.12's `inode_switch_wbs` worker can hold every unmount on a Host for minutes, while
  on Linux 6.8 a disk unmounted in under a second.
- In a job whose cgroup Orbit could not split, a killed step can leave its disk helper
  running. The supervisor waits for that step's store commands to finish, then removes its
  containers and unmounts its disk before assigning its CPUs and GPUs again.

## Saving a Sandbox

**Problem.** A running Sandbox's snapshot kept its programs' locks: the X server's pid file
named another process's pid in the Sandbox booted from it. And Podman sees none of the files
gVisor's overlays hold, so `podman commit` alone saves nothing the Sandbox wrote.

**Decision.** A save ends the Sandbox's processes as a shutdown does. Rootless
Podman rejects pause on v1, so there the worker calls runsc pause and resume in
Podman's namespace. While paused, `runsc fscheckpoint` saves all the overlays on
disk in one bundle per node. A new container restores that bundle on a private
writable disk over the same prepared image. Its charge is what it holds over
the original boot baseline after the guest releases its reserve and the disk
settles. A save that stacked read-only layers instead would have to keep and pay
for obsolete copies of files on every overwrite.

A separate verifier uses another image. Each candidate therefore also gets a
read-only export for that verifier's private overlay. Restoring the solver uses
the checkpoint alone, so unlinking a restored file can reclaim its space. An
engine's storage moves into the store and is copied on restore because an
overlay would hide the engine's own whiteouts.

## Sandboxes of several nodes run under gVisor

**Decision.** A Sandbox of several nodes runs under gVisor, as one of a single node does,
with gVisor's RDMA proxy (`--rdmaproxy`), not under a runtime that shares the node's kernel:
on H100 nodes gVisor kept up with the bare nodes on InfiniBand ([Slurm
nodes](README.md#slurm-nodes) gives the figures), and Docker nested in a gVisor Sandbox
ran containers on the nodes' network, which it could not under crun or runc, nor rootless:
Slurm's cgroups are read-only to it. Orbit's gVisor makes the RDMA proxy work under
rootless Podman and with a newer rdma-core
([gVisor](../../../../../../../images/runtimes/gvisor/README.md)). A node gives a Sandbox
only the HCAs whose port is InfiniBand: a node's `mlx5_0` may be the Ethernet NIC of the
node's own network, through which RoCE traffic would leave past every filter.

## The nodes' network

**Decision.** The nodes' network is a router namespace on each node, which the Sandbox never
enters, rather than a WireGuard device in the Sandbox's own namespace: a nested-containers
Sandbox's root holds `NET_ADMIN` there, and such a root that routed everything through its
interface to the other nodes still reached only them, the rest refused by the router.
Neither the router's private key nor the nodes' ssh keys are ever on a command line, since
other accounts' jobs share a node and any account reads `/proc/<pid>/cmdline`.
- runsc cannot join a pod's UTS namespace, so the pods share only their network namespace
  and each container sets its own hostname.
- A container in a pod gets the pod's `/dev/shm`, 64 MiB unless the pod names another size,
  not its own `--shm-size`, and NCCL's ranks then failed to make their segments, so the
  Sandbox's pod is made with the Sandbox's size.
- pasta gives the router namespace a copy of the node's address, so two routers on one node
  could not reach each other; a Sandbox's nodes are always distinct.
- The nodes' variables (`ORBIT_NODES`, `ORBIT_NODE_RANK`, NCCL's and Gloo's) are given to
  every command from the current allocation. A restored Sandbox can have fewer
  nodes or no InfiniBand, so it must never inherit `NCCL_NET=IB` or an interface
  from the previous job.

## An agent reaches the other nodes with ssh

**Decision.** An agent starts processes on another node with ssh, through Orbit's own sshd
on each node, rather than through a command of Orbit's own or Slurm's. Asked only to train
on `node0` and `node1`, with nothing said of how, every agent tried reached `node1` first
with `ssh node1`, as people on a cluster do, and `mpirun`, `pdsh` and DeepSpeed use it, so
an agent needs to learn nothing. Slurm's `srun` would hand the agent the job's Slurm
credentials, which reach outside the Sandbox.
- Images have no sshd, so the framework layer of a Task one of whose Sandboxes spans several
  nodes adds a static OpenSSH, as it adds guestd: the image carries it under any runtime and
  Provider, and a snapshot keeps it, where a mount would need each Provider to fetch and
  mount it at every boot, which a remote Provider cannot.
- A session gets the container's variables and its node's through sshd's `SetEnv`, as a
  plain sshd would drop the image's `PATH` (a conda image's `python` was then the system's).

## The nodes share `/shared`

**Decision.** The nodes share `/shared`, a directory of the cache on the cluster's shared
file system, rather than each node holding only its own disk: a program edited on node 0 and
run on node 1 from a stale copy fails without a word, and data copied to every node takes
each node's time. Its costs: on an NFSv3 home, 1000 files of 1 KiB took 3.9 s to write
against 0.03 s on a node's own disk, so a venv or a build belongs on the node's disk, and a
file another node creates appeared on a node already polling for it only after 10 to 25 s,
in gVisor or not, though edits, renames and deletions showed at once. gVisor needed Orbit's
`--shared-mount` to let the agent create files there and to see what other nodes add.
- A snapshot keeps it, and a Sandbox booted from the snapshot that may change it gets a
  copy, so a snapshot stays what every Sandbox booted from it, and a failed move's retry,
  start from; a verifier gets it read-only, so nothing it writes reaches the agent's next
  turn.
- It is outside every node's `storage_mb`: Orbit neither measures it nor ends a Sandbox for
  it, as a cluster's own users meet its quota, not a disk of their node's.

## Ending a guest session

**Problem.** A guest session, guestd's two, the memory watcher's or a node's Gateway tunnel,
is `podman exec` on Orbit's own node and an `srun` step running it on the job's other nodes.
Podman's monitor of the session, conmon, writes the session's exit code to a file as the
session ends; killing the `srun` ends the step and the monitor with it, before that file is
written. `podman stop` then stops the container, but its cleanup waits 5 s for that file and
fails (exit 125), and the save with it: the first save of every Sandbox that reached a
Gateway failed so, at its first validation round, snapshot verifier, separate verifier of
its volumes or move.

**Background.** Podman records a session whose exit file it waited for in vain as ended all
the same, so a second `podman stop` finds no session running and completes the cleanup the
first left undone.

**Decision.** Both of these, rather than either alone:
- The Host ends a session as a command ends: it closes the session's input, which ends the
  guest's end of it, and kills the process only if it still runs 5 s later
  ([`process.end`](../../process.py)). Every session of a saved Sandbox then ended, with
  exit 0, about a second after its input closed, so no save waits on Podman.
- A save whose first `podman stop` fails stops the container once more, which covers an
  `srun` lost any other way. The stop is repeated once only: the first marks every lost
  session, so a second failure has another cause, which it reports.

## PBS and LSF jobs hold the Sandboxes in a delegated cgroup

**Problem.** PBS and LSF start no steps, so the worker must hold each Sandbox to its CPUs,
memory and no swap in a cgroup of its own, in the job's cgroup v2 hierarchy, which the
workload manager must delegate to the job's account. cgroup v2 enables controllers only on a
cgroup that holds no process itself, and the worker kills whatever its subtree holds as it
ends.

**Decision.** Before the worker starts, Orbit moves its own process into a leaf of the job's
cgroup, `orbit-engine`, enables the memory, CPU and, where offered, cpuset controllers on
the job's cgroup, and gives the worker a sibling subtree, `orbit-sandboxes`, rather than
leave Orbit beside the worker or in its subtree: the job's cgroup then holds no process, and
nothing the worker kills is Orbit's. Where the job's cgroup holds another process,
or the account may not write it, see [below](#a-job-whose-cgroup-is-not-delegated).

## A job whose cgroup is not delegated

**Problem.** A PBS site may give the job a cgroup the account cannot write, without the CPU
controller, so every job there was refused.

**Decision.** Where Orbit cannot split the job's cgroup, it falls back by itself, with no
setting, and logs why: each Sandbox runs in the job's own cgroup, pinned to CPUs and GPUs of
its own, and gVisor keeps below the job's memory limit (`--enclosing-cgroup`). That limit
also holds Orbit's own process, which a Sandbox that fills it can leave short. Each Sandbox
records `memory_limited = false`, and only its own Sentry's OOM evidence can explain a guest
loss. The job must see exactly its allocated CPUs, and the smallest memory limit on its
cgroup or one above it must equal its grant; where the node has swap, runsc requires
`memory.swap.max = 0` there. A job that allows neither way is refused with both reasons.

## Kubernetes Jobs hold one Pod

**Decision.** Each episode Pod runs Orbit and its Worker in separate regular
containers. A read-only cgroup mount still gives the Worker an exact CPU quota
and memory limit, and the controller stays outside that limit. Pass commands and
stdio over a Pod-local Unix socket. Only the submitter talks to Kubernetes. Reuse
the Worker for sequential matching Sandboxes. Export the state needed by a
different allocation before publishing the continuation. The sidecar serves a fixed
directory for the Pod. Use the allocation's own name for snapshot handles and disk
layers so a reopened store can save a new generation without reusing its parent's name.

**Decision.** The Pod requests `ephemeral-storage` for its images and its Sandboxes'
`storage_mb` and limits neither it nor its `emptyDir`: past either limit the kubelet evicts
the whole Pod, and the episode with it, while past its own disk a Sandbox gets ENOSPC and
goes on. An eviction ends the episode as a failure that names the kubelet's reason, never as
a preemption.

**Decision.** The wall time is the Pod's `activeDeadlineSeconds`, `walltime_minutes` and
`drain_minutes`, not the Job's: a Job's `startTime` is set as it is created, while its Pod
still waits to be scheduled (measured), so its deadline would count the wait in the queue,
unbounded by default and always unbounded for continuations. A
Pod's runs from before its image is pulled, which the drain covers. A Pod on a lost node
still shows itself running, so a Job's status reads the Job's conditions, which its
controller sets failed, after a Pod that ended: on kind, a Job ended so 352 s after its
node stopped, the default 300 s of the node's taint included.

**Decision.** One public image, `orbit-kubernetes-worker`, serves every account: the Pod
runs as the submitting account's UID and GID, and the image's entrypoint gives that account
an entry and subordinate IDs, as rootless Podman needs, before it runs Orbit.

**Background.** On kind (Kubernetes 1.37, containerd 2.3, runc 1.4, Linux 6.12), with an
earlier single-container RuntimeClass, a containerd handler with `cgroup_writable` and a base spec that adds
`/dev/fuse` and `/dev/net/tun`, and no privileged Pod, the conformance suite passed in a
worker Pod, as did a snapshot-verified episode and a Sandbox whose disk filled.

**Problem.** A scheduler-preempted Pod disappeared in about a second on kind.
The next poll saw only a Job that had exhausted its retry limit.

**Decision.** With recovery enabled, remember the live Pod's UID and scheduler.
Keep them through deletion while one container is still running. An individual
container exit during shutdown does not settle the Pod's cause of death.
If the Pod has disappeared when checking how the workload ended, look up its
scheduler's preemption event. Keep the original failure if the event is missing
or inaccessible. Neither a deletion nor a generic Job failure proves preemption.

## Direct worker Pods

**Problem.** Some queues admit Pods but deny the Jobs API.

**Decision.** Use the same worker Pod spec for both kinds. In direct mode recover the
Pod by name and verify its Orbit label before use or deletion. The submitting process
collects finished Pods because there is no Job controller to expire them.

## Workers without FUSE or TUN

**Decision.** Both submission kinds use the same allocation. With `deviceless` the
worker reuses Podman's overlay and link, seals the link on a failed open and cleans up
the bridge even if the step dies. The Worker checks its own CPU, memory and swap limits
without pinning. On Kubernetes use one size-limited root overlay for every writable
image path so a second volume cannot multiply the storage allowance.

## Check CUDA inside the allocation

A driver version match and a successful device listing can still leave a Sandbox
unable to compute. Run a tiny CUDA kernel on each assigned GPU during startup.
The login machine may have a different driver or no GPU at all.

## Runtime inputs

Copying the entire context to the builder duplicates training data. All cluster managers
use the same build exclusions and read-only worker binds. Batch sites can share several
filesystems. A Kubernetes Pod sees the configured claim, so check the Task and resolved
inputs against that mount before submission. Each worker still checks its own paths
before creating the container.
