# Providers

Providers turn prepared Task images into Sandboxes. Orbit ships these backends:

| Package | Backend | Prepared input |
|---|---|---|
| `docker/` | local Docker container, a Kata microVM per container ([Kata](#docker-on-kata-containers)), or a container on gVisor ([gVisor](#docker-on-gvisor)) | immutable OCI image identity |
| `cluster/` | a Linux gVisor container on each node a Sandbox spans, in the batch job its episode runs in, on Slurm, PBS Professional or Spectrum LSF ([Clusters](#clusters)) | immutable OCI image identity |
| `qemu/` | QEMU/KVM guest runner | qcow2 disk, or a chain of [layers](#disk-layers) on one |
| `firecracker/` | Linux microVM on Firecracker/KVM | immutable OCI image identity, converted once to an ext4 disk |
| `daytona/` | Daytona cloud container | immutable OCI image identity, pushed by digest |
| `gce/` | Linux or Windows VM on Google Compute Engine ([GCE](#gce)) | a GCE image made from a qcow2 disk and any build on it ([GCE images](#gce-images)) |
| `orchard/` | macOS VM on Orchard/Tart | digest-pinned OCI image, or a local image `build.sh` built |
| `fleet/` | a Sandbox of a Docker, QEMU or Orchard leaf on a Fleet Node ([Fleet](../../../../../../docs/specs/fleet.md)) | what the Node's leaf takes; each Node prepares its own images |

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
| `docker:runc` | Linux containers, on the machine's architecture | the Host's NVIDIA GPUs that `sandbox.docker.gpus` allows, by the models and memory nvidia-smi reports, shared by `gpu_memory_mb` and watched ([GPU memory](#gpu-memory)); none without a working nvidia-smi | yes | `raw_sockets` | — |
| `docker:kata` | Linux containers, on the machine's architecture | none | yes | `perf`, `bpf`, `io_uring`, `raw_sockets`, `user_namespaces`, `mount` | — |
| `docker:gvisor` | Linux containers, on the machine's architecture | as `docker:runc`'s, shared under a limit | yes | `user_namespaces`, `fuse` and `mount`, with `raw_sockets` in one profile and `nested_containers` in another | — |
| `slurm`, `pbs`, `lsf` | Linux containers on the cluster's `architecture`, x86-64 by default; a Slurm Sandbox on up to a partition's `max_nodes` nodes ([Slurm nodes](#slurm-nodes)) | whole GPUs of the partition's model, on each node | yes | as `docker:gvisor`'s | an episode whose job no configured partition holds, with the verifier booted from the solver's snapshot |
| `firecracker` | Linux containers on x86-64, up to 32 CPUs | none | eight in a row | `perf`, `bpf`, `io_uring`, `raw_sockets`, `user_namespaces`, `mount` | — |
| `qemu` | Linux and Windows VMs on x86-64 | none: no Run or Node setting gives it its VFIO pool | yes | none: a VM takes none | — |
| `gce` | Linux and Windows VMs on x86-64, on Google Compute Engine | T4, L4, A100 40GB and 80GB, RTX PRO 6000 and H100, whole; a Windows VM T4 or L4 only ([GCE machines](#gce-machines)) | yes | none: a VM takes none | CPUs, memory or a GPU count that no on-demand GCE machine holds |
| `orchard` | macOS VMs on arm64 | none | yes | none: a VM takes none | an agent account that is root, or `admin` for an agent without `[agent].sudo` |
| `daytona` (scheduler) | Linux containers on x86-64 | Daytona's, whole | no | `nested_containers`, `fuse`, `io_uring`, `raw_sockets`, `user_namespaces`, `mount` | memory that is not whole GiB; `gpu_types` naming no Daytona GPU type |
| `fleet` (scheduler) | what the leaves lent by its registered Nodes that run this engine's framework start, online or not, read once per Run | as those leaves | as those leaves | as those leaves | as those leaves |

Every profile applies `open`, `block`, `allowlist` and `blocklist`, apart from Orchard's,
which applies the last three only where setup's Softnet is the worker's. A Linux Task's
container is x86-64 unless the Run's cluster names another `architecture`, so a Docker leaf
on an arm64 machine serves none. A Docker leaf reads its GPUs' models and memory once, from
nvidia-smi, so a GPU Task goes to the next listed Provider on a Host whose GPUs it does not
accept or that lack the memory it needs. A Node's profiles are its leaves', each limited to
the CPUs and memory the Node lends in all; a Node lends Docker under any of its runtimes,
QEMU and Orchard.

`docker:runc` shares the Host's kernel with its Sandboxes, so a kernel exploit in one
reaches the Host. `docker:kata` and `firecracker` give each Sandbox a VM's kernel and attach
no GPU, so a GPU Task passes them for the next leaf listed; `docker:gvisor` gives each
gVisor's kernel in user space and attaches GPUs through nvproxy, gVisor's proxy of the
NVIDIA driver, whose calls still reach the Host's driver. A Run whose `sandbox.providers`
leaves `docker:runc` out keeps every container Task on a kernel of its own
([Security](../../../../../../docs/specs/security.md)).

## Gateway address

Every Sandbox dials its Gateway at port 7412 (`SANDBOX_GATEWAY_PORT`), whatever port the
Host serves it on; where a tunnel carries it, the egress proxy of an `allowlist` or
`blocklist` Sandbox is at 7413.

| Provider | Where the fixed port leads |
|---|---|
| Docker | `orbit-gateway.internal` names the Host's address on the container's bridge. The helper that holds `NET_ADMIN` in the container's network namespace keeps an `ORBIT_GATEWAY` nat chain sending that address's port 7412 to the Gateway's port; a reattaching run flushes and refills it. `open` Tasks run the helper for this rule alone. Under Kata the helper rewrites the port with tc filters instead ([Kata](#docker-on-kata-containers)); under gVisor the same chain is in the sandbox's own network stack, written by a privileged `docker exec` ([gVisor](#docker-on-gvisor)). Under rootless Docker, whose bridges are in a network namespace of rootlesskit's, the Provider listens at the Gateway's port there and relays each connection to the Host ([Docker runtimes](#docker-runtimes)) |
| QEMU, Firecracker | `172.30.0.1:7412`, the runner's guest bridge, which the runner's `ORBIT_GATEWAY` nat chain sends to the Gateway's port on the Host |
| Daytona, GCE | `127.0.0.1:7412`, where `guestd/tunnel.py` listens on the guest's loopback; its pipe is an SSH session on Daytona and a guestd connection the Host opens on GCE ([`tunnel.py`](tunnel.py)) |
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
| Docker | The stopped container committed to `orbit-snapshot:<sandbox id>`, labelled `orbit.retention=snapshot`; `docker rmi` destroys it and fails while a container uses it. Under rootless gVisor the Sandbox's files are in gVisor's overlays, whose upper layers are exported while it is paused ([Docker writable storage](#docker-writable-storage)) |
| QEMU | The guest shuts down and its overlay becomes `qemu-snapshots/<sandbox id>/disk.qcow2` in the Orbit cache, a [layer](#disk-layers) on the disk it booted from; a snapshot of a Sandbox booted from a snapshot first takes in that snapshot's clusters, so none sits on another. It needs every disk below it, so snapshots are destroyed before `vm-builds` is cleared |
| GCE | The guest shuts down and its boot disk is kept, labelled `orbit-run-retention=snapshot`; `gce/snapshots/<zone>/<disk>.json` in the Orbit cache records it, and its handle is `gce:snapshot:<zone>/<disk>`. A VM boots from a clone of the disk in its zone, GCE making one clone of a disk every 30 s, or elsewhere from a standard snapshot of it made on first need |
| Firecracker | The guest's init stops every process and remounts the writable disk read-only, which then becomes one more read-only layer in `firecracker-snapshots/<sandbox id>/` in the Orbit cache; a microVM stacks eight at most |
| Daytona | None: snapshots count against an organization quota shared with other tools |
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
saves](../../../../../../docs/specs/sandbox-image.md#provider-selection) would exceed eight;
each microVM reports how many more it can save (`saves_left`).

## Volumes

A Provider whose profiles say `volumes` keeps each
[volume](../../../../../../docs/specs/task-authoring.md#volumes) of a Sandbox apart from its
root, on Linux as a filesystem of its own, which its snapshot keeps and which counts toward
`storage_mb` as the root does, and gives a separate verifier on the same leaf a view of it;
Daytona and Orchard keep none, so a separate verifier there gets a copy of every artifact,
as of any other.

| Provider | A volume | A separate verifier's view |
|---|---|---|
| Docker | a named volume of its own, filled from the image; under rootless gVisor, gVisor's overlay of the image's directory | an overlay of the snapshot's stack of layers under a layer of its own ([below](#docker-volumes)) |
| Slurm, PBS, LSF | gVisor's overlay of what the image holds at its path | the stack, read-only, under a new gVisor overlay |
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
read-only under a new overlay. Kata shares a view with its microVM through virtio-fs and
gVisor through its gofer, as any volume.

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
| Docker | `docker:<container>`: `docker inspect` finds the container, whose labels must name it Orbit's, and it must be running the recorded image. Reattaching confines it by the network mode its `orbit.network` label records, which it was started with, whatever the reattaching run asks, re-applies the [Gateway route](#gateway-address) as a reattaching run does and reads the seal back from the container: a runc one is sealed when it is off the default bridge, a Kata one when the seal's drop filter is on `tap0_kata`, a gVisor one when it is on `eth0`'s egress, whose netstack chains are then written again to match. `discard` removes the container and its network; one that is already gone needs nothing |
| QEMU | `qemu:<runner>`: the same for the runner container, whose overlay must sit on the recorded disk. Reattaching refills the runner's `ORBIT_GATEWAY` chain and reads the seal back from its `FORWARD` drop rule. `discard` removes the runner and its overlay |
| Orchard | `orchard:<name>:<uid>`: the VM by its name, which must still have that UID and run the image recorded on this Mac. Reattaching opens new guest sessions; the Gateway relay started at boot outlives the old ones. `discard` deletes the VM unless Orchard replaced it |
| Daytona, Firecracker, GCE, Fleet, clusters | None: their Sandboxes have no handle, and `reattach` refuses |

## GPU models

A Task's `gpu_types` decides which GPU models a Sandbox may get
([GPUs](../../../../../../docs/specs/task-authoring.md#gpus)). Every Provider checks the
models it got with `orbit.core.capability.accepts_model`, which applies that rule.

| Provider | How it gives only the models the Task accepts |
|---|---|
| Docker | Reads the Host's GPUs with `nvidia-smi` and leases only those among `sandbox.docker.gpus`, or among all when it is unset, of an accepted model, whole or by memory ([GPU memory](#gpu-memory)). Too few refuses the Sandbox before it starts, and the container must then show exactly the leased UUIDs. `docker:kata` attaches none: `--gpus` does not reach the microVM; `docker:gvisor` attaches them as runc does ([gVisor](#docker-on-gvisor)). The allocation records each GPU as the Host's `nvidia-smi` reports it |
| Slurm, PBS, LSF | A partition names its one model (`gpu_model`); the job's GPUs are checked against the Task's names, the partition's model and the devices the guest sees |
| GCE | Knows each model by the name `nvidia-smi` gives it (`machines.GPUS`) and asks for those the Task's names accept, in the order of its names, or, when it names none, every model, cheapest first; a Windows Sandbox only T4 and L4, as virtual workstations. The guest's `nvidia-smi` is read once it boots: another count, or a model the Task does not accept, destroys the Sandbox before any Task code runs |
| Daytona | Maps the names to Daytona's GPU types as Harbor does: `h100` and `nvidia-h100-80gb` to `H100`, `h200` and `nvidia-h200-141gb` to `H200`, `rtx-pro-6000` and `nvidia-rtx-pro-6000` to `RTX-PRO-6000`, `rtx-4090` and `rtx-5090` to themselves, ignoring case, and asks for them in the Task's order, which Daytona tries in turn. A Task left with no type is refused before anything is created; one naming no model sends none, so Daytona chooses. `MI355X` is never asked for, as `nvidia-smi` cannot see it to record it |
| QEMU, Firecracker, Orchard | Attach none |

## GPU memory

A Task's `gpu_memory_mb` is what its Sandbox needs on each GPU
([GPUs](../../../../../../docs/specs/task-authoring.md#gpus)), each process's CUDA context
included: a context took 516 MiB with the bare driver API and 608 MiB under PyTorch 2.7 on
an H100 with driver 570, so a Task of two PyTorch processes needs 1216 MiB before its first
tensor. `docker:runc` and `docker:gvisor` share a GPU among Sandboxes that name it. Daytona
and the clusters give whole GPUs, and Daytona, whose GPU types state no memory, never checks
`gpu_memory_mb`; GCE gives whole GPUs too and offers a Sandbox only the models whose memory,
from its table, is at least its `gpu_memory_mb`. A Docker profile gives, as each model's
memory, the most it admits a shared Sandbox with on an empty GPU of it, so a Sandbox that
needs more goes to the next listed Provider.

**Admission.** A Docker leaf admits a Sandbox to the Host's GPUs under one lock per Docker
daemon, and the running containers' labels record what each Sandbox holds. Runs through
different daemons on one Host, such as each user's rootless one, see what each other's
Sandboxes use, through nvidia-smi, but not what they reserved and do not use yet.

| Sandbox | May take a GPU | Of those, takes |
|---|---|---|
| without `gpu_memory_mb` | that no Orbit Sandbox holds | the one with the most free memory |
| with `gpu_memory_mb` | that no Orbit Sandbox holds whole, and whose headroom is at least `gpu_memory_mb` plus `sandbox.docker.gpu_memory_margin_mb` (4096 by default) | the one with the most headroom |

Headroom is `memory.free` less what each Orbit Sandbox sharing the GPU reserved and does not
use yet. The margin is for other tenants' jobs, which grow after they start; it cannot cover
a tenant that starts after admission. Too little refuses the Sandbox with
`ProviderCapacityError`, naming each GPU's free memory, what Orbit reserved there and the
headroom left; a Fleet Node answers with it that it has no room for now. The allocation
records how the Sandbox holds its GPUs (`whole`, `limit` or `watched`), what it reserved on
each, and each GPU's memory when it was admitted.

**Enforcement.** Under `docker:gvisor` a shared Sandbox gets the annotation
`dev.gvisor.flag.nvproxy-gpu-memory-limit=<gpu_memory_mb in bytes>`: an allocation past it
fails as CUDA out of memory (`cudaErrorMemoryAllocation`, `torch.OutOfMemoryError`), a
context that does not fit fails to be created, and the Sandbox goes on
([runtime](../../../../../../images/runtimes/gvisor/README.md#gpu-memory-limit)). Its
preflight, whenever a Sandbox may share GPUs, checks that `runsc flags` lists
`-nvproxy-gpu-memory-limit`, which only Orbit's build has. Under `docker:runc` nothing holds
a process to a device memory limit, so every selection (`orbit run`, `orbit calibrate`, a
reverification) says once, for the leaf and how many Sandboxes it serves so: `note
docker:runc watches the gpu_memory_mb of N Sandboxes rather than enforcing it: a process
past its share is killed`.

**Watchdog.** Each Docker leaf of a process, the Run's or a Node agent's, watches its shared
Sandboxes every 5 s while that process holds them, comparing the memory of each Sandbox's
processes on each GPU with its share.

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
| `docker:kata` | the microVM's memory | killed alone | a mounted tmpfs written full; many processes are killed one by one | `oom_kill` or `oom` in the container's `memory.events` in the guest, which a watcher there writes to a `docker exec` session: Docker records no OOM kill in the guest |
| `slurm`, `pbs`, `lsf` | the Sandbox's step on Slurm, its cgroup in the job on PBS and LSF, the Sentry's memory included | killed alone, by the Sentry | as under `docker:gvisor` | the Sentry's `oom_kill`, which a watcher reports |
| `firecracker`, `qemu`, Linux | the VM's memory | killed alone | a tmpfs written full; many processes are killed one by one, guestd at times among them | the kernel's OOM-killer lines on the guest's serial console since it booted ([QEMU](qemu/AGENTS.md#a-vm-that-runs-out-of-its-memory)) |
| `gce`, Linux | the VM's memory, which may be more than `memory_mb` ([GCE machines](#gce-machines)) | as under `qemu` | as under `qemu` | the same lines, read through GCE's API (`getSerialPortOutput`) |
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
| `docker:kata` | half the microVM, its guest's own: Kata ignores `--shm-size` ([Docker](docker/AGENTS.md#the-size-of-devshm)) |
| `slurm`, `pbs`, `lsf` | Podman's `--shm-size`, a tmpfs on the node that runsc reaches through its gofer, charged to the Sandbox's step or cgroup |
| `firecracker`, `qemu`, `gce`, Linux | half the guest's memory, its kernel's default |
| `daytona` | a tmpfs that root mounts over Daytona's 64 MiB one at start, charged to the sandbox's cgroup ([Daytona](daytona/AGENTS.md#devshm-is-64-mib)) |
| `qemu`, `gce`, Windows; `orchard` | none: Windows and macOS have no `/dev/shm` |
| `fleet` | as on its Node's leaf |

Where gVisor overlays a Sandbox's files, every file written over the image, directories and
links included, also holds about 1.65 KiB of the Sentry's memory, which counts against
`memory_mb`: a million small files unpacked hold about 1.6 GiB. An agent short of memory can
delete files, as on a machine short of disk.

No Sandbox swaps to the Host. Every Docker leaf starts a Sandbox with `--memory-swap` equal
to `--memory`, under every runtime. Docker's default, twice `--memory`, let one process of a
512 MiB runc Sandbox hold 1008 MiB on a Host with 8 GiB of swap, and 504 MiB in another run
there, against 504 MiB without swap; one of a 512 MiB gVisor Sandbox held 1112 MiB. Under
Kata the flag only sets the guest container's `memory.swap.max` to 0: the microVM has no swap
and its size is unchanged, and Kata's cgroup on the Host has no limit either way. The Linux
VMs have no swap: the VM base, built from `ubuntu:24.04`, and Firecracker's microVM, built
from the Task's image, have neither a swap file nor a swap partition. Windows keeps its page
file and macOS its swap on the guest's own disk, part of what the VM holds.

## Processes

Every container Sandbox but Kata's holds about 16,384 tasks, its processes and their threads
together (`SANDBOX_PIDS_LIMIT` in `orbit.core.sandbox`), as a Daytona sandbox does: past it
a fork or a new thread fails with `EAGAIN` and the Sandbox goes on. Every Sandbox on a Host
still shares its process table, and every one whose processes run as one uid that uid's
process limit.

| Provider | The limit |
|---|---|
| `docker:runc` | `--pids-limit 16384`, the container's cgroup on the Host |
| `docker:gvisor` | the Sentry's own `pids.max`, which the Provider sets through guestd before setup, and `--pids-limit 50176` on the Host for the Sentry, the gofer and the stubs ([Docker](docker/AGENTS.md#a-gvisor-sandbox-at-its-pids-limit-exited-whole)); gVisor also kills a process past 4,095 threads |
| `docker:kata` | none: the microVM's tasks are its kernel's, which `--pids-limit` does not reach (300 forks went on under a limit of 100) and only its memory bounds; none is on the Host's process table |
| `slurm`, `pbs`, `lsf` | the Sentry's own, as on `docker:gvisor` |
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
| `docker:runc`, `docker:gvisor`, `docker:kata` on a rootful daemon | a sparse ext4 image of its own, laid over its writable layer, its volumes on it and filled from the image ([Docker writable storage](#docker-writable-storage)) |
| `docker:gvisor` on a rootless daemon, `slurm`, `pbs`, `lsf` | a directory that ptq, Orbit's quota FUSE server, serves as a disk of its own, on which gVisor's overlays of its root and its volumes keep their files ([Docker writable storage](#docker-writable-storage), [Slurm writable storage](#slurm-writable-storage)) |
| `docker:runc` on a rootless daemon | none: the leaf measures what the Sandbox writes and ends it past `storage_mb` ([Docker writable storage](#docker-writable-storage)) |
| `qemu`, `gce` | the VM's disk, made to hold what its image's root holds, the Sandbox's room and the reserve, and never smaller than the image's disk; the guest extends its root over it when the root is short of that room. A VM image's build has 64 GiB free (`BUILD_VM_STORAGE_MB`) whatever the Task's `storage_mb` |
| `firecracker` | a sparse ext4 the root overlays, keeping no blocks for root ([Firecracker](#firecracker)) |
| `orchard` | the VM's disk, its APFS container grown in the guest ([Orchard disks](#orchard-disks)) |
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
| `docker:kata` | `perf`, `bpf`, `io_uring`, `raw_sockets`, `user_namespaces`, `mount` | The microVM (guest kernel 6.18) runs no seccomp filter, so the first five need no flag; `mount` adds `--cap-add SYS_ADMIN` to the container that asks, without which it fails with `EPERM` | `fuse` (no `/dev/fuse`) |
| `docker:gvisor` | `user_namespaces`, `fuse`, `mount`, `raw_sockets`, `nested_containers` | The Sentry implements user namespaces and its own `/dev/fuse`; `mount` adds `--cap-add SYS_ADMIN`; `raw_sockets` runs the container under `runsc-net-raw` and `nested_containers` under `runsc-nested`, so a Sandbox has one of the two ([gVisor](#docker-on-gvisor)) | `perf` (`ENODEV`), `bpf` (`EPERM`) and `io_uring` (`ENOSYS`), whatever is granted |
| `firecracker` | `perf`, `bpf`, `io_uring`, `raw_sockets`, `user_namespaces`, `mount` | The guest's root holds every capability of its own kernel (6.1) | `fuse` (no `/dev/fuse`) |
| `daytona` | `nested_containers`, `fuse`, `io_uring`, `raw_sockets`, `user_namespaces`, `mount` | A sandbox runs in a user namespace whose root holds every capability, with `/dev/fuse`; Daytona grants nothing per sandbox | `perf` (`EACCES`) and `bpf` (`EPERM`), from the runner's kernel; its GPU runners were not probed |

## Desktop resolution

Each Provider starts a desktop at the request's `desktop_resolution` and then checks it with
`desktop.require_resolution`, which reads Cua Driver's `get_screen_size`; a size the
desktop cannot take is refused, saying which it can.

| Provider | How the desktop is started at the requested size |
|---|---|
| Docker, Daytona, Firecracker | `VNC_RESOLUTION=WIDTHxHEIGHT` in the environment the image's command starts with, which replaces the image's own value; the container base's Xvnc starts at it, as Xvfb does with `-screen 0 ${VNC_RESOLUTION}x24`. Only the image can change a desktop of another size |
| QEMU | QEMU's standard VGA, whose EDID names the size as the display's preferred mode; OVMF sets it at boot, and Linux and Windows keep it. OVMF sets no mode above 3200x1800, which is why `DesktopResolution` stops there |
| GCE | The desktop starts at a size of its display's own and the Provider changes it from inside the guest, refusing a size the display does not offer with those it does. Windows without GPUs draws on GCE's display device through Google's GGA driver, which the base gets as it is imported ([GCE images](#gce-images)), offering 25 modes up to 1920x1440; with GPUs the display device is off and Windows draws on them, whose virtual workstation driver offers 29 up to 7680x4320. The Provider sets the mode with `ChangeDisplaySettingsExW` in the agent's session. Linux draws on GCE's display device with or without GPUs, bound to the `bochs` driver, which offers 11 modes from 640x480 to 1360x768, as it keeps two frames of the screen in the display's 8 MiB; the Provider sets the mode with `xrandr`, as the agent, in its X session |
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
the runtime takes when Orbit builds it, or, for a containerd shim's name such as
`io.containerd.kata.v2`, the shim `containerd-shim-kata-v2` on the PATH Docker runs it
from, and checks its devices. It starts every Sandbox with `--runtime` naming the runtime
its features need, `runc` included, and refuses one for which `docker inspect` reports
another, so a Host whose daemon defaults to another runtime never runs a Sandbox there
unnoticed. Orbit's own helper containers always run under `runc`.

When a guestd session ends unasked, the Provider waits up to 30 s for the container to stop
and reads its state: a Sandbox in which Docker recorded an OOM kill, or under gVisor or Kata
its watcher counted one, was lost to memory ([Memory](#memory)); another stopped container
is reported as the sandbox itself dying, killed from outside on exit code 137 or its main
process exiting with its code; one still running lost only the session. A Sandbox Orbit
stopped itself, by the GPU watchdog or the storage watch, is reported as what Orbit stopped
it for.

A sandbox runs its image's command before the Provider confines it, until the network
helper's first run returns, about 0.4 s after `docker run`. A runc sandbox's internal
network has no route off the Host meanwhile, but the Host's ports answer it; a Kata or
gVisor sandbox is on its own network unsealed. Only a Sandbox booted from a snapshot runs
code an agent wrote in that time, and its setup phase has the network anyway.

A rootless daemon's bridges are in a network namespace of rootlesskit's, which reaches no
port on the Host's loopback. When `docker info` reports the daemon rootless and its bridges
are in another network namespace than Orbit's, the Provider listens there at each port of
the Gateway and egress proxy its Sandboxes reach and relays each connection to that port on
the Host's loopback ([`docker/rootless.py`](docker/rootless.py)); the seal still admits only
those ports of the Host's address. A relayed connection costs a few tens of microseconds a
round trip, which model traffic does not notice.

Every Kata or gVisor Sandbox, and every runc one whose network is not `open`, takes a bridge
network of its own while it lives: a /29 of `10.77.0.0/16` with the Host at its first
address ([`subnets.py`](docker/subnets.py)), chosen at random among those no route in the
daemon's network namespace overlaps, so Docker's own address pools, about 31 networks, stay
for everything else. Docker refuses one that overlaps another of its networks, and the
Provider then tries another, up to 32, so Runs on one daemon need neither a lock nor a
setting. Only the IPv4 subnet is given: a network has IPv6 only when the daemon gives it to
every new network.

## Docker CPU count

A runc Sandbox gets its Task's `cpus` as a CFS quota (`--cpus`), which holds its processes
to that much CPU time but leaves every count of CPUs a program reads at the Host's, and a
Kata VM has a vCPU more than `cpus`. A program that starts a thread or process per CPU
would start one per Host CPU and be throttled to the quota. The Provider makes programs
count the Sandbox's CPUs without changing where its threads run
([`docker/cpus.py`](docker/cpus.py)):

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
  reads it, as root on a root-squashed share too. gVisor's kernel lists the quota's CPUs
  and a Kata VM its own, so neither gets the file: a Kata Sandbox's `os.cpu_count()` before
  Python 3.13 counts `cpus + 1`.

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
gets a disk of its own ([`docker/disk.py`](docker/disk.py)): a sparse ext4 image in the
volume `orbit-disk-<sandbox id>`, mounted through a loop device, sized for the Sandbox's
room and what its image holds at its `VOLUME` paths, and bound over the container's writable
layer by a privileged helper between `docker create` and `docker start`. The daemon must
keep layers as the kernel's overlay (`overlay2`, or containerd's `overlayfs` snapshotter,
for which the Docker CLI must be as new as the daemon). No container names a disk's volume,
so `docker volume prune -a` would remove a running Sandbox's files.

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

Under a rootless daemon `docker:runc` holds a Sandbox to its `storage_mb` as Kubernetes
holds a Pod to its `ephemeral-storage`
([`docker/storage.py`](docker/storage.py)): while a Run or a Node drives it, as often as the
room it has left asks ([`storage.py`](storage.py)), the leaf counts what the Sandbox has
written over its image, from outside its reach. A helper container of its own,
`orbit-meter-<sandbox id>`, mounts the directory of its writable layer on the Host
read-only, with its volumes, and counts their blocks with `du`. That directory is the upper
directory a classic graph driver names, and under the containerd image store, whose
Sandboxes Docker 29 names none for, the `upperdir` of the overlay mounted as the container's
root, which the mount table of the process answering on the daemon's socket shows while the
container runs. A driver that keeps no upper directory, zfs, btrfs or vfs, or the
containerd store's native snapshotter, leaves the layer to Docker's own count, `SizeRw` of
`docker container inspect --size` ([Docker](docker/AGENTS.md#a-sandboxs-layer-took-a-minute-to-measure-under-fuse-overlayfs)).
Once what it wrote passes `storage_mb` MiB the leaf kills the container and logs, in the
phase of the command that ran last, `Orbit's storage watch stopped the Sandbox: it wrote
4102 MiB over its image, past the 4096 MiB its Task declares`; the Sandbox's next call, and
one that waits on it then, raises `StorageExhaustedError` with the same sizes, which ends the
Episode as `storage_exhausted`
([Episode protocol](../../../../../../docs/specs/episode-protocol.md#agent-or-oracle)). A
Node's leaf measures as a Run's does, and the error crosses to the Run by name. Under the
containerd image store Docker's count is the meter's to the byte; measured by it, Docker
29.1.3 rootful and 29.9.3 rootless, both on ext4, counted alike, and so did every runtime:

| Written in the Sandbox | Counted |
|---|---|
| A file | its blocks, at the next measurement: 200 MiB written with `dd` were counted 0.2 to 1 s after `dd` began |
| A file deleted | no longer |
| A sparse file | the blocks it holds: 10 GiB made with `truncate` count nothing, 300 MiB made with `fallocate` count 300 MiB |
| Empty files | their directories' blocks: 100,000 count 2.5 MiB |
| A file deleted while a process holds it open | nothing, though it holds the Host's disk until it is closed |
| `/dev/shm` or another tmpfs | nothing: it is memory, which `memory_mb` holds |
| A [volume](#volumes), a volume artifact's or a container engine's storage | its blocks, at the same measurement, by a helper container that mounts the volume read-only, less what it held as the Sandbox started: Docker sizes a volume only in `docker system df -v`, which sizes every volume and layer of the daemon, in 4 to 6 s with 80 volumes, and fails when a container goes meanwhile |

What Orbit writes counts as the Sandbox's own, as on a disk of that size: a ready Sandbox of
the container base has written 3.4 MiB, and 16 MiB 30 s later, the framework's Python
caches and the desktop's start, before setup and the Harness's installation add theirs.

A measurement walks the writable layer and the volumes, so its cost grows with the files in
them, and a Sandbox goes on writing until the next one. One measurement of a Sandbox of the
container base by its meter, and in brackets Docker's own count, in November 2026:

| Daemon | Nothing written | Files of 1 KiB |
|---|---|---|
| Docker 29.1.3, rootful, containerd image store, NVMe (Linux 7.0, 112 cores) | 0.06 s (0.03 s) | 100,000: 0.37 s (0.49 s) |
| Docker 26.1.5, rootful, `overlay2`, ext4 (Linux 6.12, 128 cores) | 0.18 s (0.05 s) | 100,000: 0.51 s (0.49 s) |
| Docker 29.1.3, rootless, fuse-overlayfs, ZFS (Linux 7.0, 112 cores) | 0.07 s (60 s) | 10,000: 0.11 s (38 s) |

On a ZFS data root a file's blocks are counted once ZFS commits them, 4 to 5 s after they are
written. A Sandbox writing with `dd` as fast as it can wrote 0.95 GB/s under runc, in bursts
of up to 2 GiB a second, 0.85 GB/s under gVisor and 0.4 GB/s under Kata on a rootful NVMe
Host, and about 0.2 GB/s for 10 s, then 0.05 GB/s, under rootless Docker 29.9.3 on a busy
disk array. So a Sandbox may write about 5 GiB past its limit on a fast disk before it
ends, and all of a Host's Sandboxes together no more than its disk takes in 5 s, which the
Host keeps free.
In the Sandbox, `df` shows the Host's disk, and a write past the limit succeeds until the next
measurement ends it.

## Docker on Kata Containers

The `docker:kata` leaf starts each of its sandboxes with `--runtime
io.containerd.kata.v2`: each container is then a QEMU microVM with a guest
kernel of its own, so a kernel exploit in the sandbox reaches that kernel and must still
escape QEMU to reach the Host. The image, guestd over `docker exec`, files, uploads, the
desktop and snapshots work as on runc, and the allocation records the runtime Docker
reports. Each row below was measured with Kata 4.3.1
(its Rust runtime, QEMU, guest kernel 6.18.56) under Docker 29.1.3 and containerd 2.2.2.

A Host enables it without touching the daemon: unpack Kata's `kata-static` release into
`/opt/kata`, link `/opt/kata/runtime-rs/bin/containerd-shim-kata-v2` into `/usr/local/bin`,
which is on the daemon's PATH, and load `vhost_vsock`. Docker runs a containerd shim named
in `--runtime` from its PATH, so `daemon.json` and a restart are not needed. Kata's default
configuration is used as it ships.

| Kata | What the Provider does |
|---|---|
| Moves every frame between the VM's tap (`tap0_kata`) and the container's veth with tc filters, at preference 49152, so netfilter in the sandbox's namespace never sees the guest's traffic: the runc helper's rules would neither route the Gateway nor confine the Host | The same helper puts tc filters ahead of Kata's, in that namespace, outside the VM. Port 7412 to the Host's address is rewritten to the Gateway's port, and replies back (`pedit` and `csum`; 64 MiB each way came through intact). A sandbox that is not `open` reaches no other port of that address, and its proxy port only under `allowlist`. Root in the VM writes any frame, so these filters pass only a frame from the sandbox's own MAC and address to the bridge's MAC: one with another source, one to another MAC and an ARP reply claiming another address are dropped (measured). Toward the VM they pass only a frame from the bridge's MAC and the Host's address to the sandbox's MAC, which the guest takes from the veth (measured), and the Host's own ARP. A reattaching run replaces only the Gateway and proxy filters |
| Hands the VM its networks at boot: `docker network connect` succeeds and the VM never sees the network | The sandbox boots on a bridge network of its own, `orbit-net-<sandbox id>`, which no other container joins, so frames another container writes as the Host never reach it (measured). The network is not internal, an `open` Task's included: egress opens by removing the seal and leaves through the network's NAT. Sealing adds filters that drop every frame but those to and from the Host's address, ARP included, so it reaches neither the Internet nor another container; while it is open, the Host's other addresses are reached as any other host is. A sandbox that is not `open` starts sealed: the filters are in place before guestd connects, though the image's own command starts before them. Sealing again replaces each filter in place, so a drop is never missing; opening egress removes them and checks that no drop filter is left. Destroying the sandbox removes its network |
| Docker's embedded DNS server, `127.0.0.11` on any network but the default bridge, is served through netfilter in the namespace and out of the guest's reach: a lookup failed | As the sandbox starts, the Provider writes over its `/etc/resolv.conf` the one Docker gives a container on the default bridge, which names the Host's upstream servers, read once by a helper there, so the daemon needs its default bridge; the file stays the container's own and writable |
| Makes the VM exactly the container's memory limit; the guest kernel and agent take about 96 MiB plus 2.5 % of it (512 MiB declared left 395 MiB usable, against 504 MiB on runc) | Starts the VM with `memory_mb + 96 + memory_mb / 40` MiB, which leaves the Task's processes at least what runc gives them; the allocation records `memory_mb`. With the base image's desktop running in 512 MiB, one process then held 312–320 MiB against 240–288 MiB on runc: in a VM the kernel's own work for the desktop is not charged to the container |
| Gives the VM one vCPU more than `--cpus` and applies the quota in the guest's cgroup | Nothing: the quota holds, and `nproc` and OpenMP count `cpus` by the variables every Docker Sandbox gets ([Docker CPU count](#docker-cpu-count)); `os.cpu_count()` before Python 3.13 counts `cpus + 1` |
| Cannot take Docker's `--gpus` | Its profile attaches no GPUs |
| Drops what a filter drops: tc cannot answer with a rejection, so a sealed guest's DNS lookup took 112 s to fail, and broke sudo's first use when the guest did not yet list its own host name | A sandbox that can be sealed gets `NET_ADMIN`, and the framework removes the guest's default route while it is sealed and restores it when it opens. What runc's internal network refuses then fails at once here too; only a blocked port of the Host's address, which stays on-link, times out. The capability works inside the VM only: root there that re-adds the route makes failures slow again, and still reaches nothing. The framework removes the route through guestd, which holds only the container's own capabilities, so root that replaces the framework's Python gains nothing at its next start |
| Runs no seccomp filter in the guest (`disable_guest_seccomp`) | Nothing: the VM is the boundary, and the filters are outside it |
| Writes Docker's `/etc/hosts`, `/etc/hostname` and `/etc/resolv.conf` into the container's own files, where runc mounts them | A snapshot keeps them; a Sandbox booted from it gets its own, a moment after it starts |
| Shares the container's root filesystem with the guest over virtio-fs | Nothing; see the costs below |
| Leaves `docker exec` running after the microVM's hypervisor was killed from outside, as by the Host's OOM killer, though Docker reports the container exited | Waits on each Kata container and ends guestd's sessions once it stops, so the loss is explained as on runc |

What it costs, measured on the `example-task` and `tool-smoke` Tasks of ale-tasks-base
(the container base with its desktop; 1 CPU, 4096 MB, `block`), five sandboxes of each per
runtime, one at a time, on a 112-core Host whose load stayed between 26 and 38 from other
work. Medians, with the range:

| | runc | Kata |
|---|---|---|
| `create` until ready, Gateway route and seal included | 8.0 s (7.4–10.1) | 10.1 s (8.7–11.4) |
| Host memory of an idle sandbox (its cgroup, QEMU and virtiofsd included) | 459 MiB (458–474) | 1119 MiB (1080–1146) |
| Host memory after writing and reading 1 GiB and reading `/usr` | 627 MiB | 3230 MiB: the guest's page cache is not returned |
| guestd `exec` of `true`, round trip | 1.5 ms (1.2–2.0) | 9.0 ms (6.5–11.5) |
| CPU: Python loop; SHA-256 | 2.53 s; 362 MiB/s | 2.06 s; 341 MiB/s |
| 1 GiB written and `fsync`ed; read back | 1256; 8209 MiB/s | 203; 1724 MiB/s |
| 4 KiB files created; read; deleted, per second | 18802; 77791; 73307 | 3122; 4198; 7079 |
| `/usr` read on first touch | 21186 files/s, 428 MiB/s | 2702 files/s, 55 MiB/s |
| Snapshot (`docker stop`, `docker commit`) | 23.6 s (20.7–24.3) | 27.0 s (25.2–30.1) |

Compute runs at native speed; the root filesystem over virtio-fs, with Kata's default
`virtio_fs_cache = "auto"`, is 5 to 20 times slower than overlayfs, and file-heavy Tasks
pay for it most.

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
that `runsc nvproxy list-supported-drivers` lists the Host's NVIDIA driver whenever GPUs may
be attached, and that `runsc flags` lists `-nvproxy-gpu-memory-limit` whenever a Sandbox
may share GPUs. The first Sandbox of the leaf, a probe of its features or one started for
this alone, must log `Starting gVisor`. A Run with no Task that asks for a container
feature starts that Sandbox for the check alone, about 15 s with the container base.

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

## Clusters

On a cluster of Slurm, PBS Professional or Spectrum LSF, one Provider, `ClusterProvider`,
named by the workload manager, runs each episode in a batch job of its own; each workload
manager's commands are its module's (`cluster/slurm.py`, `cluster/pbs.py`,
`cluster/lsf.py`). Orbit runs on a login node, where the workload manager's commands work,
and keeps its files in `shared_fs_dir`, a directory of the cluster's shared file system that
every compute node sees at the same path; a Run drives that one cluster. The login node
starts no Sandbox. Slurm stands for all three below; [PBS Professional and Spectrum
LSF](#pbs-professional-and-spectrum-lsf) says what differs.

- **Dispatch** ([`cluster/episodes.py`](cluster/episodes.py)). For each attempt of an
  episode `orbit run` writes a directory below the cache, readable by the account alone,
  with the episode and the Run's `.env`, submits the job and waits for its
  `outcome.json`: a result, a continuation, which a job submitted at once takes up, or an
  error. The job's Orbit runs the Gateway with the `.env`'s credentials; nothing else Orbit
  starts on the cluster gets them. An attempt fails as `env_error`, which
  `episode_retries` retries, when its job ends without an outcome or its first job waits
  in the queue past `queue_timeout_sec`; a later job waits as long as the queue takes. The
  Run's directory (`--runs-dir`) and its Tasks belong on the shared file system.
  `--concurrency` is how many episodes have a job at once; interrupting `orbit run`
  cancels them, and `--run-id` restarts the episodes the ledger does not record complete.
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
  named image is pinned by its registry's digest and pulled; a Task's build context is built
  with Podman, whose Buildah refuses what only BuildKit reads, such as a heredoc in `RUN`. A
  private registry's credentials are those `~/.docker/config.json` saves, so the compute
  nodes must share the account's home for one. A build's `RUN` steps get the node's proxy
  only while no proxy variable holds credentials. The first job of an engine pulls the
  gVisor build `docker:gvisor` runs from GHCR into the cache.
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
with DDP at the bare nodes' speed. Compute nodes need, for a Sandbox of several nodes,
pasta, catatonit for Podman's pods, and the kernel's WireGuard module ([Slurm compute
nodes](#slurm-compute-nodes)).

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
`podman` to Podman's absolute path where it is not on a job's `PATH`. LSF uses one-host
placement, and its jobs get none of the submit host's environment (`bsub -env none`).

The submit host needs the workload manager's commands. Each compute node needs Python 3.9 or
newer, rootless Podman with its helpers on the job's PATH, working subordinate UID and GID
mappings, and the job's cgroup v2 hierarchy delegated to the job's account, with the memory
and CPU controllers. Orbit moves its own process into a cgroup of its own below the job's,
`orbit-engine`, and gives the worker another, `orbit-sandboxes`, where it holds each Sandbox
to its CPUs, memory and no swap; a job whose cgroup it cannot split so is refused, naming
why. GPU jobs also need NVIDIA CDI devices and a driver Orbit's gVisor build supports.
Qualify these in a job of the site's, running the solver and its snapshot verifier:

```sh
ORBIT_TEST_PBS_CONFIG=run.toml ORBIT_TEST_BATCH_GPUS=1 \
  uv run pytest -q -m needs_pbs tests/integration/test_batch_episodes.py
```

Use four GPUs to exercise the whole-node queue. For LSF, set `ORBIT_TEST_LSF_CONFIG` to the
site's Run TOML and select `-m needs_lsf`.

### Slurm compute nodes

Every compute node needs, for the account that runs Orbit: Python 3.9 or newer; rootless
Podman with slirp4netns, and pasta and catatonit for a Sandbox of several nodes; iproute2;
the kernel's WireGuard module for a Sandbox of several nodes; a range of subordinate uids
and gids of its own; and Slurm's cgroup v2 task plugin holding each step to its CPUs
(`ConstrainCores`), its memory (`ConstrainRAMSpace`) and no swap (`ConstrainSwapSpace`,
`AllowedSwapSpace=0`). GPU nodes need the NVIDIA Container Toolkit's CDI specification and a
driver the gVisor build supports (`runsc nvproxy list-supported-drivers`). A site
administrator installs the packages and the uid range once:

```bash
# Debian and Ubuntu
sudo apt-get install -y podman slirp4netns passt catatonit uidmap iproute2 python3
# RHEL, Rocky and Alma
sudo dnf install -y podman slirp4netns passt catatonit shadow-utils iproute python3
# 65,536 ids that no other account's range overlaps, the same on every node
sudo usermod --add-subuids 200000-265535 --add-subgids 200000-265535 ACCOUNT
# On GPU nodes
sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml
```

Then, as the account on a node, `podman unshare cat /proc/self/uid_map` shows the range and
`podman run --rm docker.io/library/busybox true` runs a container.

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
