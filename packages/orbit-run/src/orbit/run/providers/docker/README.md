# Docker

[All Providers](../README.md)

## Docker volumes

A Docker Sandbox ([`docker/volumes.py`](volumes.py)) mounts a named volume at each
candidate that is a directory in the image with no symlink on its path. A fresh volume
starts with that directory's contents. A snapshot records its root and volumes in the
`orbit.root` and `orbit.volumes` labels of an image based on the original framed image.
Restore it through Orbit. The image alone holds only the base and snapshot metadata.

Each full restore puts the saved files on a private writable disk. On rootful Docker this
copies the raw overlay upper and volume directories. On rootless Docker gVisor restores
the root and volume overlays from a filesystem checkpoint. An engine's storage always
gets a private directory so the engine can manage its own layers. A separate verifier
receives only the solver's candidate volumes, as read-only layers under its own writes.

The first boot records its disk usage when ready. Each restore measures the blocks
currently in use against that baseline. Rewriting a checkpoint in place costs only the
blocks it still occupies. Deleting it frees space in that Sandbox. The Host must have
space for the retained snapshot and each live restore until they are removed.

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
watcher counted one, was lost to memory ([Memory](../README.md#memory)); another stopped container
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
the Host's loopback ([`docker/rootless.py`](rootless.py)); the seal still admits only
those ports of the Host's address. A relayed connection costs a few tens of microseconds a
round trip, which model traffic does not notice.

Every gVisor Sandbox, and every runc one whose network is not `open`, takes a bridge
network of its own while it lives: a /29 of `10.77.0.0/16` with the Host at its first
address ([`subnets.py`](subnets.py)), chosen at random among those no route in the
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
changing where its threads run ([`docker/cpus.py`](cpus.py)):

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
([AGENTS.md](AGENTS.md#a-runc-sandbox-counted-the-hosts-cpus)). So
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
gets a disk of its own ([`docker/disk.py`](disk.py)). By default its sparse ext4 image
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
([ptq](../../../../../../../images/runtimes/gvisor/README.md#ptq)), mounted in rootlesskit's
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
([Docker](AGENTS.md#writable-storage)). Every Task has a `storage_mb`, 16 GiB unless
it names another, so under a rootless daemon `docker:runc` serves no Sandbox and names
`docker:gvisor`, whose Sandboxes get a disk there: a Run gives each Sandbox to the next leaf
it lists before it prepares any image, and a Node does not lend `docker:runc`.

## Docker on gVisor

The `docker:gvisor` leaf starts each of its sandboxes under Orbit's build of gVisor's
`runsc` ([gVisor runtime](../../../../../../../images/runtimes/gvisor/README.md)): the
container's system calls go to the Sentry, a kernel in user space, so an exploit in the
sandbox must escape the Sentry and then its seccomp filter to reach the Host's kernel. The
image, guestd over `docker exec`, files, the desktop, GPUs and snapshots work as on runc,
and the allocation records the runtime Docker reports.

Every Host registers Orbit's `runsc` in Docker three times, GPUs or not: as `runsc`; as
`runsc-net-raw`, which adds `--net-raw`; and as `runsc-nested`, which adds
`--TESTONLY-nftables`, each with exactly the arguments the [runtime's
README](../../../../../../../images/runtimes/gvisor/README.md#install-on-a-host) shows. A
Sandbox runs under `runsc` unless it asks for `raw_sockets` or `nested_containers`; no
profile gives both. The preflight checks that each name the Run's Sandboxes run under is
registered so, that `runsc --version` reports the build this engine runs
(`+orbit.0.1.0.<build>`; a stock `runsc` lacks the rootless and out-of-memory fixes),
and that `runsc flags` lists `-nvproxy-gpu-memory-limit` whenever a Sandbox may share GPUs.
Where `runsc nvproxy list-supported-drivers` does not list the Host's NVIDIA driver, its
profiles offer no GPUs, as its log says: CPU Tasks still run there and GPU Tasks elsewhere.
The first Sandbox of the leaf, a probe of its features or one started for this alone, must
log `Starting gVisor`. For a GPU Run the probe checks a CUDA computation on every
GPU it leases. Leave `[sandbox.docker].share_gpus` off to hold each GPU whole.
On older Linux Hosts a mount failure mentioning `function not implemented` can mean
`openat2` is unavailable. Check the daemon's installed Orbit build and repeat the
probe with the same mounts. A missing network namespace can follow early exit.

What differs from runc, as a Task sees it ([`docker/AGENTS.md`](AGENTS.md) records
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
- **Memory.** The container's limit is `memory_mb` MiB, including the Sentry, gofer
  and stubs.
  Orbit's runtime kills in the Sentry, one process at a time, 16 MiB below the limit, and
  `--oom-score-adj 500` ranks every stub above the Sentry and the gofer for the Host's OOM
  killer ([Memory](../README.md#memory)).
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
  ([GPU memory](../README.md#gpu-memory)).
- **`sudo`** works: every registration passes `--allow-suid`.
- **`perf_event_open`, `bpf` and `io_uring_setup`** fail whatever is granted.
- **`docker stop`** ends a command without a `SIGTERM` handler at once; files go through
  guestd, never `docker cp`, which a running sandbox does not reliably see.

Creating a Sandbox of the container base's desktop takes about 15 s against runc's 9, and
opening or sealing its egress 1 to 2 s.
