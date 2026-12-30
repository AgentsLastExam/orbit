# Providers

Providers turn prepared Task images into Sandboxes. Orbit ships these backends:

| Package | Backend | Prepared input |
|---|---|---|
| [`docker/`](docker/README.md) | local Docker container, or a container on gVisor ([gVisor](docker/README.md#docker-on-gvisor)) | immutable OCI image identity |
| [`podman/`](podman/README.md) | a Linux gVisor container of rootless Podman on this machine, for an account without root or Docker ([Podman](podman/README.md#podman)) | immutable OCI image identity |
| [`cluster/`](cluster/README.md) | a Linux gVisor container on each node a Sandbox spans, in the batch job its episode runs in, on Slurm, PBS Professional, Spectrum LSF or Kubernetes ([Clusters](cluster/README.md#clusters)) | immutable OCI image identity |
| [`qemu/`](qemu/README.md) | QEMU/KVM guest runner | qcow2 disk, or a chain of [layers](qemu/README.md#disk-layers) on one |
| [`firecracker/`](firecracker/README.md) | Linux microVM on Firecracker/KVM | immutable OCI image identity, converted once to an ext4 disk |
| [`daytona/`](daytona/README.md) | Daytona cloud container | immutable OCI image identity, pushed by digest |
| [`gce/`](gce/README.md) | Linux or Windows VM on Google Compute Engine ([GCE](gce/README.md#gce)) | a GCE image made from a qcow2 disk and any build on it ([GCE images](gce/README.md#gce-images)) |
| [`orchard/`](orchard/README.md) | macOS VM on Orchard/Tart | digest-pinned OCI image, or a local image `build.sh` built |
| `fleet/` | a Sandbox of a Docker, Podman, QEMU or Orchard leaf on a Fleet Node ([Fleet](../../../../../../docs/specs/fleet.md)) | each Node prepares its own images |

Each package keeps its Provider and Sandbox in `provider.py`. Beside the packages is what
several Providers share: `runner.py`, the runner container QEMU and Firecracker boot their
guests in; `vm_guest.py`, what a Provider does in a VM through guestd; `tunnel.py`, which
carries the Gateway and the egress proxy into a Sandbox that cannot reach the Host;
`relay.py`, the [egress relay](#egress-relay); and `memory.py`, `storage.py`,
`privileges.py` and `desktop.py`. `firecracker/guest_init.py`, `qemu/ntfs_discard.py` and
`guest_volumes.py` run in a guest or a VM builder and import nothing from the engine.

They implement the `orbit.core.sandbox.Provider` and `Sandbox` contracts: capability
profiles, preflight, image verification, lifecycle, command/file transport, egress changes,
observed identity, resource allocation and optional retention. Harness and episode
protocol code must use those contracts rather than backend-specific methods. The normative
contracts are [Sandbox and image](../../../../../../docs/specs/sandbox-image.md) and
[Security](../../../../../../docs/specs/security.md).

## Runtime inputs

[Docker](docker/README.md), [Podman](podman/README.md) and all four
[cluster providers](cluster/README.md#runtime-inputs) support [read-only Task inputs](../../../../../../docs/specs/task-assets.md#runtime-inputs).
The container host must see the same absolute paths as Orbit.

## Who starts the Sandbox?

A Provider is the interface the episode uses. The **unit of placement** differs.

| Selection | Who places the work | Where the episode runs |
|---|---|---|
| `podman:gvisor` | This account starts a local Sandbox with rootless Podman and gVisor. | The calling process runs the episode here. |
| `fleet` | Orbit's control plane leases each Sandbox on a registered Node. The Node runs a Docker, Podman, QEMU or Orchard leaf. | The caller runs the episode and reaches remote Sandboxes over the Fleet. |
| `slurm`, `pbs`, `lsf` | The site's scheduler allocates a job for an episode attempt. `ClusterProvider` starts Sandboxes inside that allocation. | The job runs the episode and Gateway. A planned move can continue in a new job. |
| [`kubernetes`](cluster/README.md#kubernetes) | A Job or direct Pod gives the Worker its own container. Sequential Sandboxes with matching resources reuse it. | Orbit and the Gateway run in a second container. A resource change moves the episode to a new Pod. |

Local Podman and cluster jobs share [worker operations](cluster/worker.py) and
[image recipes](../image_recipes.py). The allocation, storage lifetime and memory
limits differ. A Fleet Node cannot lend a Podman leaf. Start with
[Host setup](../../../../../../docs/guides/setup.md) to select a path.

## Provider ids and profiles

A Run's `sandbox.providers` and a Node's `--provider` name Providers by id, and a Run gives
each Sandbox the first one listed that serves it
([Provider selection](../../../../../../docs/specs/sandbox-image.md#provider-selection)).
Each Provider states its capability profiles in `profiles()`, compared by
`orbit.core.capability.unmet`, and refuses in `refusals()` what no profile can state:

| Provider id | Starts | GPUs | Snapshots | Container features | Also refuses |
|---|---|---|---|---|---|
| `docker:runc` | Linux containers, on the machine's architecture, under a rootful daemon ([Docker writable storage](docker/README.md#docker-writable-storage)) | the Host's NVIDIA GPUs that `sandbox.docker.gpus` allows, by the models and memory nvidia-smi reports, whole by default, watched when shared ([GPU memory](#gpu-memory)); none without a working nvidia-smi | yes | `raw_sockets` | — |
| `docker:gvisor` | Linux containers, on the machine's architecture | as `docker:runc`'s, limited when shared | yes | `user_namespaces`, `fuse` and `mount`, with `raw_sockets` in one profile and `nested_containers` in another | — |
| `podman:gvisor` | Linux containers on the machine's architecture with pinned CPUs and a private memory limit ([Podman](podman/README.md#podman)) | as `docker:gvisor`'s, among those `sandbox.podman.gpus` allows | yes | as `docker:gvisor`'s | — |
| `slurm`, `pbs`, `lsf`, [`kubernetes`](cluster/README.md#kubernetes) | Linux containers on the cluster's `architecture`, x86-64 by default. Only [Slurm](cluster/README.md#slurm-nodes) can span multiple nodes. | whole GPUs of the partition's model, on each node | yes | as `docker:gvisor`'s | an episode that fits no configured partition, including any verifier booted from the solver's snapshot |
| `firecracker` | Linux containers on x86-64, up to 32 CPUs | none | eight in a row | `perf`, `bpf`, `io_uring`, `raw_sockets`, `user_namespaces`, `mount` | — |
| `qemu` | Linux and Windows VMs on x86-64 | none: no Run or Node setting gives it its VFIO pool | yes | none: a VM takes none | — |
| `gce` | Linux and Windows VMs on x86-64, on Google Compute Engine | T4, L4, A100 40GB and 80GB, RTX PRO 6000 and H100, whole; a Windows VM T4 or L4 only ([GCE machines](gce/README.md#gce-machines)) | yes | none: a VM takes none | CPUs, memory or a GPU count that no on-demand GCE machine holds |
| `orchard` | macOS VMs on arm64 | none | yes | none: a VM takes none | an agent account that is root, or `admin` for an agent without `[agent].sudo` |
| `daytona` (scheduler) | Linux containers on x86-64 | Daytona's, whole | no | `nested_containers`, `fuse`, `io_uring`, `raw_sockets`, `user_namespaces`, `mount` | memory that is not whole GiB; `gpu_types` naming no Daytona GPU type |
| `fleet` (scheduler) | what the leaves lent by its registered Nodes that run this engine's framework start, online or not, read once per Run | as those leaves | as those leaves | as those leaves | as those leaves |

Every profile applies `open`, `block`, `allowlist` and `blocklist`, apart from Orchard's,
which applies the last three only where setup's Softnet is the worker's. A Linux Task's
container is x86-64 unless the Run's cluster names another `architecture`, so a Docker leaf
on an arm64 machine serves none. A Docker leaf reads its GPUs' models and memory once, from
nvidia-smi, so a GPU Task goes to the next listed Provider on a Host whose GPUs it does not
accept or that lack the memory it needs. A Node's profiles are its leaves', each limited to
the CPUs and memory the Node lends in all. A Node lends Docker or Podman, QEMU and Orchard.

`docker:runc` shares the Host's kernel with its Sandboxes, so a kernel exploit in one
reaches the Host. `firecracker` gives each Sandbox a VM's kernel and attaches no GPU, so a
GPU Task passes it for the next leaf listed; `docker:gvisor` gives each gVisor's kernel in
user space and attaches GPUs through nvproxy, gVisor's proxy of the NVIDIA driver, whose
calls still reach the Host's driver. A Run whose `sandbox.providers`
leaves `docker:runc` out keeps every container Task on a kernel of its own
([Security](../../../../../../docs/specs/security.md)).

## Dockerfile build secrets

For [build secrets](../../../../../../docs/specs/sandbox-image.md#build-secrets), Buildx
reads the granted Host variables by name. A Fleet Node needs its own grant and token.
The Run sends only the declaration to the Node. Podman receives private files outside the
context in the local work directory or the cluster's shared job directory. The worker
removes them before building the framework layer, and the Host cleans up on cancellation.
Orbit suppresses the Task build's output on both paths. Keep the resulting images private
where required, including images pushed to Daytona's registry.

## Gateway address

Every Sandbox dials its Gateway at port 7412 (`SANDBOX_GATEWAY_PORT`), whatever port the
Host serves it on; where a tunnel carries it, the egress proxy of an `allowlist` or
`blocklist` Sandbox is at 7413.

| Provider | Where the fixed port leads |
|---|---|
| Docker | `orbit-gateway.internal` names the Host's address on the container's bridge. The helper that holds `NET_ADMIN` in the container's network namespace keeps an `ORBIT_GATEWAY` nat chain sending that address's port 7412 to the Gateway's port; a reattaching run flushes and refills it. `open` Tasks run the helper for this rule alone. Under gVisor the same chain is in the sandbox's own network stack, written by a privileged `docker exec` ([gVisor](docker/README.md#docker-on-gvisor)). Under rootless Docker, whose bridges are in a network namespace of rootlesskit's, the Provider listens at the Gateway's port there and relays each connection to the Host ([Docker runtimes](docker/README.md#docker-runtimes)) |
| QEMU, Firecracker | `172.30.0.1:7412`, the runner's guest bridge, which the runner's `ORBIT_GATEWAY` nat chain sends to the Gateway's port on the Host |
| Daytona, GCE | `127.0.0.1:7412`, where `guestd/tunnel.py` listens on the guest's loopback; its pipe is an SSH session on Daytona and a guestd connection the Host opens on GCE ([`tunnel.py`](tunnel.py)) |
| Podman | the same listener in the container, carried by `podman exec` to Orbit's process |
| Slurm, PBS, LSF | the same listener in the container, carried by `podman exec`, or from another node by a step of the job, to Orbit's process in the job |
| Orchard | `127.0.0.1:7412`, a relay the Provider starts as root at boot, which connects to the Gateway's port at the Mac |
| Fleet | the Node's leaf's own route, to the node agent, which carries each connection over the Run's tunnel to its Gateway |

## Agent programs

Where the files of an agent's program and the Agent Judge's come from ([Autonomous
Harness](../../../../../../docs/specs/autonomous-harness.md#shipped-integrations)):

| Provider | Files |
|---|---|
| Daytona, GCE | Downloaded by the Sandbox itself, before the Task's network policy applies, and checked by their digests; a verifier whose network is not `open` gets its Judge's from the Host ([Daytona](daytona/AGENTS.md#agent-programs-download-in-the-sandbox)) |
| Every other | Uploaded from the Host's cache |

## Egress relay

The egress proxy knows an episode by its token, which browsers and PowerShell 5.1's
`Invoke-WebRequest` cannot present: they send proxy credentials only in answer to a
challenge, and Chromium drops those in the proxy variables. So once a Provider has sealed an
`allowlist` or `blocklist` Sandbox, guestd ([`relay.py`](relay.py), `guestd/egress.py`)
listens on a loopback port, adds the token to each tunnel it forwards to the proxy, and the
proxy variables of every command, the agent's and a verifier's, name that port. On a desktop
the agent account's system proxy names it too, bypassed for the Host's address and
loopback: on Windows the default connection's WinINet settings; on Linux GNOME's
`org.gnome.system.proxy`, in a GNOME session, other desktops keeping the variables alone;
on macOS the web and secure web proxies of every enabled network service, which are the
whole system's. Programs already running follow the change on Windows and Linux.

`open_egress`, a power-off and a snapshot stop the relay and put back only the settings that
still name it, so what the agent set itself stays for verification. guestd records what it
changed in `/run/orbit/system-proxy.json` (`%ProgramData%\Orbit\system-proxy.json` on
Windows, `/var/db/orbit/system-proxy.json` on macOS); a run that reattaches to a sealed
Sandbox starts a relay of its own. Windows' `curl.exe` fails its certificate revocation
check, which goes over plain HTTP the proxy does not carry, unless it runs with
`--ssl-revoke-best-effort`.

## Snapshots

| Provider | A snapshot |
|---|---|
| Docker | The stopped container committed to `orbit-snapshot:<sandbox id>`, labelled `orbit.retention=snapshot`; `docker rmi` destroys it and fails while a container uses it. Under rootless gVisor the Sandbox's files are in gVisor's overlays, whose upper layers are exported while it is paused ([Docker writable storage](docker/README.md#docker-writable-storage)) |
| QEMU | The guest shuts down and its overlay becomes `qemu-snapshots/<sandbox id>/disk.qcow2` in the Orbit cache, a [layer](qemu/README.md#disk-layers) on the disk it booted from; a snapshot of a Sandbox booted from a snapshot first takes in that snapshot's clusters, so none sits on another. It needs every disk below it, so snapshots are destroyed before `vm-builds` is cleared |
| GCE | The guest shuts down and its boot disk is kept, labelled `orbit-run-retention=snapshot`; `gce/snapshots/<zone>/<disk>.json` in the Orbit cache records it, and its handle is `gce:snapshot:<zone>/<disk>`. A VM boots from a clone of the disk in its zone, GCE making one clone of a disk every 30 s, or elsewhere from a standard snapshot of it made on first need |
| Firecracker | The guest's init stops every process and remounts the writable disk read-only, which then becomes one more read-only layer in `firecracker-snapshots/<sandbox id>/` in the Orbit cache; a microVM stacks eight at most |
| Daytona | None: snapshots count against an organization quota shared with other tools |
| Podman | The container committed as a cluster node's is, to `localhost/orbit-snapshot:<sandbox id>` in the store, its volumes as layers there; a record in the store keeps what it holds. Destroying it fails while a Sandbox booted from it runs. With `shared_fs_dir`, one a Run may keep is also written out there for other machines ([Podman](podman/README.md#podman)) |
| Slurm, PBS, LSF | Each node's container committed to `localhost/orbit-snapshot:<index>` in the job's store on its node, its volumes as layers there; written out with `podman save` to `snapshots` in the cache for the episode's next job or a Run that keeps it ([Clusters](cluster/README.md#clusters)) |
| Orchard | The guest shuts down and `tart clone` keeps its disk as the local image `orbit-snapshot-<id>`, which copies no data on APFS |
| Fleet | Saved by the Node's leaf, and the Sandboxes that boot from it are placed on that leaf ([Placement](../../../../../../docs/specs/fleet.md#placement)); its handle is `fleet:snapshot:<sandbox>`, destroyed at the Node's next heartbeat |

A snapshot records what it holds over its image, its own writes and those of the snapshot it
booted from (Docker's `orbit.written` label, `written_mb` in QEMU's, GCE's and Firecracker's
records, the disk on Orchard, each node's on a cluster), and a Sandbox booted from it has
room for its `storage_mb` less that
([Resources](../../../../../../docs/specs/task-authoring.md#resources-and-network)). A chain
of snapshots saves any number in a row, except on Firecracker: Docker flattens a commit past
its layer store's 125 layers, and a cluster one past 200, to one layer with its
configuration, while Firecracker saves eight in a row (`max_saves`) and refuses a Sandbox
whose snapshot's layers and [planned
saves](../../../../../../docs/specs/sandbox-image.md#provider-selection) would exceed eight.

## Volumes

A Provider whose profiles say `volumes` keeps each
[volume](../../../../../../docs/specs/task-authoring.md#volumes) of a Sandbox apart from its
root, on Linux as a filesystem of its own, which its snapshot keeps and which counts toward
`storage_mb` as the root does, and gives a separate verifier on the same leaf a view of it;
Daytona and Orchard keep none, so a separate verifier there gets a copy of every artifact,
as of any other.

| Provider | A volume | A separate verifier's view |
|---|---|---|
| Docker | a named volume of its own, filled from the image; under rootless gVisor, gVisor's overlay of the image's directory | an overlay of the snapshot's stack of layers under a layer of its own ([below](docker/README.md#docker-volumes)) |
| Podman, Slurm, PBS, LSF | gVisor's overlay of what the image holds at its path | the stack, read-only, under a new gVisor overlay |
| Firecracker | an overlay of the image's directory and each layer's, under a layer on the writable disk | the snapshot's disks attached read-only, and the same overlay under a layer of its own |
| QEMU, GCE: Linux | an overlay of the disk's own directory under `/opt/orbit/volumes/<hash>` | the snapshot's disk, on GCE a copy of it, attached once the guest is up, and an overlay of each volume under a layer of its own ([Volumes in a VM](qemu/README.md#volumes-in-a-vm)) |
| QEMU, GCE: Windows | the directory on the disk | a junction to it on a copy-on-write overlay of the snapshot's disk, on GCE a copy of it |
| Fleet | as on the Node's leaf | on the Node and leaf that keep the snapshot ([Placement](../../../../../../docs/specs/fleet.md#placement)) |

## Shown stage

Where a Task shows its agent the stage that validates
([`[verifier.validation].visibility`](../../../../../../docs/specs/task-authoring.md#validation)),
a solver's request names the Task folder's directory and where it goes. Docker mounts it
there read-only as the container starts, labelled `orbit.shown`, so no copy of its assets is
made, a Sandbox booted from a snapshot mounts it again, and not even the agent's sudo writes
to it. Every other Provider, and Docker on a Fleet Node, which holds none of the Run's
files, leaves it to the episode, which copies it as setup ends.

## Reattaching by handle

A Sandbox's `handle` names it to `reattach` and `discard`, by which another process on the
same machine, such as a restarted Fleet node agent, drives it again or destroys it.

| Provider | How `reattach` and `discard` find a Sandbox by its handle |
|---|---|
| Docker | `docker:<container>`: `docker inspect` finds the container, whose labels must name it Orbit's, and it must be running the recorded image. Reattaching confines it by the network mode its `orbit.network` label records, which it was started with, whatever the reattaching run asks, re-applies the [Gateway route](#gateway-address) as a reattaching run does and reads the seal back from the container: a runc one is sealed when it is off the default bridge, a gVisor one when the seal's drop filter is on `eth0`'s egress, whose netstack chains are then written again to match. `discard` removes the container and its network; one that is already gone needs nothing |
| QEMU | `qemu:<runner>`: the same for the runner container, whose overlay must sit on the recorded disk. Reattaching refills the runner's `ORBIT_GATEWAY` chain and reads the seal back from its `FORWARD` drop rule. `discard` removes the runner and its overlay |
| Podman | `podman:<container>`: the container by its record in the store, which names its image, network mode and disk; it must be running the recorded image. Reattaching reads the seal back from its interface and opens new sessions and a Gateway tunnel; a sealed one gets a relay of the run's own. `discard` removes the container, its disk and its record |
| Orchard | `orchard:<name>:<uid>`: the VM by its name, which must still have that UID and run the image recorded on this Mac. Reattaching opens new guest sessions; the Gateway relay started at boot outlives the old ones. `discard` deletes the VM unless Orchard replaced it |
| Daytona, Firecracker, GCE, Fleet, clusters | None: their Sandboxes have no handle, and `reattach` refuses |

## GPU models

A Task's `gpu_types` decides which GPU models a Sandbox may get
([GPUs](../../../../../../docs/specs/task-authoring.md#gpus)). Every Provider checks the
models it got with `orbit.core.capability.accepts_model`, which applies that rule.

| Provider | How it gives only the models the Task accepts |
|---|---|
| Docker | Reads the Host's GPUs with `nvidia-smi` and leases only those among `sandbox.docker.gpus`, or among all when it is unset, of an accepted model, whole or by memory ([GPU memory](#gpu-memory)). A local Run waits for busy whole GPUs. The container must show exactly the leased UUIDs. `docker:gvisor` attaches them as runc does ([gVisor](docker/README.md#docker-on-gvisor)). The allocation records each GPU as the Host's `nvidia-smi` reports it |
| Podman | As Docker, among `sandbox.podman.gpus`; each GPU is attached by its CDI device ([Podman](podman/README.md#podman)) |
| Slurm, PBS, LSF | A partition names its one model (`gpu_model`); the job's GPUs are checked against the Task's names, the partition's model and the devices the guest sees |
| GCE | Knows each model by the name `nvidia-smi` gives it (`machines.GPUS`) and asks for those the Task's names accept, in the order of its names, or, when it names none, every model, cheapest first; a Windows Sandbox only T4 and L4, as virtual workstations. The guest's `nvidia-smi` is read once it boots: another count, or a model the Task does not accept, destroys the Sandbox before any Task code runs |
| Daytona | Maps the names to Daytona's GPU types as Harbor does: `h100` and `nvidia-h100-80gb` to `H100`, `h200` and `nvidia-h200-141gb` to `H200`, `rtx-pro-6000` and `nvidia-rtx-pro-6000` to `RTX-PRO-6000`, `rtx-4090` and `rtx-5090` to themselves, ignoring case, and asks for them in the Task's order, which Daytona tries in turn. A Task left with no type is refused before anything is created; one naming no model sends none, so Daytona chooses. `MI355X` is never asked for, as `nvidia-smi` cannot see it to record it |
| QEMU, Firecracker, Orchard | Attach none |

## GPU memory

A Task's `gpu_memory_mb` is what its Sandbox needs on each GPU
([GPUs](../../../../../../docs/specs/task-authoring.md#gpus)), each process's CUDA context
included: a context took 516 MiB with the bare driver API and 608 MiB under PyTorch 2.7 on
an H100 with driver 570, so a Task of two PyTorch processes needs 1216 MiB before its first
tensor. By default Docker and Podman give a Sandbox whole GPUs. The Task's
`gpu_memory_mb` filters devices by capacity. A local Run waits for idle devices
when the request fits, including at validation, verification and restore. It polls
every five seconds without holding the admission lock. Cancel the Run to stop
waiting. A kept Sandbox holds its devices until destroyed.

Only enable `share_gpus = true` in `[sandbox.docker]` or `[sandbox.podman]`
(or `--share-gpus` on a Fleet Node) for workloads that tolerate interference.
Sharing requires the Task to name `gpu_memory_mb` too. Managed memory such as
`cudaMallocManaged` can escape nvproxy's accounting and exhaust another
Sandbox's memory during scoring. Use the default for benchmarks.

Docker, Podman and Daytona run a small CUDA kernel as the Sandbox user on every GPU
assigned at startup and check the answer before handing the Sandbox to the solver or
verifier. A later lease can land on different hardware. Cluster jobs check each node.
The check uses the CUDA driver and Orbit's Python and needs no PyTorch.

Local gVisor preflight also boots a Sandbox for the first GPU request per leaf, even
when only the verifier needs GPUs. Reattaching to a running solver skips this extra
lease to avoid waiting for its own device. At admission Docker and Podman skip GPUs
for which the Host driver reports a pending recovery action. On older drivers without
this field the in-Sandbox computation still runs.

**Admission.** A Docker leaf admits a Sandbox to the Host's GPUs under one lock per Docker
daemon, and the running containers' labels record what each Sandbox holds. A Podman leaf
admits under one lock per store, whose records hold what each Sandbox leased, and reads what
a sharing Sandbox uses from its Sentry's row in nvidia-smi, by the PID its record keeps.
Runs through different daemons or stores on one Host, such as each user's rootless one, see
what each other's Sandboxes use, through nvidia-smi, but not what they reserved and do not
use yet. An unrelated program can start after admission. For guaranteed exclusivity
across users, reserve whole physical GPUs through the scheduler and disable device
sharing there. Fleet Nodes return a capacity refusal for placement to retry.

| Sandbox | May take a GPU | Of those, takes |
|---|---|---|
| whole (default) | with no Orbit holder or visible compute process | the one with the most free memory |
| sharing enabled and `gpu_memory_mb` set | that no Orbit Sandbox holds whole, and whose headroom is at least `gpu_memory_mb` plus the leaf's `gpu_memory_margin_mb` in `sandbox.docker` or `sandbox.podman` (4096 by default) | the one with the most headroom |

Headroom is `memory.free` less what each Orbit Sandbox sharing the GPU reserved and does not
use yet. The margin is for other tenants' jobs, which grow after they start; it cannot cover
a tenant that starts after admission. Too little refuses the Sandbox with
`ProviderCapacityError`, naming each GPU's free memory, what Orbit reserved there and the
headroom left; a Fleet Node answers with it that it has no room for now. The allocation
records how the Sandbox holds its GPUs (`whole`, `limit` or `watched`), what it reserved on
each, and each GPU's memory when it was admitted.

**Enforcement.** Under `docker:gvisor` a shared Sandbox gets the annotation
`dev.gvisor.flag.nvproxy-gpu-memory-limit=<gpu_memory_mb in bytes>`, under `podman:gvisor`
the runtime flag `--nvproxy-gpu-memory-limit` of that value: an allocation past it fails as
CUDA out of memory (`cudaErrorMemoryAllocation`, `torch.OutOfMemoryError`), a context that
does not fit fails to be created, and the Sandbox goes on
([runtime](../../../../../../images/runtimes/gvisor/README.md#gpu-memory-limit)). The Docker
leaf's preflight, whenever a Sandbox may share GPUs, checks that `runsc flags` lists
`-nvproxy-gpu-memory-limit`, which only Orbit's build has; the Podman leaf runs only Orbit's
build. Under `docker:runc` nothing holds a process to a device memory limit, so every
selection (`orbit run`, `orbit calibrate`, a reverification) says once, for the leaf and how
many Sandboxes it serves so: `note docker:runc watches the gpu_memory_mb of N Sandboxes
rather than enforcing it: a process past its share is killed`.

**Watchdog.** Each Docker leaf of a process, the Run's or a Node agent's, watches its shared
Sandboxes every 5 s while that process holds them, comparing the memory of each Sandbox's
processes on each GPU with its share. A `podman:gvisor` Sandbox, which outlives the process
that made it, is held by gVisor's limit alone.

Under runc a Sandbox past its share loses its largest process on that GPU, and only that
one, as the OOM killer kills a process past a memory limit: the episode goes on, and the
agent sees its process killed (signal 9, exit code -9 through `exec`). What the Sandbox did,
the Sandbox's own process pays for; nothing turns it into an environment error that would
rerun or unscore the episode. The kill runs in a helper container (the runner image under
`runc`) that joins the Sandbox's PID namespace (`--pid container:<id>`), since under rootful
Docker Orbit's user cannot signal a container's processes and nothing the Sandbox holds, its
Python included, may decide whether the kill happens. The watchdog first checks that the
PID's cgroup still names the container and its start time (`/proc/<pid>/stat` field 22) is
the one it read; the helper checks the start time again through that namespace's `/proc` and
then kills. The Sandbox stays watched, and is killed again if it goes past its share again.
The kill is logged to the episode's `trace.execution.jsonl` as a warning naming the process,
what it held, the GPU, what the Sandbox used and its share, in the phase of the command
the Sandbox ran when the watchdog found it, by a Fleet Node's leaf as by a Run's. Until
the watchdog acts, up to 5 s later, a runc Sandbox past its share holds memory others on the
GPU were admitted with.

Under gVisor a Sentry past its share is a failure of nvproxy's accounting, so `docker kill`
stops the whole Sandbox and its episode ends in an environment error (`the sandbox itself
died: Orbit's GPU memory watchdog stopped it: ...`). The watchdog is blind where nvidia-smi
fails or reads `[N/A]`, where the Host's `/proc` is mounted with `hidepid`, and where Orbit
runs in a PID namespace of its own, as in a container. Neither gVisor's limit nor the
watchdog counts what the driver allocates for itself, about 6 MiB per context, or managed
memory (`cudaMallocManaged`), which admission sees only as memory no longer free. A Sandbox
sees the whole GPU in `nvidia-smi` and `cudaMemGetInfo`, not its share.

## Memory

A Sandbox's memory is its Task's `memory_mb`: a container's limit, a VM's size. Its kernel
decides what dies when that, or the memory around it such as the Host's, runs out. A
Sandbox, or guestd in it, lost after an OOM kill in it since it started raises
`MemoryExhaustedError`
([Episode protocol](../../../../../../docs/specs/episode-protocol.md#agent-or-oracle)),
whose message gives what showed the kill and, where that evidence says, whose memory ran
out.

| Provider | Where the limit is | One process past it | What loses the Sandbox | How Orbit tells |
|---|---|---|---|---|
| `docker:runc` | its cgroup on the Host | killed alone | many processes: the OOM killer reaches supervisord; `/dev/shm`, half its memory, is too small to | Docker's `OOMKilled`, which it sets at any OOM kill in the container and keeps after it stops ([Docker](docker/AGENTS.md#a-sandbox-that-runs-out-of-its-memory)) |
| `docker:gvisor` | its cgroup on the Host, the Sentry's memory included, which the Sentry keeps 16 MiB below | killed alone, by the Sentry | a mounted tmpfs written full: the Sentry ends every process it may choose, guestd among them | the Sentry's `oom_kill`, which a watcher in the sandbox reports, and Docker's `OOMKilled` for the Host's OOM killer ([gVisor](../../../../../../images/runtimes/gvisor/README.md#out-of-memory)) |
| `slurm`, `pbs`, `lsf`, `kubernetes` | the worker container on Kubernetes, the Sandbox's step on Slurm, its cgroup on PBS and LSF (the whole job's where Orbit cannot split the job's cgroup), the Sentry's memory included | killed alone, by the Sentry | as under `docker:gvisor` | the Sentry's `oom_kill`, which a watcher reports, or the Sandbox's own step counters where available |
| `podman:gvisor` | a systemd user scope per Sandbox, including the Sentry | killed alone by the Sentry | as under `docker:gvisor` | the Sentry's `oom_kill`, which a watcher reports |
| `firecracker`, `qemu`, Linux | the VM's memory | killed alone | a tmpfs written full; many processes are killed one by one, guestd at times among them | the kernel's OOM-killer lines on the guest's serial console since it booted ([QEMU](qemu/AGENTS.md#a-vm-that-runs-out-of-its-memory)) |
| `gce`, Linux | the VM's memory, which may be more than `memory_mb` ([GCE machines](gce/README.md#gce-machines)) | as under `qemu` | as under `qemu` | the same lines, read through GCE's API (`getSerialPortOutput`) |
| `qemu`, `gce`, Windows | the VM's memory and its page file | its allocation fails | nothing measured | none: Windows has no OOM killer, and a lost guestd is an environment error |
| `daytona` | the sandbox's cgroup, inside it | killed alone | many processes, or a mounted tmpfs written full; Daytona then destroys the sandbox itself | `oom_kill` or `oom` in its `memory.events`, which a watcher reports ([Daytona](daytona/AGENTS.md#a-sandbox-that-runs-out-of-its-memory)) |
| `orchard` | the VM's memory, and the swap macOS keeps on its disk | killed by macOS once swap has nearly filled the disk | processes past memory and free disk freeze the guest | none: the frozen guest answers nothing, and a loss is an environment error ([Orchard](orchard/AGENTS.md#a-macos-vm-that-runs-out-of-its-memory)) |
| `fleet` | its Node's leaf | as on that leaf | as on that leaf | the Node's leaf; the error crosses to the Run by name |

A Linux Sandbox's `/dev/shm` holds half its `memory_mb` ([`memory.shm_mb`](memory.py)), as a
Linux kernel sizes a tmpfs, where Docker and Podman give 64 MiB whatever the memory, too
little for PyTorch's DataLoader with several workers. Its files are the Sandbox's memory:
with it full, a write fails as on a full disk.

| Provider | `/dev/shm` |
|---|---|
| `docker:runc` | `--shm-size`, a tmpfs charged to the container's cgroup |
| `docker:gvisor` | `--shm-size` with `--ipc=shareable`, a tmpfs on the Host that runsc reaches through its gofer, charged to the container's cgroup ([Docker](docker/AGENTS.md#the-size-of-devshm)) |
| `slurm`, `pbs`, `lsf`, `podman:gvisor` | Podman's `--shm-size`, a tmpfs on the node that runsc reaches through its gofer, charged to the Sandbox's step or cgroup |
| `firecracker`, `qemu`, `gce`, Linux | half the guest's memory, its kernel's default |
| `daytona` | a tmpfs that root mounts over Daytona's 64 MiB one at start, charged to the sandbox's cgroup ([Daytona](daytona/AGENTS.md#devshm-is-64-mib)) |
| `qemu`, `gce`, Windows; `orchard` | none: Windows and macOS have no `/dev/shm` |
| `fleet` | as on its Node's leaf |

Where gVisor overlays a Sandbox's files, every file written over the image, directories and
links included, also holds about 1.65 KiB of the Sentry's memory, which counts against
`memory_mb`: a million small files unpacked hold about 1.6 GiB. An agent short of memory can
delete files, as on a machine short of disk.

Host swap must never increase a Sandbox's memory budget. On
[Slurm with cgroup v1](cluster/README.md#slurm-compute-nodes), the Host may page
memory out within that budget. Every Docker leaf starts a Sandbox with `--memory-swap` equal
to `--memory`, under every runtime. Docker's default, twice `--memory`, let one process of a
512 MiB runc Sandbox hold 1008 MiB on a Host with 8 GiB of swap, and 504 MiB in another run
there, against 504 MiB without swap; one of a 512 MiB gVisor Sandbox held 1112 MiB. The
Linux VMs have no swap: the VM base, built from `ubuntu:24.04`, and Firecracker's microVM,
built from the Task's image, have neither a swap file nor a swap partition. Windows keeps
its page file and macOS its swap on the guest's own disk, part of what the VM holds.

## Processes

Every container Sandbox holds about 16,384 tasks, its processes and their threads together
(`SANDBOX_PIDS_LIMIT` in `orbit.core.sandbox`), as a Daytona sandbox does: past it a fork or
a new thread fails with `EAGAIN` and the Sandbox goes on. Every Sandbox on a Host
still shares its process table, and every one whose processes run as one uid that uid's
process limit.

| Provider | The limit |
|---|---|
| `docker:runc` | `--pids-limit 16384`, the container's cgroup on the Host |
| `docker:gvisor` | the Sentry's own `pids.max`, which the Provider sets through guestd before setup, and `--pids-limit 50176` on the Host for the Sentry, the gofer and the stubs ([Docker](docker/AGENTS.md#a-gvisor-sandbox-at-its-pids-limit-exited-whole)); gVisor also kills a process past 4,095 threads |
| `slurm`, `pbs`, `lsf`, `podman:gvisor` | the Sentry's own, as on `docker:gvisor` |
| `daytona` | Daytona's: its sandbox's cgroup has a `pids.max` of 16,384, which Orbit cannot change |
| `firecracker`, `qemu`, `gce`, `orchard` | none: a guest's tasks are its kernel's, which only its memory bounds |
| `fleet` | as on its Node's leaf |

## Writable storage

A Sandbox finds its Task's `storage_mb`, 16384 MiB unless the Task names another, free over
its image on a disk of its own when it is ready, and 64 MiB more for what the guest and
Orbit write as it starts; its allocation records that free space, and a write past it fails
with ENOSPC while the Sandbox goes on ([Task
authoring](../../../../../../docs/specs/task-authoring.md#resources-and-network)).

| Provider | The disk |
|---|---|
| `docker:runc`, `docker:gvisor` on a rootful daemon | a sparse ext4 image of its own, laid over its writable layer, its volumes on it and filled from the image ([Docker writable storage](docker/README.md#docker-writable-storage)) |
| [`podman:gvisor`](podman/README.md#podman) with `deviceless` | gVisor limits each overlay backed by a directory in the store |
| [`kubernetes`](cluster/README.md#workers-without-device-mounts) with `deviceless` | one gVisor overlay shares the disk budget across the root and image volume paths |
| `docker:gvisor` on a rootless daemon, `podman:gvisor` by default, `slurm`, `pbs`, `lsf`, `kubernetes` by default | a directory that ptq, Orbit's quota FUSE server, serves as a disk of its own, on which gVisor's overlays of its root and its volumes keep their files ([Docker writable storage](docker/README.md#docker-writable-storage), [Slurm writable storage](cluster/README.md#slurm-writable-storage)) |
| `docker:runc` on a rootless daemon | none, so the leaf refuses every Sandbox ([Docker writable storage](docker/README.md#docker-writable-storage)) |
| `qemu`, `gce` | the VM's disk, made to hold what its image's root holds, the Sandbox's room and the reserve, and never smaller than the image's disk; the guest extends its root over it when the root is short of that room. A VM image's build has 64 GiB free (`BUILD_VM_STORAGE_MB`) whatever the Task's `storage_mb` |
| `firecracker` | a sparse ext4 the root overlays, keeping no blocks for root ([Firecracker](firecracker/README.md#firecracker)) |
| `orchard` | the VM's disk, its APFS container grown in the guest ([Orchard disks](orchard/README.md#orchard-disks)) |
| `daytona` | Daytona's own, which counts only what the sandbox writes: `storage_mb`, the reserve and the 64 MiB, in whole GiB |
| `fleet` | as on its Node's leaf |

Each disk also holds Orbit's reserve, a file of guestd's (`/opt/orbit/reserve`,
`C:\ProgramData\Orbit\reserve`), allocated and never written, which guestd sizes last before
the Sandbox is ready so that the free space is its room and those 64 MiB: it holds whatever
a disk has beyond, and at least 256 MiB (`RESERVE_MB`) that the agent's writes do not reach,
which Orbit's own writes take once the agent fills the disk. A snapshot frees it before it
saves.

These disks are sparse on the Host. A leaf refuses a new Sandbox at once
(`ProviderStartError`) where the Host's filesystem has less than 10 GiB free
(`HOST_RESERVE_MB` in [`storage.py`](storage.py)); a Host whose disk fills with Sandboxes
running fails their writes, so it needs room for what they may write, up to `storage_mb`
each, as does an Orchard worker's Mac.

## Container features

A Task's `container_features` name the kernel features its container needs ([Container
features](../../../../../../docs/specs/task-authoring.md#container-features)). Each
container profile lists those its Provider gives, and a Provider adds a grant, such as a
flag, only to a Sandbox that names the feature. QEMU, GCE and Orchard start VMs, which take
none. [`capprobe.py`](../capprobe.py) shows a Sandbox's: run as root on the framework's
Python, it makes the syscalls each named feature needs and reports each one's errno. Before
any episode, the Run's preflight probes the features a leaf's selected Tasks need in a
throwaway Sandbox of that leaf; a cluster's are probed in its episodes' jobs, and a
scheduler's only by its conformance suite.

| Provider | Gives | How | Lacks, as probed |
|---|---|---|---|
| `docker:runc` | `raw_sockets` | Docker's default capabilities hold `NET_RAW`, so every container has it and none gets a flag | `perf`, `bpf`, `io_uring`, `user_namespaces` and `mount` (`EPERM`, Docker's seccomp filter and capabilities); `fuse` (no `/dev/fuse`) |
| `docker:gvisor`, `podman:gvisor` | `user_namespaces`, `fuse`, `mount`, `raw_sockets`, `nested_containers` | The Sentry implements user namespaces and its own `/dev/fuse`; `mount` adds `--cap-add SYS_ADMIN`; `raw_sockets` runs the container under `runsc-net-raw` and `nested_containers` under `runsc-nested`, so a Sandbox has one of the two ([gVisor](docker/README.md#docker-on-gvisor)) | `perf` (`ENODEV`), `bpf` (`EPERM`) and `io_uring` (`ENOSYS`), whatever is granted |
| `firecracker` | `perf`, `bpf`, `io_uring`, `raw_sockets`, `user_namespaces`, `mount` | The guest's root holds every capability of its own kernel (6.1) | `fuse` (no `/dev/fuse`) |
| `daytona` | `nested_containers`, `fuse`, `io_uring`, `raw_sockets`, `user_namespaces`, `mount` | A sandbox runs in a user namespace whose root holds every capability, with `/dev/fuse`; Daytona grants nothing per sandbox | `perf` (`EACCES`) and `bpf` (`EPERM`), from the runner's kernel; its GPU runners were not probed |

A Task that needs `perf`, `bpf` or `io_uring` runs on Firecracker, or as a VM on QEMU.

## Desktop resolution

Each Provider starts a desktop at the request's `desktop_resolution` and then checks it with
`desktop.require_resolution`, which reads Cua Driver's `get_screen_size`; a size the
desktop cannot take is refused, saying which it can.

| Provider | How the desktop is started at the requested size |
|---|---|
| Docker, Daytona, Firecracker | `VNC_RESOLUTION=WIDTHxHEIGHT` in the environment the image's command starts with, which replaces the image's own value; the container base's Xvnc starts at it, as Xvfb does with `-screen 0 ${VNC_RESOLUTION}x24`. Only the image can change a desktop of another size |
| QEMU | QEMU's standard VGA, whose EDID names the size as the display's preferred mode; OVMF sets it at boot, and Linux and Windows keep it. OVMF sets no mode above 3200x1800, which is why `DesktopResolution` stops there |
| GCE | The desktop starts at a size of its display's own and the Provider changes it from inside the guest, refusing a size the display does not offer with those it does. Windows without GPUs draws on GCE's display device through Google's GGA driver, which the base gets as it is imported ([GCE images](gce/README.md#gce-images)), offering 25 modes up to 1920x1440; with GPUs the display device is off and Windows draws on them, whose virtual workstation driver offers 29 up to 7680x4320. The Provider sets the mode with `ChangeDisplaySettingsExW` in the agent's session. Linux draws on GCE's display device with or without GPUs, bound to the `bochs` driver, which offers 11 modes from 640x480 to 1360x768, as it keeps two frames of the screen in the display's 8 MiB; the Provider sets the mode with `xrandr`, as the agent, in its X session |
| Orchard | Each resolution boots its own clone of the framed image, `orbit-framed-<key>-<WIDTHxHEIGHT>`, made on first use with `tart set --display WIDTHxHEIGHTpt`, as Tart keeps a display's size in the VM's configuration. The size is in points: a 1024x768 desktop is 2048x1536 pixels. macOS keeps a display narrower than 1024 points at 1024x768, which is why `DesktopResolution` starts there |

## Agent elevation on Linux and macOS

The Linux framework layer installs `sudo` with the image's package manager when the image
lacks it, and grants nothing. Before any Task code runs, every Linux and macOS Provider
calls `privileges.set_elevation` through the root guestd, then
`privileges.verify_identities`. A verifier runs no agent, so a verifier's Sandbox leaves the
account's elevation as the disk has it; the Linux Providers still prove the framework's root
there, and QEMU and GCE a Windows framework's Administrator token.

- `set_elevation` replaces the last two lines of `/etc/sudoers`, a marker comment and one
  rule: `<user> ALL=(ALL:ALL) NOPASSWD: ALL` to grant, `<user> ALL=(ALL:ALL) !ALL` to
  revoke. Sudo applies the last rule that matches, so that rule decides whatever the
  image's own rules, drop-ins and groups say, including for processes the image started
  before it. A snapshot carries the rule its Sandbox had, and the next start replaces it.
- Revoking also takes the account out of `sudo`, `wheel` and `admin`, which other programs
  trust without asking sudo: on Linux in `/etc/group` and `/etc/gshadow`, for polkit and
  others; on macOS with `dseditgroup`, as `admin` members approve system changes with their
  password.
- An account that is uid 0 cannot be revoked, so `[agent].user` naming one without
  `[agent].sudo = true` is a `TaskDefinitionError`. On macOS the agent account is never
  root, since the image must sign it in to a desktop.

`verify_identities` then checks `sudo -n true` as the agent, so a grant that does not work
(an image with no sudo and no package manager to install it) is refused with that reason,
as is a way up the revocation missed.

## GPU driver capabilities

A Docker GPU sandbox is started with `--gpus '"device=<uuid>,<uuid>"'`, the quotes keeping
the list of UUIDs in one CSV field, and `NVIDIA_DRIVER_CAPABILITIES=all`. Docker serves the
request on one of two NVIDIA paths:

- **CDI**, which Docker 29 tries first on a Host with an NVIDIA CDI spec, mounts every
  library and shared device node the spec lists, whatever the variable says.
- **The NVIDIA runtime hook**, on older Docker or a Host without a CDI spec, mounts only the
  libraries of the requested capabilities; `all` gives the hook path what CDI gives.

The hook mounts no Vulkan ICD or GLVND EGL vendor file, so an image that renders ships them
at the paths the NVIDIA CDI spec uses, `/etc/vulkan/icd.d/nvidia_icd.json` and
`/usr/share/glvnd/egl_vendor.d/10_nvidia.json`, which a CDI spec's own replace where the
paths match. It mounts no `/usr/share/nvidia/nvoptix.bin` either, so OptiX denoising is
skipped.

Podman attaches each GPU by its CDI device, with every library and device node the spec
lists, and the Provider runs `ldconfig` as root before it reads the GPUs, as on a cluster's
node.

Daytona mounts its Host's whole driver into a GPU sandbox, as the CDI path does, whatever
`NVIDIA_DRIVER_CAPABILITIES` says, but registers none of it with the linker, so EGL and
Vulkan load nothing until the Provider runs `ldconfig` as root, which it does before it
reads the GPUs.

Under gVisor nvproxy serves the same files, and rendering gives frames identical to runc's;
NVIDIA OVRTX takes up to about twice as long as under runc.

A GCE VM's driver is the guest's own, which the Provider installs into a GPU Sandbox's image
before the Task's build runs ([GCE images](gce/README.md#gce-images)): on Windows NVIDIA's whole GRID
driver; on Linux the kernel modules, `nvidia-smi`, and the compute, graphics and video codec
libraries.
