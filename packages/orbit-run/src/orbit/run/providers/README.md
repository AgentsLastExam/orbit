# Providers

Providers turn prepared Task images into Sandboxes. Orbit ships these backends:

| Package | Backend | Prepared input |
|---|---|---|
| `docker/` | local Docker container, or a container on gVisor ([gVisor](#docker-on-gvisor)) | immutable OCI image identity |
| `podman/` | a Linux gVisor container of rootless Podman on this machine, for an account without root or Docker ([Podman](#podman)) | immutable OCI image identity |
| `cluster/` | a Linux gVisor container on each node a Sandbox spans, in the batch job its episode runs in, on Slurm, PBS Professional, Spectrum LSF or Kubernetes ([Clusters](#clusters)) | immutable OCI image identity |
| `qemu/` | QEMU/KVM guest runner | qcow2 disk, or a chain of [layers](#disk-layers) on one |
| `firecracker/` | Linux microVM on Firecracker/KVM | immutable OCI image identity, converted once to an ext4 disk |
| `daytona/` | Daytona cloud container | immutable OCI image identity, pushed by digest |
| `gce/` | Linux or Windows VM on Google Compute Engine ([GCE](#gce)) | a GCE image made from a qcow2 disk and any build on it ([GCE images](#gce-images)) |
| `orchard/` | macOS VM on Orchard/Tart | digest-pinned OCI image, or a local image `build.sh` built |
| `fleet/` | a Sandbox of a Docker, QEMU or Orchard leaf on a Fleet Node ([Fleet](../../../../../../docs/specs/fleet.md)) | what the Node's leaf takes; each Node prepares its own images |
| `station/` | a Lane of a machine reached over SSH as its administrator ([Station](#station)) | none: the machine as it is |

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

## Provider ids and profiles

A Run's `sandbox.providers` and a Node's `--provider` name Providers by id, and a Run gives
each Sandbox the first one listed that serves it
([Provider selection](../../../../../../docs/specs/sandbox-image.md#provider-selection)).
Each Provider states its capability profiles in `profiles()`, compared by
`orbit.core.capability.unmet`, and refuses in `refusals()` what no profile can state:

| Provider id | Starts | GPUs | Snapshots | Container features | Also refuses |
|---|---|---|---|---|---|
| `docker:runc` | Linux containers, on the machine's architecture, under a rootful daemon ([Docker writable storage](#docker-writable-storage)) | the Host's NVIDIA GPUs that `sandbox.docker.gpus` allows, by the models and memory nvidia-smi reports, shared by `gpu_memory_mb` and watched ([GPU memory](#gpu-memory)); none without a working nvidia-smi | yes | `raw_sockets` | — |
| `docker:gvisor` | Linux containers, on the machine's architecture | as `docker:runc`'s, shared under a limit | yes | `user_namespaces`, `fuse` and `mount`, with `raw_sockets` in one profile and `nested_containers` in another | — |
| `podman:gvisor` | Linux containers, on the machine's architecture, on as many of Orbit's CPUs as asked, sharing its memory ([Podman](#podman)) | as `docker:gvisor`'s, among those `sandbox.podman.gpus` allows | yes | as `docker:gvisor`'s | — |
| `slurm`, `pbs`, `lsf` | Linux containers on the cluster's `architecture`, x86-64 by default; a Slurm Sandbox on up to a partition's `max_nodes` nodes ([Slurm nodes](#slurm-nodes)) | whole GPUs of the partition's model, on each node | yes | as `docker:gvisor`'s | an episode whose job no configured partition holds, with the verifier booted from the solver's snapshot |
| `firecracker` | Linux containers on x86-64, up to 32 CPUs | none | eight in a row | `perf`, `bpf`, `io_uring`, `raw_sockets`, `user_namespaces`, `mount` | — |
| `qemu` | Linux and Windows VMs on x86-64 | none: no Run or Node setting gives it its VFIO pool | yes | none: a VM takes none | — |
| `gce` | Linux and Windows VMs on x86-64, on Google Compute Engine | T4, L4, A100 40GB and 80GB, RTX PRO 6000 and H100, whole; a Windows VM T4 or L4 only ([GCE machines](#gce-machines)) | yes | none: a VM takes none | CPUs, memory or a GPU count that no on-demand GCE machine holds |
| `orchard` | macOS VMs on arm64 | none | yes | none: a VM takes none | an agent account that is root, or `admin` for an agent without `[agent].sudo` |
| `daytona` (scheduler) | Linux containers on x86-64 | Daytona's, whole | no | `nested_containers`, `fuse`, `io_uring`, `raw_sockets`, `user_namespaces`, `mount` | memory that is not whole GiB; `gpu_types` naming no Daytona GPU type |
| `fleet` (scheduler) | what the leaves lent by its registered Nodes that run this engine's framework start, online or not, read once per Run | as those leaves | as those leaves | as those leaves | as those leaves |
| `station` | a solver of either image kind on the machine's own system and architecture: Linux, Windows on x86-64 or macOS on Apple silicon, `open` only, up to the machine's CPUs and its memory less one Lane's desktop | none | no | none | a verifier of its own; `[agent].sudo`; more `storage_mb` than the machine has free; on Windows and macOS a Task that shows its agent the stage that validates |

Every profile applies `open`, `block`, `allowlist` and `blocklist`, apart from Orchard's,
which applies the last three only where setup's Softnet is the worker's. A Linux Task's
container is x86-64 unless the Run's cluster names another `architecture`, so a Docker leaf
on an arm64 machine serves none. A Docker leaf reads its GPUs' models and memory once, from
nvidia-smi, so a GPU Task goes to the next listed Provider on a Host whose GPUs it does not
accept or that lack the memory it needs. A Node's profiles are its leaves', each limited to
the CPUs and memory the Node lends in all; a Node lends Docker under any of its runtimes,
QEMU and Orchard.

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
| Docker | `orbit-gateway.internal` names the Host's address on the container's bridge. The helper that holds `NET_ADMIN` in the container's network namespace keeps an `ORBIT_GATEWAY` nat chain sending that address's port 7412 to the Gateway's port; a reattaching run flushes and refills it. `open` Tasks run the helper for this rule alone. Under gVisor the same chain is in the sandbox's own network stack, written by a privileged `docker exec` ([gVisor](#docker-on-gvisor)). Under rootless Docker, whose bridges are in a network namespace of rootlesskit's, the Provider listens at the Gateway's port there and relays each connection to the Host ([Docker runtimes](#docker-runtimes)) |
| QEMU, Firecracker | `172.30.0.1:7412`, the runner's guest bridge, which the runner's `ORBIT_GATEWAY` nat chain sends to the Gateway's port on the Host |
| Daytona, GCE | `127.0.0.1:7412`, where `guestd/tunnel.py` listens on the guest's loopback; its pipe is an SSH session on Daytona and a guestd connection the Host opens on GCE ([`tunnel.py`](tunnel.py)) |
| Podman | the same listener in the container, carried by `podman exec` to Orbit's process |
| Slurm, PBS, LSF | the same listener in the container, carried by `podman exec`, or from another node by a step of the job, to Orbit's process in the job |
| Orchard | `127.0.0.1:7412`, a relay the Provider starts as root at boot, which connects to the Gateway's port at the Mac |
| Station | port 7412 at the Lane's own loopback address (`127.79.x.y`), since Lanes share the machine's loopback: on Linux and macOS `guestd/tunnel.py` listens there, run as root over an SSH session; on Windows the Lane's guestd, over a connection the Lane's SSH session forwards |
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
| Docker | The stopped container committed to `orbit-snapshot:<sandbox id>`, labelled `orbit.retention=snapshot`; `docker rmi` destroys it and fails while a container uses it. Under rootless gVisor the Sandbox's files are in gVisor's overlays, whose upper layers are exported while it is paused ([Docker writable storage](#docker-writable-storage)) |
| QEMU | The guest shuts down and its overlay becomes `qemu-snapshots/<sandbox id>/disk.qcow2` in the Orbit cache, a [layer](#disk-layers) on the disk it booted from; a snapshot of a Sandbox booted from a snapshot first takes in that snapshot's clusters, so none sits on another. It needs every disk below it, so snapshots are destroyed before `vm-builds` is cleared |
| GCE | The guest shuts down and its boot disk is kept, labelled `orbit-run-retention=snapshot`; `gce/snapshots/<zone>/<disk>.json` in the Orbit cache records it, and its handle is `gce:snapshot:<zone>/<disk>`. A VM boots from a clone of the disk in its zone, GCE making one clone of a disk every 30 s, or elsewhere from a standard snapshot of it made on first need |
| Firecracker | The guest's init stops every process and remounts the writable disk read-only, which then becomes one more read-only layer in `firecracker-snapshots/<sandbox id>/` in the Orbit cache; a microVM stacks eight at most |
| Daytona | None: snapshots count against an organization quota shared with other tools |
| Podman | The container committed as a cluster node's is, to `localhost/orbit-snapshot:<sandbox id>` in the store, its volumes as layers there; a record in the store keeps what it holds. Destroying it fails while a Sandbox booted from it runs. With `shared_fs_dir`, one a Run may keep is also written out there for other machines ([Podman](#podman)) |
| Slurm, PBS, LSF | Each node's container committed to `localhost/orbit-snapshot:<index>` in the job's store on its node, its volumes as layers there; written out with `podman save` to `snapshots` in the cache for the episode's next job or a Run that keeps it ([Clusters](#clusters)) |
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
Daytona, Orchard and Station keep none, so a separate verifier there gets a copy of every
artifact, as of any other.

| Provider | A volume | A separate verifier's view |
|---|---|---|
| Docker | a named volume of its own, filled from the image; under rootless gVisor, gVisor's overlay of the image's directory | an overlay of the snapshot's stack of layers under a layer of its own ([below](#docker-volumes)) |
| Podman, Slurm, PBS, LSF | gVisor's overlay of what the image holds at its path | the stack, read-only, under a new gVisor overlay |
| Firecracker | an overlay of the image's directory and each layer's, under a layer on the writable disk | the snapshot's disks attached read-only, and the same overlay under a layer of its own |
| QEMU, GCE: Linux | an overlay of the disk's own directory under `/opt/orbit/volumes/<hash>` | the snapshot's disk, on GCE a copy of it, attached once the guest is up, and an overlay of each volume under a layer of its own ([Volumes in a VM](#volumes-in-a-vm)) |
| QEMU, GCE: Windows | the directory on the disk | a junction to it on a copy-on-write overlay of the snapshot's disk, on GCE a copy of it |
| Fleet | as on the Node's leaf | on the Node and leaf that keep the snapshot ([Placement](../../../../../../docs/specs/fleet.md#placement)) |

### Docker volumes

A Docker Sandbox ([`docker/volumes.py`](docker/volumes.py)) mounts a named volume of its
own, filled from the image, at each volume candidate that is a directory in the image with
no link on its way. Its snapshot records each path's stack of layers in the image's
`orbit.volumes` label, the top one the volume that held its writes, and a Sandbox booted
from it mounts an overlay volume of the stack under an empty layer of its own, which its own
snapshot stacks on; a stack of 60 layers is copied into one, since an overlay's options must
fit in one page. A Sandbox that asks for `nested_containers` keeps `/var/lib/docker`,
`/var/lib/containerd` and `/var/lib/containers` on volumes too, which a Sandbox booted from
its snapshot copies rather than views. Under rootless gVisor a volume is gVisor's overlay,
whose upper layer a snapshot exports into a volume of its own, and a view is the stack
read-only under a new overlay. gVisor shares a view with its sandbox through its gofer, as
any volume.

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
| Station | `station:<user>@<host>:<port>/<lane>`: the Lane's record on that machine. Reattaching opens new guestd sessions and the Gateway's tunnel, and on Windows signs the Host's Remote Desktop client in again; the desktop runs on. `discard` tears the Lane down, and the framework once nothing else uses it |
| Daytona, Firecracker, GCE, Fleet, clusters | None: their Sandboxes have no handle, and `reattach` refuses |

## GPU models

A Task's `gpu_types` decides which GPU models a Sandbox may get
([GPUs](../../../../../../docs/specs/task-authoring.md#gpus)). Every Provider checks the
models it got with `orbit.core.capability.accepts_model`, which applies that rule.

| Provider | How it gives only the models the Task accepts |
|---|---|
| Docker | Reads the Host's GPUs with `nvidia-smi` and leases only those among `sandbox.docker.gpus`, or among all when it is unset, of an accepted model, whole or by memory ([GPU memory](#gpu-memory)). Too few refuses the Sandbox before it starts, and the container must then show exactly the leased UUIDs. `docker:gvisor` attaches them as runc does ([gVisor](#docker-on-gvisor)). The allocation records each GPU as the Host's `nvidia-smi` reports it |
| Podman | As Docker, among `sandbox.podman.gpus`; each GPU is attached by its CDI device ([Podman](#podman)) |
| Slurm, PBS, LSF | A partition names its one model (`gpu_model`); the job's GPUs are checked against the Task's names, the partition's model and the devices the guest sees |
| GCE | Knows each model by the name `nvidia-smi` gives it (`machines.GPUS`) and asks for those the Task's names accept, in the order of its names, or, when it names none, every model, cheapest first; a Windows Sandbox only T4 and L4, as virtual workstations. The guest's `nvidia-smi` is read once it boots: another count, or a model the Task does not accept, destroys the Sandbox before any Task code runs |
| Daytona | Maps the names to Daytona's GPU types as Harbor does: `h100` and `nvidia-h100-80gb` to `H100`, `h200` and `nvidia-h200-141gb` to `H200`, `rtx-pro-6000` and `nvidia-rtx-pro-6000` to `RTX-PRO-6000`, `rtx-4090` and `rtx-5090` to themselves, ignoring case, and asks for them in the Task's order, which Daytona tries in turn. A Task left with no type is refused before anything is created; one naming no model sends none, so Daytona chooses. `MI355X` is never asked for, as `nvidia-smi` cannot see it to record it |
| QEMU, Firecracker, Orchard, Station | Attach none |

## GPU memory

A Task's `gpu_memory_mb` is what its Sandbox needs on each GPU
([GPUs](../../../../../../docs/specs/task-authoring.md#gpus)), each process's CUDA context
included: a context took 516 MiB with the bare driver API and 608 MiB under PyTorch 2.7 on
an H100 with driver 570, so a Task of two PyTorch processes needs 1216 MiB before its first
tensor. `docker:runc`, `docker:gvisor` and `podman:gvisor` share a GPU among Sandboxes that
name it. Daytona and the clusters give whole GPUs, and Daytona, whose GPU types state no
memory, never checks `gpu_memory_mb`; GCE gives whole GPUs too and offers a Sandbox only the
models whose memory, from its table, is at least its `gpu_memory_mb`. A Docker or Podman
profile gives, as each model's memory, the most it admits a shared Sandbox with on an empty
GPU of it, so a Sandbox that needs more goes to the next listed Provider.

**Admission.** A Docker leaf admits a Sandbox to the Host's GPUs under one lock per Docker
daemon, and the running containers' labels record what each Sandbox holds. A Podman leaf
admits under one lock per store, whose records hold what each Sandbox leased, and reads what
a sharing Sandbox uses from its Sentry's row in nvidia-smi, by the PID its record keeps.
Runs through different daemons or stores on one Host, such as each user's rootless one, see
what each other's Sandboxes use, through nvidia-smi, but not what they reserved and do not
use yet.

| Sandbox | May take a GPU | Of those, takes |
|---|---|---|
| without `gpu_memory_mb` | that no Orbit Sandbox holds | the one with the most free memory |
| with `gpu_memory_mb` | that no Orbit Sandbox holds whole, and whose headroom is at least `gpu_memory_mb` plus the leaf's `gpu_memory_margin_mb` in `sandbox.docker` or `sandbox.podman` (4096 by default) | the one with the most headroom |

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

A Sandbox's memory is its Task's `memory_mb`: a container's limit, a VM's size, a Station
Lane's limit beside its desktop session's. Its kernel decides what dies when that, or the
memory around it such as the Host's, runs out. A Sandbox, or guestd in it, lost after an OOM
kill in it since it started raises `MemoryExhaustedError` ([Episode
protocol](../../../../../../docs/specs/episode-protocol.md#agent-or-oracle)), whose message
gives what showed the kill and, where that evidence says, whose memory ran out.

| Provider | Where the limit is | One process past it | What loses the Sandbox | How Orbit tells |
|---|---|---|---|---|
| `docker:runc` | its cgroup on the Host | killed alone | many processes: the OOM killer reaches supervisord; `/dev/shm`, half its memory, is too small to | Docker's `OOMKilled`, which it sets at any OOM kill in the container and keeps after it stops ([Docker](docker/AGENTS.md#a-sandbox-that-runs-out-of-its-memory)) |
| `docker:gvisor` | its cgroup on the Host, the Sentry's memory included, which the Sentry keeps 16 MiB below | killed alone, by the Sentry | a mounted tmpfs written full: the Sentry ends every process it may choose, guestd among them | the Sentry's `oom_kill`, which a watcher in the sandbox reports, and Docker's `OOMKilled` for the Host's OOM killer ([gVisor](../../../../../../images/runtimes/gvisor/README.md#out-of-memory)) |
| `slurm`, `pbs`, `lsf` | the Sandbox's step on Slurm, its cgroup on PBS and LSF (the whole job's where Orbit cannot split the job's cgroup), the Sentry's memory included | killed alone, by the Sentry | as under `docker:gvisor` | the Sentry's `oom_kill`, which a watcher reports, or the Sandbox's own step counters where available |
| `podman:gvisor` | none of its own: a cgroup around Orbit that limits memory, for every Sandbox together, else none | killed alone by the Sentry at that limit | as under `docker:gvisor` | the Sentry's `oom_kill`, which a watcher reports |
| `firecracker`, `qemu`, Linux | the VM's memory | killed alone | a tmpfs written full; many processes are killed one by one, guestd at times among them | the kernel's OOM-killer lines on the guest's serial console since it booted ([QEMU](qemu/AGENTS.md#a-vm-that-runs-out-of-its-memory)) |
| `gce`, Linux | the VM's memory, which may be more than `memory_mb` ([GCE machines](#gce-machines)) | as under `qemu` | as under `qemu` | the same lines, read through GCE's API (`getSerialPortOutput`) |
| `qemu`, `gce`, Windows | the VM's memory and its page file | its allocation fails | nothing measured | none: Windows has no OOM killer, and a lost guestd is an environment error |
| `daytona` | the sandbox's cgroup, inside it | killed alone | many processes, or a mounted tmpfs written full; Daytona then destroys the sandbox itself | `oom_kill` or `oom` in its `memory.events`, which a watcher reports ([Daytona](daytona/AGENTS.md#a-sandbox-that-runs-out-of-its-memory)) |
| `orchard` | the VM's memory, and the swap macOS keeps on its disk | killed by macOS once swap has nearly filled the disk | processes past memory and free disk freeze the guest | none: the frozen guest answers nothing, and a loss is an environment error ([Orchard](orchard/AGENTS.md#a-macos-vm-that-runs-out-of-its-memory)) |
| `station`, Linux | the Lane's slice on the machine, with its session's 512 MiB | killed alone | guestd, which runs in the slice | `oom_kill` in the slice's `memory.events`, which a watcher reports ([Station](#station)) |
| `station`, Windows | guestd's job, which the session's `explorer.exe` joins, with the session's 512 MiB | its allocation fails | nothing measured | none |
| `station`, macOS | Orbit's watch of the Lane's processes, as root, with the session's 3.5 GiB | the Lane's largest ended by the watch | nothing measured | the watch's count, which a watcher reports |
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
| `station`, Linux | the machine's own, which its Lanes share |
| `daytona` | a tmpfs that root mounts over Daytona's 64 MiB one at start, charged to the sandbox's cgroup ([Daytona](daytona/AGENTS.md#devshm-is-64-mib)) |
| `qemu`, `gce`, `station`, Windows; `orchard`, `station`, macOS | none: Windows and macOS have no `/dev/shm` |
| `fleet` | as on its Node's leaf |

Where gVisor overlays a Sandbox's files, every file written over the image, directories and
links included, also holds about 1.65 KiB of the Sentry's memory, which counts against
`memory_mb`: a million small files unpacked hold about 1.6 GiB. An agent short of memory can
delete files, as on a machine short of disk.

No Sandbox swaps to the Host. Every Docker leaf starts a Sandbox with `--memory-swap` equal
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
| `station`, Linux | the Lane's slice's `TasksMax` |
| `station`, Windows and macOS | none |
| `fleet` | as on its Node's leaf |

## Writable storage

A Sandbox finds its Task's `storage_mb`, 16384 MiB unless the Task names another, free over
its image on a disk of its own when it is ready, and 64 MiB more for what the guest and
Orbit write as it starts; its allocation records that free space, and a write past it fails
with ENOSPC while the Sandbox goes on ([Task
authoring](../../../../../../docs/specs/task-authoring.md#resources-and-network)).

| Provider | The disk |
|---|---|
| `docker:runc`, `docker:gvisor` on a rootful daemon | a sparse ext4 image of its own, laid over its writable layer, its volumes on it and filled from the image ([Docker writable storage](#docker-writable-storage)) |
| `docker:gvisor` on a rootless daemon, `podman:gvisor`, `slurm`, `pbs`, `lsf`, `kubernetes` | a directory that ptq, Orbit's quota FUSE server, serves as a disk of its own, on which gVisor's overlays of its root and its volumes keep their files ([Docker writable storage](#docker-writable-storage), [Slurm writable storage](#slurm-writable-storage)) |
| `docker:runc` on a rootless daemon | none, so the leaf refuses every Sandbox ([Docker writable storage](#docker-writable-storage)) |
| `qemu`, `gce` | the VM's disk, made to hold what its image's root holds, the Sandbox's room and the reserve, and never smaller than the image's disk; the guest extends its root over it when the root is short of that room. A VM image's build has 64 GiB free (`BUILD_VM_STORAGE_MB`) whatever the Task's `storage_mb` |
| `firecracker` | a sparse ext4 the root overlays, keeping no blocks for root ([Firecracker](#firecracker)) |
| `orchard` | the VM's disk, its APFS container grown in the guest ([Orchard disks](#orchard-disks)) |
| `daytona` | Daytona's own, which counts only what the sandbox writes: `storage_mb`, the reserve and the 64 MiB, in whole GiB |
| `station` | none of its own: the machine's filesystems, which its Lanes share and nothing holds them to; a Task asking more than the Lanes' homes have free is refused ([Station](#station)) |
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
none, and a Station's Lanes take none either. [`capprobe.py`](../capprobe.py) shows a
Sandbox's: run as root on the framework's Python, it makes the syscalls each named feature
needs and reports each one's errno. Before any episode, the Run's preflight probes the
features a leaf's selected Tasks need in a throwaway Sandbox of that leaf; a cluster's are
probed in its episodes' jobs, and a scheduler's only by its conformance suite.

| Provider | Gives | How | Lacks, as probed |
|---|---|---|---|
| `docker:runc` | `raw_sockets` | Docker's default capabilities hold `NET_RAW`, so every container has it and none gets a flag | `perf`, `bpf`, `io_uring`, `user_namespaces` and `mount` (`EPERM`, Docker's seccomp filter and capabilities); `fuse` (no `/dev/fuse`) |
| `docker:gvisor`, `podman:gvisor` | `user_namespaces`, `fuse`, `mount`, `raw_sockets`, `nested_containers` | The Sentry implements user namespaces and its own `/dev/fuse`; `mount` adds `--cap-add SYS_ADMIN`; `raw_sockets` runs the container under `runsc-net-raw` and `nested_containers` under `runsc-nested`, so a Sandbox has one of the two ([gVisor](#docker-on-gvisor)) | `perf` (`ENODEV`), `bpf` (`EPERM`) and `io_uring` (`ENOSYS`), whatever is granted |
| `firecracker` | `perf`, `bpf`, `io_uring`, `raw_sockets`, `user_namespaces`, `mount` | The guest's root holds every capability of its own kernel (6.1) | `fuse` (no `/dev/fuse`) |
| `daytona` | `nested_containers`, `fuse`, `io_uring`, `raw_sockets`, `user_namespaces`, `mount` | A sandbox runs in a user namespace whose root holds every capability, with `/dev/fuse`; Daytona grants nothing per sandbox | `perf` (`EACCES`) and `bpf` (`EPERM`), from the runner's kernel; its GPU runners were not probed |

A Task that needs `perf`, `bpf` or `io_uring` runs on Firecracker, or as a VM on QEMU.

## Desktop resolution

Each Provider starts a desktop at the request's `desktop_resolution` and then checks it with
`desktop.require_resolution`, which reads the desktop's size through guestd (Cua Driver's
`get_screen_size`, or a Mac Lane's screen relay); a size the
desktop cannot take is refused, saying which it can.

| Provider | How the desktop is started at the requested size |
|---|---|
| Docker, Daytona, Firecracker | `VNC_RESOLUTION=WIDTHxHEIGHT` in the environment the image's command starts with, which replaces the image's own value; the container base's Xvnc starts at it, as Xvfb does with `-screen 0 ${VNC_RESOLUTION}x24`. Only the image can change a desktop of another size |
| QEMU | QEMU's standard VGA, whose EDID names the size as the display's preferred mode; OVMF sets it at boot, and Linux and Windows keep it. OVMF sets no mode above 3200x1800, which is why `DesktopResolution` stops there |
| GCE | The desktop starts at a size of its display's own and the Provider changes it from inside the guest, refusing a size the display does not offer with those it does. Windows without GPUs draws on GCE's display device through Google's GGA driver, which the base gets as it is imported ([GCE images](#gce-images)), offering 25 modes up to 1920x1440; with GPUs the display device is off and Windows draws on them, whose virtual workstation driver offers 29 up to 7680x4320. The Provider sets the mode with `ChangeDisplaySettingsExW` in the agent's session. Linux draws on GCE's display device with or without GPUs, bound to the `bochs` driver, which offers 11 modes from 640x480 to 1360x768, as it keeps two frames of the screen in the display's 8 MiB; the Provider sets the mode with `xrandr`, as the agent, in its X session |
| Orchard | Each resolution boots its own clone of the framed image, `orbit-framed-<key>-<WIDTHxHEIGHT>`, made on first use with `tart set --display WIDTHxHEIGHTpt`, as Tart keeps a display's size in the VM's configuration. The size is in points: a 1024x768 desktop is 2048x1536 pixels. macOS keeps a display narrower than 1024 points at 1024x768, which is why `DesktopResolution` starts there |
| Station | On Linux `Xvfb -screen` at the size, as the Lane opens; on Windows the Host's Remote Desktop client's `/size`, which the session takes as it signs in; on macOS 1920x1080 alone, a Run of another failing at preflight |

## Agent elevation on Linux and macOS

The Linux framework layer installs `sudo` with the image's package manager when the image
lacks it, and grants nothing. Before any Task code runs, every Linux and macOS Provider but
`station`, whose Lanes never elevate ([Station](#station)), calls `privileges.set_elevation`
through the root guestd, then `privileges.verify_identities`. A verifier runs no agent, so a
verifier's Sandbox leaves the account's elevation as the disk has it; the Linux Providers
still prove the framework's root there, and QEMU and GCE a Windows framework's Administrator
token.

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
before the Task's build runs ([GCE images](#gce-images)): on Windows NVIDIA's whole GRID
driver; on Linux the kernel modules, `nvidia-smi`, and the compute, graphics and video codec
libraries.

## Docker runtimes

A Docker leaf is Docker under one runtime, `docker:<runtime>`. Each entry of `RUNTIMES` in
`docker/provider.py` holds all a leaf knows of its runtime; a runtime is added there and, as
a provider id a Run may name, to `ProviderId` in `orbit.core.config`, which a unit test
checks. Every Docker leaf keeps the Provider name `docker` in its handles.

Its preflight finds each runtime name the Run's Sandboxes need (everything its profiles
declare, for a Node) among those `docker info` lists, registered with exactly the arguments
the runtime takes when Orbit builds it; under a rootless daemon `docker:runc` fails it
([Docker writable storage](#docker-writable-storage)). It starts every Sandbox with
`--runtime` naming the runtime its features need, `runc` included, and refuses one for which
`docker inspect` reports another, so a Host whose daemon defaults to another runtime never
runs a Sandbox there unnoticed. Orbit's own helper containers always run under `runc`.

When guestd fails to start, the Provider reports the session's stderr even if the first
health request encounters a closed pipe. When a session that answered ends unasked,
the Provider waits up to 30 s for the container to stop
and reads its state: a Sandbox in which Docker recorded an OOM kill, or under gVisor its
watcher counted one, was lost to memory ([Memory](#memory)); another stopped container
is reported as the sandbox itself dying, killed from outside on exit code 137 or its main
process exiting with its code; one still running lost only the session. A Sandbox Orbit
stopped itself, by the GPU watchdog, is reported as what Orbit stopped it for.

A sandbox runs its image's command before the Provider confines it, until the network
helper's first run returns, about 0.4 s after `docker run`. A runc sandbox's internal
network has no route off the Host meanwhile, but the Host's ports answer it; a gVisor
sandbox is on its own network unsealed. Only a Sandbox booted from a snapshot runs
code an agent wrote in that time, and its setup phase has the network anyway.

A rootless daemon's bridges are in a network namespace of rootlesskit's, which reaches no
port on the Host's loopback. When `docker info` reports the daemon rootless and its bridges
are in another network namespace than Orbit's, the Provider listens there at each port of
the Gateway and egress proxy its Sandboxes reach and relays each connection to that port on
the Host's loopback ([`docker/rootless.py`](docker/rootless.py)); the seal still admits only
those ports of the Host's address. A relayed connection costs a few tens of microseconds a
round trip, which model traffic does not notice.

Every gVisor Sandbox, and every runc one whose network is not `open`, takes a bridge
network of its own while it lives: a /29 of `10.77.0.0/16` with the Host at its first
address ([`subnets.py`](docker/subnets.py)), chosen at random among those no route in the
daemon's network namespace overlaps, so Docker's own address pools, about 31 networks, stay
for everything else. Docker refuses one that overlaps another of its networks, and the
Provider then tries another, up to 32, so Runs on one daemon need neither a lock nor a
setting. Only the IPv4 subnet is given: a network has IPv6 only when the daemon gives it to
every new network.

## Docker CPU count

A runc Sandbox gets its Task's `cpus` as a CFS quota (`--cpus`), which holds its processes
to that much CPU time but leaves every count of CPUs a program reads at the Host's. A
program that starts a thread or process per CPU would start one per Host CPU and be
throttled to the quota. The Provider makes programs count the Sandbox's CPUs without
changing where its threads run ([`docker/cpus.py`](docker/cpus.py)):

- Every Docker Sandbox gets `OMP_NUM_THREADS`, `PYTHON_CPU_COUNT` and `GOMAXPROCS` of
  `cpus` in its container's environment, which replaces an image's own values. OpenMP
  otherwise takes its thread count from the affinity mask, and OpenBLAS, MKL and PyTorch
  take theirs from OpenMP's variable; coreutils' `nproc` takes it too. Python from 3.13
  returns `PYTHON_CPU_COUNT` from `os.cpu_count()` and `os.process_cpu_count()`, which its
  process pools take, and Go before 1.25 takes its thread count from the affinity mask
  otherwise. A command run with the Task's `[environment].env` gets that on top, as every
  command does. A snapshot keeps its container's variables, and a Sandbox booted from it
  gets its own count again.
- A runc Sandbox also gets a file of its own, mounted read-only over
  `/sys/devices/system/cpu/online`, that lists CPUs `0` to `cpus - 1`. glibc counts online
  CPUs by that file, so `sysconf(_SC_NPROCESSORS_ONLN)`,
  `std::thread::hardware_concurrency()`, Python's `os.cpu_count()` before 3.13 and
  `multiprocessing` count `cpus`, and so does hwloc, which reads it too. The file is made once per count at
  `docker-cpu-online/<count>/online` in Orbit's cache, readable by anyone, since the daemon
  reads it, as root on a root-squashed share too. gVisor's kernel lists the quota's CPUs,
  so a gVisor Sandbox gets no file.

What a runc Sandbox of 4 CPUs counts on a Host of 128 (Docker 26.1.5,
Linux 6.12):

| | The quota alone | With the file and variables |
|---|---|---|
| `nproc` | 128 | 4 |
| `os.cpu_count()`, Python 3.12 and 3.13 | 128 | 4 |
| `multiprocessing.Pool()` and `ProcessPoolExecutor()` workers, Python 3.12 and 3.13 | 128 | 4 |
| OpenMP (libgomp) threads | 128 | 4 |
| PyTorch's threads; OpenBLAS's | 64; 64 | 4; 4 |
| Open MPI's ranks by default (hwloc's cores) | 64 | 4 |
| Go's `GOMAXPROCS`, 1.24; 1.25 | 128; 4 | 4; 4 |
| Node's `os.availableParallelism()`, Java's `availableProcessors()`, Rust's `available_parallelism()` | 4, from the quota | 4 |
| `os.sched_getaffinity(0)`, Go's `runtime.NumCPU()`, Node's `os.cpus()`, `/proc/cpuinfo` | 128 | 128 |

The affinity mask stays the Host's, since only pinning narrows it, and a pinned Sandbox
ran up to five times slower on a busy shared Host
([AGENTS.md](docker/AGENTS.md#a-runc-sandbox-counted-the-hosts-cpus)). So
`sched_getcpu()` returns the Host CPU a thread runs on, which may be past `cpus - 1`; the
libraries checked size nothing they index by it from the online count, and ran on CPUs 100
to 127 of a Sandbox that listed 4. hwloc takes CPUs past the list for offline, so a program
that binds through it binds to Host CPUs among `0` to `cpus - 1`, as Open MPI binds one or
two ranks, which it binds to the first cores without the file too. A process that `sudo`
starts gets sudo's environment, without the variables, and counts by the affinity mask
where they would have applied.

## Docker writable storage

Docker gives a container no writable storage of a fixed size under its containerd image
store, a fresh Docker 29's default, nor under rootless Docker; only the classic `overlay2`
driver on xfs with `pquota`, rootful, enforces one. So under a rootful daemon each Sandbox
gets a disk of its own ([`docker/disk.py`](docker/disk.py)). By default its sparse ext4 image
lives in the volume `orbit-disk-<sandbox id>`. The disk is mounted through a loop device,
sized for the Sandbox's room and what its image holds at its `VOLUME` paths, and bound over
the container's writable
layer by a privileged helper between `docker create` and `docker start`. The daemon must
keep layers as the kernel's overlay (`overlay2`, or containerd's `overlayfs` snapshotter,
for which the Docker CLI must be as new as the daemon). No container names a disk's volume,
so `docker volume prune -a` would remove a running Sandbox's files.

The backing file must not be on ZFS. Orbit checks the actual mount on the Docker daemon's
Host before it attaches a loop. On a Host where Docker keeps volumes on ZFS, set
`[sandbox.docker].disk_dir` to an existing, administrator-controlled directory on another
filesystem. Use the absolute path as seen by the daemon. Both locations need the Host's
free-space reserve. Each volume records its backing file so a change to `disk_dir` applies
to new disks. A snapshot still needs its original directory. Restoring one on ZFS requires
rebuilding it elsewhere. On removal, Orbit waits up to 30 seconds for another helper's lock
on the disk and about 30 seconds after unmount for the loop to release the image. If either
stays held, cleanup reports it and leaves the disk intact for a retry.

A rootless daemon can mount no loop device, so there a `docker:gvisor` Sandbox's disk is a
directory of that volume served by ptq, Orbit's quota FUSE server
([ptq](../../../../../../images/runtimes/gvisor/README.md#ptq)), mounted in rootlesskit's
namespaces and moved into the Sandbox's cgroup, so the page cache of what it writes is the
Sandbox's. gVisor overlays the root and every volume but a container engine's storage with
their file stores on it, so `df` shows the disk on each and a write past it fails with
ENOSPC wherever it lands. The daemon must use the `overlay2` driver, and the Host needs the
user's systemd manager (`systemd-run --user`), `nsenter`, ptq beside `runsc`, and a
data-root on a filesystem with a block map (FIEMAP), as ext4, XFS and Btrfs have and tmpfs
has not. A single writer's `fsync`ed writes run at about a third of their speed without the
disk, as FUSE caps a request at 1 MiB; untarring many small files and installing packages
cost little.

A rootless daemon gives `docker:runc` no disk
([Docker](docker/AGENTS.md#writable-storage)). Every Task has a `storage_mb`, 16 GiB unless
it names another, so under a rootless daemon `docker:runc` serves no Sandbox and names
`docker:gvisor`, whose Sandboxes get a disk there: a Run gives each Sandbox to the next leaf
it lists before it prepares any image, and a Node does not lend `docker:runc`.

## Docker on gVisor

The `docker:gvisor` leaf starts each of its sandboxes under Orbit's build of gVisor's
`runsc` ([gVisor runtime](../../../../../../images/runtimes/gvisor/README.md)): the
container's system calls go to the Sentry, a kernel in user space, so an exploit in the
sandbox must escape the Sentry and then its seccomp filter to reach the Host's kernel. The
image, guestd over `docker exec`, files, the desktop, GPUs and snapshots work as on runc,
and the allocation records the runtime Docker reports.

Every Host registers Orbit's `runsc` in Docker three times, GPUs or not: as `runsc`; as
`runsc-net-raw`, which adds `--net-raw`; and as `runsc-nested`, which adds
`--TESTONLY-nftables`, each with exactly the arguments the [runtime's
README](../../../../../../images/runtimes/gvisor/README.md#install-on-a-host) shows. A
Sandbox runs under `runsc` unless it asks for `raw_sockets` or `nested_containers`; no
profile gives both. The preflight checks that each name the Run's Sandboxes run under is
registered so, that `runsc --version` reports the build this engine runs
(`+orbit.0.1.0.<build>`; a stock `runsc` lacks the rootless and out-of-memory fixes),
and that `runsc flags` lists `-nvproxy-gpu-memory-limit` whenever a Sandbox may share GPUs.
Where `runsc nvproxy list-supported-drivers` does not list the Host's NVIDIA driver, its
profiles offer no GPUs, as its log says: CPU Tasks still run there and GPU Tasks elsewhere.
The first Sandbox of the leaf, a probe of its features or one started for this alone, must
log `Starting gVisor`. A Run with no Task that asks for a container feature starts that
Sandbox for the check alone, about 15 s with the container base.

What differs from runc, as a Task sees it ([`docker/AGENTS.md`](docker/AGENTS.md) records
why):

- **Network.** Each sandbox boots on a bridge network of its own, `orbit-net-<sandbox id>`,
  which no other container joins. The seal is tc filters on `eth0`'s egress, outside the
  sandbox, which pass only its own frames to the Host's address on the Gateway's and, under
  `allowlist` or `blocklist`, the proxy's port; Orbit's chains in netstack refuse at once
  what the seal drops, so a blocked connection fails rather than times out. Root in the
  sandbox can rewrite those chains, but only the filters outside bind it. The filters
  confine IPv4, and the Provider creates the network without IPv6. Docker's embedded DNS
  server answers nothing in netstack, so the Provider writes the default bridge's
  `/etc/resolv.conf`, naming the Host's upstream servers, and the daemon needs its default
  bridge.
- **Memory.** The container's limit is `memory_mb + 108 + memory_mb / 1024` MiB, as the
  Sentry, the gofer and the stubs are charged to it; the allocation records `memory_mb`.
  Orbit's runtime kills in the Sentry, one process at a time, 16 MiB below the limit, and
  `--oom-score-adj 500` ranks every stub above the Sentry and the gofer for the Host's OOM
  killer ([Memory](#memory)).
- **`raw_sockets`**, under `runsc-net-raw`: ping works and a packet socket captures, but
  its writes fail (`ENOTSUP`).
- **`nested_containers`**, under `runsc-nested`, with `--cap-add NET_ADMIN`, `SYS_ADMIN`
  and `SYS_RESOURCE`, which stay in the Sentry. Docker runs nested containers that reach
  the Internet, publish ports, resolve each other on a network of their own and build
  images (Ubuntu's `docker.io`, Docker CE, Debian 12's `docker.io` and `docker:29-dind`);
  Podman runs them on the host network only. An engine's storage is on volumes of its own
  ([Docker volumes](#docker-volumes)), and a nested container has no raw socket.
- **GPUs** are attached as on runc and reached through nvproxy, gVisor's proxy of the
  NVIDIA driver; a Sandbox that shares its GPUs is limited to its `gpu_memory_mb` on each
  ([GPU memory](#gpu-memory)).
- **`sudo`** works: every registration passes `--allow-suid`.
- **`perf_event_open`, `bpf` and `io_uring_setup`** fail whatever is granted.
- **`docker stop`** ends a command without a `SIGTERM` handler at once; files go through
  guestd, never `docker cp`, which a running sandbox does not reliably see.

Creating a Sandbox of the container base's desktop takes about 15 s against runc's 9, and
opening or sealing its egress 1 to 2 s.

## Podman

`podman:gvisor` starts each Sandbox on this machine as a container of rootless Podman under
Orbit's gVisor, for an ordinary account of a workstation, a VM or a cluster's node where
there is no Docker and no root ([`podman/`](podman/provider.py)). A Sandbox is what a
cluster's node runs for one ([Clusters](#clusters)), by the worker's own operations
([`cluster/worker.py`](cluster/worker.py)), run by Orbit rather than by a job.

- **Podman** is `[sandbox.podman].podman`, else the first on `PATH`, else podman-static's
  release (`VERSION` in [`cluster/static_podman.py`](cluster/static_podman.py)), which Orbit
  downloads into its cache and checks against its published SHA-256. Every Podman command
  gets Orbit's own `containers.conf`, `storage.conf`, `registries.conf`, `policy.json` and
  runtime directory, in the store, and none of the machine's or the account's, so a site's
  configuration does not reach it; its locks are files in the store, not the shared-memory
  segment every Podman of the account shares, and Podman is given its runtime directory by
  a short link in `/tmp` ([AGENTS.md](podman/AGENTS.md)). runsc is copied from
  `orbit-gvisor` as a cluster's node copies it.
- **The store**, `[sandbox.podman].store_dir`, `podman` in Orbit's cache by default, holds
  the images prepared for it, each Sandbox's disk and every snapshot. It must be on the
  machine's own disk: one on a network filesystem or without a block map, as tmpfs, is
  refused.
- **The machine** needs `newuidmap` and `newgidmap` (setuid root or with file capabilities)
  and a range of 65,536 subordinate uids and gids for the account, which an administrator
  adds as for a [Slurm compute node](#slurm-compute-nodes); `/etc/subuid` and `/etc/subgid`
  can name it by its numeric UID. It also needs `tc`, `ip`, `nsenter` and `/dev/fuse`. The
  preflight names what is missing.
- **Network.** Each Sandbox has a network namespace of pasta's, whose gateway is not the
  machine's loopback. A seal drops every packet of its interface, outside gVisor; the
  Gateway, and under `allowlist` and `blocklist` the egress proxy, reach the Sandbox's
  loopback through `podman exec`.
- **CPUs and memory.** A Sandbox runs on as many of Orbit's CPUs as it asks for, those the
  fewest Sandboxes of the store run on, and gVisor counts those. It shares the machine's
  memory, which its allocation records as `memory_limited = false`; where Orbit runs in a
  cgroup that limits memory and swap, as a job step does, gVisor keeps every Sandbox below
  that limit.
- **GPUs.** The machine's NVIDIA GPUs that `[sandbox.podman].gpus` names, all by default,
  are leased as Docker's are ([GPU memory](#gpu-memory)) and attached through gVisor's
  nvproxy as Podman's CDI device `nvidia.com/gpu=<UUID>`. A Sandbox's record holds its lease
  from before it starts until it is destroyed: a kept Sandbox keeps its GPUs, and one saved
  as a snapshot, which stops, gives them back. When a Sandbox asks for GPUs, the preflight
  names what is missing: a CDI spec in `/etc/cdi` or `/var/run/cdi` naming each GPU, which
  an administrator generates with `sudo nvidia-ctk cdi generate
  --output=/etc/cdi/nvidia.yaml`, or a driver that `runsc nvproxy list-supported-drivers`
  of Orbit's runsc lists.
- **Retention.** Nothing of Orbit's holds a running Sandbox, so a kept one outlives the
  process that made it; its record in the store, by its handle `podman:orbit-<id>`, lets
  another `orbit` on the machine continue it, list it or destroy it. Its processes stay in
  the cgroup of the process that made it, so a Slurm job step or a systemd service that
  ends takes it with it. A snapshot, `podman:snapshot:<id>`, is an image of the store and
  its volumes' layers there.
- **A shared file system.** `[sandbox.podman].shared_fs_dir`, unset by default, names a
  directory that other machines share, as a cluster's nodes share a home. Each image the
  store prepares, and each snapshot a Run may keep, which a validation round's is not, is
  written out there as a cluster's job writes one, its volume layers beside it; another
  machine of the setting loads it into its own store when it first uses it. A snapshot
  saved on one machine thus continues on another, every machine uses the one image the
  directory records for a Task, as a continuation requires, and `orbit sandbox list` and
  `destroy` on any of them see every snapshot there. A machine drops its copy of a snapshot
  destroyed elsewhere when it next collects its layers.

```toml
[sandbox]
providers = ["podman:gvisor"]

[sandbox.podman]
store_dir = "/local/me/orbit"  # on this machine's own disk; Orbit's cache by default
shared_fs_dir = "~/orbit"      # shared with other machines, as an NFS home; none by default
podman = "/usr/bin/podman"     # by default the first on PATH, else Orbit's static build
gpus = [0, 1]                  # the GPU indices it may lease; default all
gpu_memory_margin_mb = 4096    # free beyond a shared Sandbox's gpu_memory_mb; default 4096
```

If pasta reports `Couldn't open network namespace ... Permission denied`, check the Host's
AppArmor log for a denial on `<store>/xdg/netns/`. Set `[sandbox.podman].store_dir` to a
private directory on a permitted local disk. Changing the store selects a separate set
of images and retained Sandboxes.

Its suites run with `uv run pytest -m needs_podman tests`, with the store in
`ORBIT_TEST_PODMAN_STORE_DIR` where Orbit's cache is on a network filesystem; its GPU suite
also with `ORBIT_TEST_PODMAN_GPU=1` and two GPU indices in `ORBIT_TEST_PODMAN_GPUS`
(`0,1` by default).

## Clusters

On a cluster of Slurm, PBS Professional, Spectrum LSF or Kubernetes, one Provider,
`ClusterProvider`, named by the workload manager, runs each episode in a batch job of its
own; each workload manager's commands are its module's (`cluster/slurm.py`,
`cluster/pbs.py`, `cluster/lsf.py`, `cluster/kubernetes.py`). Orbit runs on a login node,
where the workload manager's commands work, and keeps its files in `shared_fs_dir`, a
directory of the cluster's shared file system that every compute node sees at the same
path; a Run drives that one cluster. The login node starts no Sandbox. Slurm stands for all
four below; [PBS Professional and Spectrum LSF](#pbs-professional-and-spectrum-lsf) and
[Kubernetes](#kubernetes) say what differs.

- **Dispatch** ([`cluster/episodes.py`](cluster/episodes.py)). For each attempt of an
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
- **Images** are prepared on the cluster ([`cluster/images.py`](cluster/images.py)), once
  per key of what goes into them, each in a job of its own on `build_queue`, by default the
  first partition without GPUs, else the first, of 8 CPUs and 32 GiB at most, which runs the
  engine's own Python for the compute nodes ([`cluster/engine.py`](cluster/engine.py)). A
  named image is pinned by its registry's digest and pulled. The job copies each build's
  contexts to `node_local_dir` for Podman's overlay and frees them after that build. Allow
  space for the Task context or the framework and Python contexts together, whichever is
  larger. Podman's Buildah refuses what only BuildKit reads, such as a heredoc in `RUN`. A
  private registry's credentials are those `~/.docker/config.json` saves, so the compute
  nodes must share the account's home for one. A build's `RUN` steps get the node's proxy
  only while no proxy variable holds credentials. The first job of an engine pulls the
  gVisor build `docker:gvisor` runs from GHCR into the cache.
- **Podman** is the static build the [Podman](#podman) Provider downloads, which the login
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
and goes on ([Moves](../../../../../../docs/specs/episode-protocol.md#moves)). Where Slurm
ends a job itself, at its wall time, by preemption or as its node fails, what the job held
since its last snapshot written out is lost.

**Snapshots** are the stopped container committed to the job's store on its node, each
node's to its own ([Snapshots](#snapshots)). The verifier booted from one, a [validation
round](../../../../../../docs/specs/episode-protocol.md#validation-rounds)'s, the next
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

A Sandbox of several [nodes](../../../../../../docs/specs/task-authoring.md#nodes) runs one
gVisor container on each, from the same image; node `k` is the job's `k`-th node, and
commands and files go to node 0. Every node gets the Task's resources, its account's sudo,
the Gateway tunnel and, while sealed, the egress relay and the seal, so every node has the
network its Task asks for.

- **Network.** The nodes share a network of their own, `10.214.0.0/24`, node `k` at
  `10.214.0.<k+1>` on an interface `peers`, with `/etc/hosts` naming each `node<k>`
  ([`cluster/worker.py`](cluster/worker.py)). It runs over WireGuard between routers that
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
  [`orbit-multinode-ssh`](../../../../../../images/framework/multinode-ssh/Dockerfile), and
  [`guestd/nodes.py`](../guestd/nodes.py) starts sshd on each node's `peers` address and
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
([Docker writable storage](#docker-writable-storage)): ptq serves a directory of the job's
store, run by the Sandbox's step in Podman's namespace
([`cluster/worker.py`](cluster/worker.py)). gVisor overlays the root and every volume; a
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
As on PBS and LSF, each episode, and each image's preparation, runs in a job of one node: a
Job of one Pod, which runs Orbit's worker image, `orbit-kubernetes-worker` at the engine's
version unless `worker_image` names another, and the Sandboxes in rootless gVisor. The Pod
runs as the account that submits its Job, whose UID and GID the image takes as it starts.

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
  `list` on Pods and `get` on the claim. A Pod gets no service account token. A Sandbox of
  an `open` Task reaches what its Pod reaches, the cluster's Services and Pods included.
- **Wall time.** The Pod's `activeDeadlineSeconds` is `walltime_minutes` and
  `drain_minutes`, as it runs from before the worker image is pulled. A Job whose node is
  lost ends its episode once the Job controller fails it.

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

## Daytona

Daytona's sandboxes are built for a different trust model than Orbit's, so `daytona/`
works around several of its defaults to hold the same contract; why is in
[`daytona/AGENTS.md`](daytona/AGENTS.md), and operating it in
[`docs/guides/daytona.md`](../../../../../../docs/guides/daytona.md).

| Daytona | What the Provider does |
|---|---|
| Builds sandboxes only from registries registered with the organization, pulling with the oldest entry's credentials for a URL; push credentials expire hourly; a Dockerfile whose build failed fails every later sandbox built from it | `daytona/image.py` adds one layer (`USER root`, and `iptables` if absent), pushes it by digest to Daytona's own registry, and keeps one organization registry entry, `orbit-transient`, holding the current credentials. The sandbox is built `FROM` that digest by a Dockerfile that also names the publication, so an image published again after a failed pull is built afresh |
| Replaces the image's entrypoint and command with its own daemon, which runs every command as the image's final `USER` | Runs guestd as root, from that layer, and starts the image's entrypoint and command itself, detached, as the image's `USER` with its `ENV` and working directory, then waits for the desktop as Docker does |
| Its daemon listens inside the sandbox and runs commands for anyone, as root | `iptables` owner rules reject every other account's connections to it, IPv4 and IPv6; a probe as an agent that may not elevate must fail on every local address, or the sandbox is destroyed. An agent that may elevate is not probed: the daemon gives root nothing it lacks |
| Accepts no connection from the sandbox outward | guestd runs over SSH exec sessions, one of which carries `guestd/tunnel.py` and the [Gateway](#gateway-address) |
| Switches `networkBlockAll` at runtime (Tier 3 or 4 only), asynchronously | `block`, `allowlist` and `blocklist` all seal with `networkBlockAll`; a list reaches its hosts through the tunneled proxy and the [relay](#egress-relay), as on Docker, never Daytona's own allowlist. Every switch waits until a TLS handshake with a public host behaves as the setting says, since under `networkBlockAll` a runner still accepts connections to some ports and passes nothing on them |
| On a GPU runner, names a proxy of its own in every process's environment | guestd starts without the runner's proxy variables, unless the image or Task sets them |
| Serves GPUs, optionally as spot capacity it may reclaim | Asks for the Task's models ([GPU models](#gpu-models)), never spot, and runs `ldconfig` before it reads them ([GPU driver capabilities](#gpu-driver-capabilities)); another count or model, or a GPU the agent cannot open, destroys the sandbox |
| Rate-limits creates, and creates a sandbox even when the caller is cancelled mid-request | A create answered 429 is retried, honoring `Retry-After`, for up to five minutes, and no other failed create is repeated. Every way out of a start deletes what Daytona made; a create whose reply was lost is found by its unique name |
| Gives every sandbox a 64 MiB `/dev/shm` | Mounts a tmpfs of half the sandbox's memory over it as root, before anything else in the sandbox runs ([Memory](#memory)) |
| Shares an organization between tools | Labels live under `orbit.run.*`, and listing and destroying act only on those. Every sandbox has a lifetime (`ttlMinutes`) of `lifetime_hours`, or `retained_lifetime_hours` once kept, so one a crashed run leaves behind is deleted by Daytona |

## Station

`station/` runs Sandboxes in Lanes of one machine the Host reaches over SSH as an
administrator. The [station guide](../../../../../../docs/guides/station.md) says what the
machine needs; [`station/AGENTS.md`](station/AGENTS.md) says why each part is as it is, as
measured.

| Part | Every Station |
|---|---|
| Machine | `machine.py` reaches it with the user's own `ssh`, one session per operation; `provider.py` reads its system and hands the rest to that system's `machine.Backend`, whose probe names what the machine lacks. A Task's image is not used: Task preparation makes none for a Station (`station:<host>`), and a separate verifier on another Provider prepares the Task's own |
| Framework | Installed under a machine-wide lock with `stationctl.py`, the program that runs there as root (the elevated administrator on Windows), and stays between Runs, a version per engine, so Runs of different engines share the machine, a version no Run and no Lane uses going when a Run begins. The first install records what the framework and its Lanes change outside the Lanes; each Run holds a token there while it runs. `orbit station uninstall` (`StationProvider.uninstall`), refused while a Run or a Lane, kept ones included, uses the machine, removes every version and puts the record back |
| Lane | A fresh account for each Sandbox, but on a Mac, which keeps its Lane accounts and puts each back after its Sandbox. Requests wait in the machine's queue (`stationctl create`, a file each, held by its SSH session), first come first served across Runs, with no deadline; only the head opens a Lane, once fewer than the lesser of `lanes` and `Backend.capacity` are open, its CPUs fit beside the open Lanes' declared ones, and its Task's memory and its desktop's fit in physical memory less what the open Lanes hold and what the machine's programs outside Lanes use now (`stationctl.admits`); with no Lane open, one that fits the machine always opens. Each wait's reason is logged. Ready once a capture of its desktop shows more than one colour, when what it takes is measured as the desktop's cost on the machine (`stationctl measure`, the most kept); the cost is the system's default until then. Its Gateway is at a loopback address of its own ([Gateway address](#gateway-address)) |
| Engine paths | A Linux Lane has the paths the engine names on every Sandbox as its own (`Backend.own_paths`). Windows and macOS cannot give it them: each Lane stages in a root of its own below the machine's directory (`Backend.stage_root`), a verification holds the machine's one slot (`stationctl slot`, over an SSH session of its own) while it uses the verifier directory, and a Task that shows its agent the stage that validates is refused |

| Part | Linux (`linux.py`) |
|---|---|
| Framework | `/opt/orbit-station/<version>`: the framework's Python, Cua Driver (`libexec/`, run from `bin/` with the framework's X11 libraries where the machine lacks its own), guestd, `stationctl.py` and, on x86-64, Orbit's X11 (`x11/`: Xvfb, xkbcomp, JWM, dbus-daemon and their libraries, from the image `orbit-station-x11`); the machine's state and the Lanes' directories beside the versions |
| Lane | uid from 61184 on, going round the range and never one whose Lane is not yet swept, expired at once so PAM refuses it everywhere; its own X display and cookie, slice `orbit-<id>.slice` and mount namespace, held by `orbit-<id>-ns.service`, where `/opt/orbit`, `/opt/validation` and `/logs` are its own directories and `/opt/orbit-python` and the machine's Python package directories overlays of its own; desktop cost 512 MiB until measured |
| Desktop | `Xvfb` at the Run's resolution with the Lane's cookie, a session bus and the machine's first X session, screen lockers hidden; for each the machine lacks, the framework's, JWM for the session; guestd starts Cua Driver as the Lane on a socket in its home |
| guestd | Over SSH as root, in a scope of the Lane's slice and in its mount namespace |
| Memory and CPUs | The slice's `MemoryMax` (the Task's memory and the desktop's cost), `CPUQuota`, `TasksMax` and `MemorySwapMax=0`; the scope's `OOMPolicy=continue`, where systemd gives a scope an OOM policy, lets a process past it die alone, which a watcher of the slice's `memory.events` reports. Admission reads physical memory from `/proc/meminfo` (`MemTotal`, `MemAvailable`) and what Lanes use from their slices, less file cache |
| Teardown | `stationctl teardown`: the account (its home `0700` from its creation) expired, the slice's processes killed at once, then every process of its uid, its System V IPC, FUSE mounts, cron and at jobs, queued mail, login record, account, everything its uid owns on a local filesystem (links removed, never followed) and the records kept under its name |
| Sweep | Once no Lane is open, at a Run's end and again at the next Run's start (`stationctl.sweep_linux`): units a Lane woke, services a socket started and empty slices made since the record stopped, and what they made since removed; the account files' backups, at's counter and `lastlog` put back; apport's and exim's locks removed; anything else new reported and left. A Run that begins with no Lane open records the machine again, as its owner left it |
| Uninstall | The sweep, then the mountpoints the install made, every version and the machine's state removed |

| Part | Windows on x86-64 (`windows.py`) |
|---|---|
| Framework | `C:\ProgramData\Orbit\<version>`: the framework's Python, Cua Driver and Git for Windows, the parts every account may read, guestd and `stationctl.py`; `C:\ProgramData\Orbit\python` and `cua-driver`, where every Windows Sandbox has them, junctions to the version of the latest Run to begin. Unpacked under the mutex `Global\OrbitStation`, Git by its own self-extracting archive, with each version's launcher service `OrbitStation-<version>` (`stationctl.py`'s `service` mode), which starts its Lanes' processes. The rest runs in the administrator's elevated SSH session: files arrive as a tar stream that `tar.exe` unpacks, and PowerShell runs scripts with `-File`. Each Run turns Remote Desktop on where it is off, which the uninstall puts back, with Orbit's rules blocking its port from the network |
| Lane | A standard account in Remote Desktop Users with a fresh password, its own loopback address, guestd port and token, and stage root `lanes\<id>\stage`; one at a time on a client edition, where `stationctl start` disconnects another account's active session first, two on Windows Server without the Remote Desktop Session Host role (`capacity`); Home is refused; desktop cost 512 MiB until measured |
| Desktop | The Host's RDP client (`orbit-rdp-client`, FreeRDP 3 in Xvfb, at the engine's version) signs the Lane in at the Run's resolution through the Lane's SSH session, which forwards port 3389 and the Lane's guestd; the password reaches it on its input from a file only the Host's account reads |
| guestd | Started by the launcher as SYSTEM in the Lane's session and reached with the Lane's token. Commands as the agent get the Lane's own environment and token, its `Path` ending in the framework's Git; the framework's own keep their profile, temporary and Python user directories in the Lane's own. CLIs launch through the framework's Git Bash (`git_bash`). Cua Driver runs as the Lane on `\\.\pipe\orbit-cua-driver-<account>`, which a file in its profile names |
| Memory and CPUs | guestd's job, which the session's `explorer.exe` joins: the Task's memory and the desktop's cost of commit, past which an allocation fails whatever the page file, and a hard cap of its share of the CPUs. Admission reads physical memory in use from `GlobalMemoryStatusEx` and what Lanes use as the private working sets of their processes and sessions; the desktop's cost is the Lane's commit |
| Teardown | The jobs end, its stored credentials go as itself, the account is disabled and signed out, its processes end; then its scheduled tasks and firewall rules, account, profile, Windows' records of it by SID, its sessions' keys and devices, and what it owns in shared places |
| Sweep | Once no Lane is open, at a Run's end and the next Run's start (`stationctl.sweep_windows`): LogonUI's last account, service start types, per-session values, the lock screen's cache and devices' deletion dates put back; session devices and keys removed; `wlidsvc` stopped and what it cached since the record removed; what Windows wrote by SID of Lanes torn down within ten minutes removed again. A Run that begins with no Lane open records the machine again, Remote Desktop's state apart |
| Uninstall | The sweep, every version's launcher, Remote Desktop as recorded, `C:\logs` removed where the machine had none; the Host removes the framework's directory once `stationctl` has ended |

| Part | macOS on Apple silicon (`macos.py`) |
|---|---|
| Framework | `/opt/orbit-station/<version>`: the framework's Python, guestd and `stationctl.py`, no Cua Driver; each Run's beginning points `/opt/orbit-python` at its version's Python, made a link where absent, makes `/opt/orbit/logs`, the verifier directory's parent, where absent, and turns Screen Sharing on where it is off (`launchctl enable` and `bootstrap`); the machine's state and the Lanes' directories beside the versions |
| Lane | A Lane account, kept between Sandboxes and removed by the uninstall: the free one used longest ago, or a new one while the Mac has fewer than the Lanes it may open (`stationctl.claim_macos`); a standard account of a random name with a private group, uid from 600, going round to 999 and never one whose key bag the Secure Enclave holds, home `700`, a random password only root keeps, in `com.apple.access_screensharing` where Screen Sharing admits that group alone. Its first Lane signs it in once, clicks through Setup Assistant, logs it out and records its baseline. Each Lane has its loopback address as an alias of `lo0`, an APFS clone of the framework's Python first on the framework's `PATH` and stage root `lanes/<id>/stage`; desktop cost 3.5 GiB until measured |
| Desktop | Its own login session, which Screen Sharing opens beside the console's, 1920x1080 alone, so a Run sets `desktop_resolution = "1920x1080"`, which preflight checks; where Screen Sharing draws it at twice that, as on macOS 27.2, the relay serves it at 1920x1080. `guestd/screen.py`, as root, signs it in, one first login at a time, clicks through Setup Assistant, and stays as the Lane's screen relay, through which `gui.py` takes every capture, key and click |
| guestd | Over SSH as root, through `launchctl asuser`, so everything it starts runs in the Lane's session |
| Memory and CPUs | Orbit's watch, as root, ends the Lane's largest process once its processes take more than the Task's memory and the desktop's cost admission held; nothing limits CPUs. Admission counts the Mac's memory in use as Activity Monitor's Memory Used (`host_statistics64`: anonymous pages less purgeable, wired, compressor) less the Lanes' processes' physical footprint (`proc_pid_rusage`), and opens no Lane beside another while `kern.memorystatus_vm_pressure_level` reports warn or critical |
| Teardown | The screen relay; the Lane's logout by its own loginwindow, which unloads its key bag (`stationctl.logout_macos`), a bag left loaded recorded until the Mac restarts and no Lane opened past 20 of them; its crontab and at jobs and what its agent left running (`stationctl.agent_processes`); the account's home, own temporary folders and launchd overrides as its baseline has them (`stationctl.restore_home_macos`), and what its uid owns elsewhere on the Data volume; loginwindow's records of it, its login records, `/dev/console`'s owner and the `lo0` alias. The account and macOS's daemons of its background domain stay |
| Sweep | Once no Lane is open, at a Run's end and again at the next Run's start (`stationctl.sweep_macos`): loginwindow's records, the first-login marker, `/dev/console`'s owner and at's counter put back as recorded; the verifier directory and loopback aliases removed. A Run that begins with no Lane open records the Mac again, Screen Sharing's state apart |
| Uninstall | Each Lane account removed once CoreMediaIO's register assistant waits on no query (`stationctl.remove_account_macos`), the removed uids passed over again two minutes later; the sweep; the link and directories the install made, every version and the machine's state removed; Screen Sharing turned off where the first install found it off |

A backend fills `machine.Backend`: `probe`, `framework` and `install`, `capacity` (the Lanes
its system allows at once), `open` (how guestd is reached, the Gateway's tunnel and the
desktop), `git_bash` where it brings Git Bash for CLIs, and `stationctl.py`'s functions named
for its system: among them `outside_lanes_mb_*` (what the machine's programs outside Lanes
use), what `desktop_usage_mb` measures of a Lane, and `sweep_*` (what system services wrote
for Lanes after them).

## QEMU

`QemuProvider.create` frames the disk it is handed with `framework.framed_disk`, the
function Task preparation uses for a qcow2 `ref`, so both share one cache in `vm-builds`. A
disk that already carries this framework, such as one Orbit prepared, boots as it is; any
other is framed offline into a [layer](#disk-layers) on its base, once per disk, framework
identity and builder image. A disk pulled from a registry is that base as it is
([registry disks](#registry-disks)); a local disk, which may be compressed and is not
Orbit's to keep, gets an uncompressed copy once per disk and Host, as a compressed one is
decompressed on every read. The resolved image keeps the request's prepared identity and
observes the layer that boots, which the RunLock records.

A VM boots from a qcow2 overlay on that disk, in `qemu/<sandbox id>/`; disks, overlays and
snapshots all live in the Orbit cache (`ORBIT_CACHE_DIR`, `~/.cache/orbit` by default). The
runner opens them with `cache=none,aio=native`, which bypasses the page cache, and ZFS's
cache too, so the Orbit cache belongs on local SSD: from a pool of 5400 rpm disks a Windows
guest took 250 to 310 s to come up rather than 52 s.

### Disk layers

A framed disk, a Linux or Windows Task image and a snapshot are each a qcow2 overlay on the
disk below it, never flattened. Beside each, `<name>.json` records its parent's identity and
its own file's SHA-256; a layer names its parent by a path relative to itself, so the chain
stays whole when the Orbit cache moves, and a chain in which a layer sits on another parent
than its record names is refused before it boots. A cached disk is made again when it is
damaged or no longer matches its record, and is never replaced while a layer sits on it.

- **Linux** is framed by `virt-customize`, whose setup script runs inside libguestfs's
  appliance VM. A Linux Task image is built the same way: the build VM's overlay is framed
  before it boots, `build.sh` runs as root in `/opt/orbit/environment`, and the overlay,
  trimmed by `virt-sparsify --in-place` so the space the build freed is not kept, becomes
  the Task's layer.
- **Windows** is framed by `framework_windows.py` with nothing on the disk executed. Windows
  cannot register a logon task offline, so the framework is a service, `OrbitGuestd`,
  written into the SYSTEM hive, plus files in `C:\ProgramData\Orbit`. A disk that lacks the
  account, automatic sign-in or UAC it needs, or that Fast Startup left hibernated, is
  refused, naming what it lacks. At boot the service starts guestd and Cua Driver on the
  agent's desktop with the account's elevated token, and reads whether the Task grants the
  agent elevation, from the VM's SMBIOS serial on QEMU and the instance metadata attribute
  `orbit-sudo` on GCE; without it guestd runs agent commands with the desktop's limited
  token. A Task image build frames its own overlay before the VM boots, so `build.ps1` runs
  beside the same guestd, and `qemu/ntfs_discard.py` discards the overlay's clusters that
  are only NTFS free space before it is kept.

### Registry disks

`orbit vm-image push` publishes a qcow2, and Task preparation or `orbit vm-image pull`
acquires one, through the OCI distribution API directly, without the Docker CLI or daemon:

- A published disk is a standalone, uncompressed qcow2; `orbit vm-image push` refuses
  compressed clusters. The chunks are compressed on the wire, and a Host keeps the one copy
  it pulled, which reads at full speed under layers and is the base of the layers built on
  it.
- The manifest is an OCI image manifest with `artifactType`
  `application/vnd.orbit.vm-disk.v1` and the empty config. Its layers are the qcow2 file in
  512 MiB chunks, in order, each compressed alone at zstd level 3 as
  `application/vnd.orbit.vm-disk.chunk.v1+zstd`, with the SHA-256 of the uncompressed chunk
  in its `orbit.vm-disk.chunk.digest` annotation. The manifest's `orbit.vm-disk.size` and
  `orbit.vm-disk.chunk-size` annotations give the file and chunk sizes. 512 MiB chunks stay
  far below GHCR's 10 GB layer limit and upload within its ten minutes, four at once, on an
  uplink of 30 Mbit/s or more, and pull as fast as larger ones over parallel connections;
  zstd level 3 because higher levels shrink an already compressed disk little and compress
  far slower.
- A pull, into `vm-images/<manifest digest hex>/` in the Orbit cache, checks every chunk,
  continues a broken read with an HTTP range, and, run again, keeps every chunk that already
  matches. A digest-pinned disk already in the cache is used without asking the registry. A
  push refuses a tag that exists and uploads only the chunks the repository lacks, so a
  publish that stopped can be run again.
- Credentials are Docker's for the registry host, from a credential helper or `auths` in
  `$DOCKER_CONFIG/config.json` (`~/.docker` by default); without them the registry is asked
  anonymously. A registry on `localhost` or a loopback address is reached over plain HTTP,
  any other over HTTPS only.

### Volumes in a VM

A Linux disk's framework runs [`guest_volumes.py`](guest_volumes.py) as the guest boots,
before guestd and any login. It reads the Sandbox's volume candidates, or a snapshot's
volumes for a VM booted from it, from QEMU's firmware configuration (`opt/orbit/volumes`) or
GCE's instance metadata attribute `orbit-volumes`, and mounts at each that is a directory on
the disk, with no link on its way, an overlay of it under `/opt/orbit/volumes/<hash>/upper`
on the same disk. A Windows guest mounts none: a volume stays a directory of its disk.

A separate verifier that views a snapshot's volumes gets the snapshot's disk once guestd
answers, as attaching a copy of a bootable disk at boot could boot it instead: through the
runner's QEMU monitor, or on GCE as a copy in its own zone. A Linux guest mounts the disk's
file system read-only, without replaying its journal, with an overlay of each volume under a
layer of its own. A Windows guest gets a copy-on-write overlay of the disk, mounts its
largest partition under `C:\ProgramData\Orbit\viewed`, and makes each viewed path a junction
there.

## GCE

`GceProvider` runs Linux and Windows VM Tasks on Google Compute Engine, in the Google Cloud
project `sandbox.gce.project`: VMs of the disks QEMU boots, framed with the same guestd,
which the Host reaches only by connections it opens itself. Operating it is in
[`docs/guides/gce.md`](../../../../../../docs/guides/gce.md), and why each choice below was
made in [`gce/AGENTS.md`](gce/AGENTS.md).

| GCE | What the Provider does |
|---|---|
| Boots only whole images of its own format | Makes the disk a Task names, and each build on it, a GCE image of Orbit's own ([GCE images](#gce-images)). A Sandbox's boot disk is made from the image, `pd-balanced` (`hyperdisk-balanced` on G4), sized as on QEMU in whole GiB ([Writable storage](#writable-storage)) |
| Lets a VM without an external address take connections from outside Google Cloud only through IAP, from `35.235.240.0/20` | guestd listens on 7411, which the network's firewall and a Windows guest's own open to IAP's range alone. For each Sandbox the Host runs `gcloud compute start-iap-tunnel` to that port from its loopback ([`gce/iap.py`](gce/iap.py)), starting it again whenever it exits while in use, and, right after a create, on IAP's close codes 4047 (it does not know the instance yet) and 4003 (guestd does not listen yet), for up to 15 minutes. Every connection presents the Sandbox's token, which the Host keeps in `gce/sandboxes/<zone>/<instance>` in the Orbit cache. gcloud runs on Orbit's own interpreter, which has NumPy to mask its WebSocket frames |
| Lets no connection from a VM reach the Host | A guestd connection of its own, through the same tunnel, carries the [Gateway](#gateway-address) and the egress proxy onto the guest's loopback, sealed or not |
| Applies a firewall change to new connections only | `orbit gce setup` makes the network `sandbox.gce.vpc_network`, whose rules deny every Sandbox all egress and let out one tagged `orbit-egress-open`, which also needs an external address ([`gce/setup.py`](gce/setup.py)). Opening gives the instance both and waits until eight TLS handshakes from the guest at once complete, round after round, for 10 s. Sealing takes both away and waits, at most 90 s, until a canary connection the guest keeps using has broken and no handshake completes, twice in a row, then empties the guest's cache of names. A Sandbox created sealed has neither tag nor address |
| Answers every VM at its metadata server, `169.254.169.254`, whatever the firewall: DNS, the instance's metadata, and tokens of its service account | The network's DNS server policy, `<network>-no-metadata-dns`, forwards every query the metadata server takes to an address that answers none, as setup and every run's preflight check. The guest resolves names through `8.8.8.8` and `1.1.1.1` over its own egress, so only while it is open, and a Linux guest names its own host at `127.0.1.1` in `/etc/hosts`, so that `sudo` needs no DNS. No instance has a service account, and its metadata holds only what the guest may read: the grant of elevation (`orbit-sudo`) and the volumes to mount (`orbit-volumes`) |
| Has capacity per zone, and may report a shortage only after the instance appeared | Creates in the first zone of `sandbox.gce.zones` that offers the machine's accelerator. A capacity or quota error moves on to the next zone, once the instance is shown gone, and then to the next machine the Task accepts ([GCE machines](#gce-machines)); when every zone fails, `ProviderCapacityError` names each zone's reason. A Sandbox that boots from a snapshot, or views one's volumes, tries the snapshot's zone first |
| Runs an instance until it is deleted, and may stop it for host maintenance | Every instance has a `maxRunDuration` of `sandbox.gce.lifetime_hours`, or `retained_lifetime_hours` for a kept one, after which GCE deletes it; one that host maintenance stops is not restarted |
| Holds every tool's resources in a project | Instances, disks, snapshots and images are labelled `orbit-run-managed=true`, and instances and their disks also with the episode, role and retention (`orbit-run-episode`, `orbit-run-role`, `orbit-run-retention`); listing and destroying act only on those. A create carries a `requestId`, and one that is cancelled or loses its answer is looked up by name and deleted |

A kept instance, `gce:<zone>/<instance>`, is driven again only from the Host that kept it,
through a new IAP tunnel with the token in its cache; whether it is sealed is read from the
instance, which has no external address while it is.

### GCE images

A GCE image is named by the hash of what it is made from, `orbit-<kind>-<40 hex>`, labelled
`orbit-run-managed=true` and `orbit-run-image=<kind>`, and its description lists the hash
and what it covers. GCE gives no digest of a disk, so that hash is the image's prepared and
observed identity, which the RunLock records beside the image's id. An image of the name
that is `READY` is used as it is, and one that `FAILED` is made again. A Host makes each
under a lock in the Orbit cache (`gce-images/<name>.lock`), and waits, up to an hour, for
one another Host is making ([`gce/images.py`](gce/images.py)):

- **Base**, `orbit-base-…`, per disk, operating system, framework, VM builder and
  adaptation. The disk is framed as for QEMU, but for GCE: a Windows disk's boot service
  opens guestd's port to IAP's range and reads the grant of elevation from the instance's
  metadata. A Linux disk then gets, offline, DHCP in place of the QEMU runner's static
  address, the public resolvers, and a service that binds the `bochs` driver to GCE's
  display. The chain is flattened to a raw disk, packed as GCE imports one, uploaded to
  `sandbox.gce.image_staging_bucket` and made an image that declares `UEFI_COMPATIBLE` and
  `GVNIC`; the upload is then deleted. A Windows disk is imported the same way and boots
  once in a build VM that installs Google's display driver, GGA 1.1.9@23, whose disk is the
  base.
- **Task**, `orbit-task-…`, per base, build context, builder and resources: the Task's
  `build.sh` or `build.ps1` runs in a build VM of the base, by the same build as on QEMU
  ([VM preparation](../../../../../../docs/specs/sandbox-image.md#vm-preparation)), with
  64 GiB free whatever the Task's `storage_mb`; the guest then powers off, and its disk is
  the image.
- **GPU driver.** A Sandbox with GPUs boots an image with NVIDIA's driver, which its build
  VM installs first, on GPUs of the first model GCE offers the Sandbox; a solver without
  GPUs whose verifier boots its image or snapshot with GPUs gets the driver too. One driver
  serves every model, so the image is keyed by the models accepted and the storage; an image
  a Task uses directly gets only the driver, as `orbit-gpu-…`. Windows gets NVIDIA's GRID
  21.1 (621.40) from Google's bucket, checked against its SHA-256. Linux gets Ubuntu's
  signed modules for the base's kernel and the matching 595.91.07 userspace, pinned for
  kernel `6.8.0-151-generic` alone, so a base on another kernel is refused.

A build VM has 2 vCPUs and 4096 MB, as QEMU's, or with GPUs the machine they need; its
network is open and the agent elevated.

### GCE machines

[`gce/machines.py`](gce/machines.py) chooses a Sandbox's machine from its resources and
operating system, on demand only, never Spot or Flex-start:

| Sandbox | Machine |
|---|---|
| Without GPUs | An N2 custom machine of its CPUs, rounded up to 2 to 32 in steps of 2 or 36 to 80 in steps of 4, and its memory, rounded up to 256 MB steps and to at least 0.5 GB a vCPU, extended past 8 GB a vCPU; at most 80 vCPUs and 864 GB |
| T4 (`nvidia-tesla-t4`) | An N1 custom machine with 1, 2 or 4 of them, of its CPUs, one or an even count, and its memory, in 256 MB steps and at least 0.9 GB a vCPU (1 GB with one or two); at most 48 vCPUs and 312 GB with one or two T4s, 96 and 624 GB with four |
| L4 (`nvidia-l4`) | G2: `g2-standard-4` to `-96`, with 1, 2, 4 or 8 |
| A100 40GB (`nvidia-tesla-a100`) | A2 Standard: `a2-highgpu-1g` to `-8g`, and `a2-megagpu-16g` |
| RTX PRO 6000 (`nvidia-rtx-pro-6000`) | G4: `g4-standard-48` to `-384`, with 1, 2, 4 or 8; a `hyperdisk-balanced` boot disk and a gVNIC network interface |
| A100 80GB (`nvidia-a100-80gb`) | A2 Ultra: `a2-ultragpu-1g` to `-8g` |
| H100 (`nvidia-h100-80gb`) | A3 High: `a3-highgpu-8g` alone, as the smaller ones are Spot or Flex-start only; a gVNIC network interface |

On a series of predefined machines the Sandbox gets the smallest with exactly its GPU count
and at least its CPUs and memory. A machine that gives more than the Task declares is used:
the Provider logs a warning naming what it gives, and the allocation records it. A Windows
Sandbox's GPUs are the virtual workstation accelerators, `nvidia-tesla-t4-vws` or
`nvidia-l4-vws`, since with the plain ones Windows offers no mode above 1366x768; a model
without one, or on a series Windows 10 does not run on, is not offered to Windows. The Run's
preflight refuses a GPU Sandbox whose machines no zone of `sandbox.gce.zones` offers.

## Firecracker

`FirecrackerProvider` runs a container Task's prepared image, the one Docker runs, as a
Firecracker microVM with its own kernel. The Host needs Docker, `/dev/kvm` and
`/dev/net/tun`, so macOS and Windows Hosts cannot run it. The runner holds Firecracker
1.17.0 and the guest kernel 6.1.155 its CI publishes, which has no `nf_tables`, so an image
cannot run Docker or iptables-nft inside; the machine has no display device or GPU.

- **The disk.** The image, with the framework layer Docker adds, is exported and written by
  the runner's `mke2fs -d` into an ext4 without a journal, once per image, runner and init,
  in `firecracker-disks/` in the Orbit cache; the container base takes about a minute.
  Every Sandbox of the image mounts it read-only. It is one flat filesystem, so Tasks on
  one base share none of it.
- **The writable disk** is a sparse ext4 the runner makes at start, of the Sandbox's room,
  the reserve and ext4's metadata, with no blocks kept for root, which the init lays over
  the root with overlayfs.
- **The init**, `firecracker/guest_init.py`, is PID 1 on the framework's Python. It mounts
  the kernel's filesystems and `/dev/shm`, half the guest's memory, starts guestd as root,
  and runs the image's `ENTRYPOINT` and `CMD` as Docker would, with its `ENV`, `USER` and
  `WORKDIR` and the request's variables, their output going to `command.log` on the
  writable disk. When the command exits, the microVM stops.
- **The network.** The guest is `172.30.0.2` on the runner's `tap0`, NATed to the runner's
  Docker network; sealing adds the QEMU runner's rules on `tap0`.

## Orchard

Every macOS VM is a fresh Tart VM on the local Orchard controller and worker that
`scripts/setup_macos.py` runs; the Provider reads their address, credentials and Tart
from its state directory, so macOS needs no run settings. Setup and cleanup are in the
[macOS guide](../../../../../../docs/guides/macos-orchard.md), and why each choice below was
made in [`orchard/AGENTS.md`](orchard/AGENTS.md).

A Tart disk is APFS, which only macOS reads, so `orchard/framing.py` frames an image on the
Mac, once per image, framework and account: it clones the image with Tart and has
`framework_macos.sh` change the clone's disk offline. `scripts/setup_macos.py` installs that
script root-owned as `/usr/local/libexec/orbit/framework-macos` with a sudoers rule for it
alone, and the Provider refuses to frame when the installed copy differs from its own. The
framer mounts only the disk's Data volume, without device files or set-uid programs, follows
no link on it and runs none of its programs. It checks that the account it frames for, the
Task's or `admin` for a `build.sh` VM, exists with a home and signs in automatically, then
installs:

- guestd under `/opt/orbit` and a standalone Python at `/opt/orbit-python`, readable by
  every account;
- Cua Driver in `/Applications`, with its Accessibility and Screen Recording grants in the
  system TCC database and the account's approval to capture without the system's window
  picker;
- Remote Login and passwordless sudo for `admin`, the account Orchard logs in as.

The clone then boots once, without the agent or the Driver, until the account is signed in
and its LaunchAgents are registered, and its delivered notifications are cleared, so a
background-item notice does not show at every login. The saved display mode is deleted so
every Sandbox takes its own [resolution](#desktop-resolution), and Software Update is told
to download nothing by itself. The guest then shuts itself down, and the stopped VM becomes
the local Tart image `orbit-framed-<key>`; every Sandbox boots a clone of it, which on APFS
copies no data.

In each Sandbox the agent works in, the Provider starts the Driver in the account's login
session and waits until it captures; desktop pointer actions use `delivery_mode:
foreground`, as the Driver otherwise refuses to move the real pointer over a background
app's window. Elevation for `[agent].sudo` is set at every boot, as on Linux ([Agent
elevation](#agent-elevation-on-linux-and-macos)). `admin` keeps passwordless sudo for Orbit,
which runs as root through it, so a Task running as `admin` must declare `sudo = true`. A
verifier VM gets neither the desktop nor the elevation, and a `build.sh` VM is kept exactly
as the build left it.

Preparing an OCI reference resolves its tag through the registry's manifest without
downloading the disk, and checks the installed framer, the local controller and an ARM64
Tart worker; a local image `build.sh` built is looked up on the worker. The clone pulls a
reference with `--deduplicate`, so a pulled disk shares the chunks it has in common with a
cached image, such as the base's earlier version. Provisioning (1800 s, with queueing and
pulls) and guest readiness (300 s) have separate deadlines.

Orchard credentials travel through verified TLS, never command arguments or Run records, and
remain on the Host; Orchard, Tart and the selected image are trusted infrastructure, and SIP
is unchanged. A kept VM stays running and holds its VM slot. Orchard keeps no labels on a
VM, so each kept VM and each snapshot has a record in `~/.local/share/orbit/macos/retained`,
which `orbit sandbox list` drops once its VM or image is gone. Cleanup checks the VM's name
and UID, waits for the worker to stop it, then deletes it; an ambiguous creation needs an
operator to reconcile it rather than adopting a VM of the same name. A cancelled command, or
one whose channel to the guest is lost or times out, tears the VM down, and evidence not yet
collected can be lost.

### Orchard disks

Tart sizes a disk in whole decimal gigabytes and only grows one, and macOS does not grow its
APFS container into it. So framing grows a framed image's disk once, to the image's own
disk, a default Sandbox's 16384 MiB, the reserve and 8 GiB, its first-login boot grows the
container as root, and it measures what the image holds; a VM of the default `storage_mb` or
less starts on that disk as it is, and a larger one is grown at start. A VM booted from a
snapshot takes from `storage_mb` what the Sandboxes before it wrote once ready, which its
disk records in `/opt/orbit/storage.json`.

### Restricted networking

An `open` Task's VM has Tart's own NAT network throughout. A `block`, `allowlist` or
`blocklist` VM runs on Softnet, Tart's packet filter, which sits on the Mac between the VM
and the Mac's network, outside the guest, where the agent cannot lift it even as root. It
needs:

- Softnet 0.25.0 or later, which `scripts/setup_macos.py` installs on macOS 26 or later as
  `/usr/local/libexec/orbit/softnet`, root-owned and set-user-ID, linked into the worker's
  PATH;
- Orchard 0.57.0 or later, whose worker changes a running VM's Softnet rules in place, and
  Tart 2.34.0 or later, through which it does. Setup pins Orchard 0.58.0 and Tart 2.41.1.

The Provider declares the restricted modes only where setup's Softnet is the worker's, and
provisioning checks the running controller's and Tart's versions, refusing a restricted
Task before any VM exists.

The VM boots on Softnet with every IPv4 address allowed (`netSoftnetAllow = ["0.0.0.0/0"]`)
for the framework's phases. Softnet drops IPv6 in every phase. Sealed, the VM's rules block
`0.0.0.0/0` and allow only:

```text
in proto tcp @host port 22            Orchard's SSH from the Mac, which exec rides on
out proto tcp @host port <Gateway>    the Gateway's port on the Mac
out proto tcp @host port <proxy>      for allowlist or blocklist, the egress proxy's port
```

`@host` is the VM's gateway, the Mac's address on the VM's network. It also answers the
VM's DNS, which stays shut with every other port of the Mac; Softnet answers DHCP itself.
The Gateway relay's connections and guestd's egress relay's send TCP keepalive probes after
a minute of silence, as Softnet forgets a connection idle for five minutes.

A rule change replaces the VM's whole VMSpec and waits until the worker has applied it.
Softnet clears its flow table when the rules change, so the guest sessions close first and
new ones open after ([`orchard/AGENTS.md`](orchard/AGENTS.md)); a worker that restarts the
VM rather than change its rules fails the change. `open_egress` stops guestd's egress relay
before it opens the rules, and so does shutting the guest down for a snapshot or a
`build.sh` image. A VM driven again is sealed when its record's `netSoftnetBlock` is not
empty, and then gets this run's egress relay.

On a shared Mac, Softnet sets `bootpd`'s lease time to 600 seconds and has it ignore DHCP
client identifiers, for every VM and Internet Sharing on the Mac; cleanup leaves that
setting. Any local account can run its set-user-ID program.
