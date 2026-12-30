# gVisor runtime

This directory builds Orbit's gVisor runtime: `runsc` from [Orbit's fork of
gVisor](#the-fork), and [ptq](#ptq), the server of a rootless Sandbox's disk. The fork's
commits are Orbit's own and not sent upstream, apart from upstream changes backported to
the pinned release; a stock `runsc` lacks them. They change gVisor so that:

- Under rootless Docker, `--memory` and `--cpus` are enforced through the user's own systemd
  manager. If the Host denies permission to load the device filter in a rootless user
  namespace, the default policy logs a warning and continues. Explicit
  `--device-cgroup=enforce` makes that error fatal.
- The container's `oom_score_adj` goes to the stubs, not the Sentry and gofer, so the Host's
  OOM killer takes the allocating process rather than the whole sandbox
  ([Out of memory](#out-of-memory)).
- Under rootless Docker, a container whose process exits at once starts instead of failing
  with `permission denied` on `oom_score_adj`.
- A per-GPU limit on the device memory a container allocates lets Sandboxes share a GPU
  ([GPU memory limit](#gpu-memory-limit)).
- An image's empty `/tmp` stays on a writable root rather than an in-memory tmpfs, so its
  files take disk, not memory, and a snapshot keeps them.
- nf_tables takes the batches the `iptables` 1.8.7 of Ubuntu 22.04 writes, as Linux does,
  so that its dockerd starts.
- The xtables `tcp` and `udp` matches that `iptables` 1.8.7 writes match only the ports and
  flags they name, not every packet.
- nf_tables tracks and NATs connections apart from iptables, instead of panicking the
  Sentry when both NAT a packet.
- The Sentry keeps the sandbox below its cgroup's memory limit and kills one process, as a
  guest kernel would, instead of at times losing the whole sandbox
  ([Out of memory](#out-of-memory)).
- `--enclosing-cgroup=DIR`, with `--ignore-cgroups`, keeps the sandbox below the memory
  limit of a cgroup v2 directory something else manages, such as a cluster job's, in the
  same way, and gives it as many CPUs as that directory's CPU quota, as
  `--cpu-num-from-quota` does (at least 2, never more than it has).
- Under `--rdmaproxy`, an InfiniBand device that rootless Podman bind-mounts rather than
  lists is usable.
- `--shared-mount=PATH=UID:GID` makes a bind mount a directory other machines share, such
  as a Slurm Sandbox's `/shared`: an ordinary account creates files there, each owned by
  `UID:GID` in the sandbox, and sees other machines' new files.
- CUDA's unified memory works on coherent ARM systems such as GB200: a backport of upstream
  [#16643](https://github.com/gvisor/gvisor/pull/16643).
- A POSIX semaphore in a Host directory bound into the container, as `/dev/shm` is under
  Docker's `--ipc=shareable`, wakes its waiters whatever name each opened it by, as
  Python's multiprocessing needs.
- `df` of an overlay whose file store is on disk shows that disk instead of 8 EiB.
- A file store on disk reserves space for its pages in 4 MiB blocks, so a write past the
  disk fails with `ENOSPC` at once instead of being lost at writeback.
- Restoring a filesystem checkpoint reserves disk blocks before loading the saved pages.
  A trusted launcher passes the checkpoint paths as a JSON array of absolute paths through
  `--overlay-restore` when the engine cannot pass flags to `runsc create`. Only a daemon
  allowing flag overrides accepts the corresponding OCI annotation.
- `runsc tar rootfs-upper --mount PATH` exports a volume's upper layer for a separate
  verifier.
- The annotation `dev.gvisor.overlay2.mounts` limits `--overlay2=all` to the mounts it
  lists.
- An mmap of `/dev/nvidia-uvm` reaches the Host as one mapping, so a `cudaMallocManaged`
  over 1 GiB, which the UVM driver validates as one, returns.
- Private memory that grows a few pages at a time, as NVIDIA OVRTX's malloc arenas do, gets
  neighbouring pages of the Sentry's memory file, so its pieces merge: OVRTX's stub needs
  about 11,400 Host mappings instead of reaching `vm.max_map_count` (65530) and ending in
  SIGSEGV. Memory freed a page at a time, every other page of a large region, still splits
  the stub's mappings; raising `vm.max_map_count` avoids that.
- `/proc/<pid>/task` lists a thread group whose leader has exited while another thread runs,
  the zombie leader included, as Linux does until the group is reaped, so `ps -L` or a
  check that no process is left running finds it.
- `/proc/<pid>/task/<tid>/children` lists one PID per child process, as Linux does.
  A supervisor can open a pidfd for each child without mistaking a worker thread for
  another process. Adapted from [gVisor #17032](https://github.com/gvisor/gvisor/pull/17032).
- `/proc/<pid>/status` shows `Mems_allowed` as a mask of 1024 NUMA nodes, as Linux does,
  rather than `1`: libcuda sizes its table of NUMA nodes from it, and on a GB200 node, whose
  GPUs' memory is on NUMA nodes up to 26, wrote past it and aborted CUDA processes as they
  exited.

## Older Linux Hosts

When `openat2` returns `ENOSYS`, the OCI bundle check and file mount setup walk the
path one directory at a time without following symlinks. This covers file mount points
such as `/etc/hostname`. On Hosts where `statx` cannot return a mount ID, the bundle
check reads it from `/proc/self/fdinfo` for the same open file. A missing mount ID
still fails the check.
The fallback covers newly created private filestores and single-name checkpoints.
Reopening a shared filestore and nested checkpoint names still require `openat2`.
Verify the actual container startup on each Host. A kernel version alone cannot tell
whether the system call is available.

## The fork

[AgentsLastExam/gvisor](https://github.com/AgentsLastExam/gvisor)'s default branch, `orbit`,
holds Orbit's commits on the gVisor release Orbit uses, one commit per change, each message
saying what it fixes, why, and how it was proved; the last replaces gVisor's `.github/` with
the fork's own. A tag `<release>-orbit.<n>`, such as
`release-20261123.2-orbit.1`, marks each commit [`build.sh`](build.sh) has pinned
(`GVISOR_TAG` and `GVISOR_COMMIT`); tags are never moved or deleted, so every Orbit commit
still builds.

A change is a new commit on `orbit` below the last one, which stays last (`git rebase -i`),
and a fix of one amends it; push `orbit` with `--force-with-lease` and tag it with the next
`<n>`; the tag can then never move or be deleted. Then, in Orbit, point `build.sh` at
that tag and its commit, and set `BUILD_ID` in `gvisor.py` to what `build.sh --id` prints.

### NVIDIA drivers

[drivers.txt](drivers.txt) records the exact versions returned by
`runsc nvproxy list-supported-drivers`. Both native image builds compare the packaged
binary with this list. Review additions and removals when updating the fork. Match
`nvidia-smi --query-gpu=driver_version --format=csv,noheader` on the Worker before
launching a batch. An exact match is necessary. Also test a CUDA allocation on each
GPU pool.

The fork accepts additional exact preinstalled versions including `535.161.08`.
Each added version passed the nvproxy structure comparison against its NVIDIA
headers. These entries supply no installer checksums and do not enable driver
downloads. Header checks alone cannot show that CUDA works on a given machine.
Orbit's GPU startup probe launches a CUDA kernel and checks its result.

When a site upgrades, check the newest upstream release for all missing registrations
together. Take the upstream changes and their checksums only after checking ABI
compatibility. Never infer compatibility from a version prefix.

### A new gVisor release

Every week the fork's `orbit-release` workflow rebases `orbit` onto gVisor's newest release,
unless an issue for that release is open, builds `runsc` and runs gVisor's unit tests of the
packages Orbit's commits touch; it pushes nothing. It opens an issue with what it found: the
commits that do not apply, with their files; the build or tests that fail; a run that ended
without finishing; or, when all pass, the tests' results, the range-diff and the commands
that adopt the rebased commits from the run's artifact (fetch them, review, push them to
`orbit` with `--force-with-lease`, tag and push `<release>-orbit.1`). Otherwise rebase
`orbit` by hand, prove what moved, and push and tag it the same way; close the issue, then
move Orbit's pin as above.

## The image

`ghcr.io/agentslastexam/orbit-gvisor:<version>` holds, under `/gvisor`, the layout of
gVisor's release tarball, for Linux amd64 and arm64:

```text
/gvisor/
├── runsc
├── containerd-shim-runsc-v1
├── ptq                      a rootless Sandbox's disk (ptq)
└── gvisor-bin/              sidecars runsc runs from next to itself: gvisor_sentry,
                             runsc-netgofer, runsc-metric-server, checkpointgofer,
                             runsc-fd-parking, gvisor-sentry-prewarmer, gvisor-proc-umounter
```

`runsc`, its sidecars and ptq come from one build and are installed together.

The version is `VERSION` in [`build.sh`](build.sh), 0.1.0 while Orbit is in development. A
changed build is published under the same version; its build id, which `build.sh --id`
prints, is a digest of the fork's commit, ptq's patch and the `Dockerfile`'s instructions.
The image carries the id as the label `orbit.gvisor.build`, and `runsc --version` reports
the upstream release and the build, `release-20261230.0+orbit.0.1.0.<build id>`. Each engine
names the build it runs (`BUILD_ID` in
`packages/orbit-run/src/orbit/run/providers/docker/gvisor.py`): Docker's preflight refuses a
Host whose `runsc` is another build, and a Slurm node such an image from the registry.

## Install on a Host

[`install.sh`](install.sh) installs the checkout's build on a Host's rootful Docker daemon,
with `sudo` and `jq`, changing only what differs. It copies `/gvisor`, from the image
`build.sh` left in Docker or else the build's published image for the Host's architecture,
into `/usr/local/lib/orbit-gvisor/<version>.<build>`, a directory of its own build so that
an upgrade never replaces the binaries of a sandbox that is running. It registers that
`runsc` three times in `/etc/docker/daemon.json`, the same on every Host, with GPUs or
without, as below with the build in place of `<build>`, replacing those three entries whole
and keeping the file's other runtimes and keys, and applies it with
`systemctl reload docker`, which leaves running containers alone:

```json
{
  "runtimes": {
    "runsc": {
      "path": "/usr/local/lib/orbit-gvisor/0.1.0.<build>/runsc",
      "runtimeArgs": [
        "--overlay2=none",
        "--allow-suid",
        "--nvproxy-allowed-driver-capabilities=all",
        "--allow-flag-override",
        "--oci-seccomp=false",
        "--landlock=enabled"
      ]
    },
    "runsc-net-raw": {
      "path": "/usr/local/lib/orbit-gvisor/0.1.0.<build>/runsc",
      "runtimeArgs": [
        "--overlay2=none",
        "--allow-suid",
        "--nvproxy-allowed-driver-capabilities=all",
        "--allow-flag-override",
        "--oci-seccomp=false",
        "--landlock=enabled",
        "--net-raw"
      ]
    },
    "runsc-nested": {
      "path": "/usr/local/lib/orbit-gvisor/0.1.0.<build>/runsc",
      "runtimeArgs": [
        "--overlay2=none",
        "--allow-suid",
        "--nvproxy-allowed-driver-capabilities=all",
        "--allow-flag-override",
        "--oci-seccomp=false",
        "--landlock=enabled",
        "--TESTONLY-nftables"
      ]
    }
  }
}
```

The `docker:gvisor` leaf runs a Sandbox under `runsc`, under `runsc-net-raw` when its Task
needs raw sockets, and under `runsc-nested` when it runs a container engine; its preflight
refuses a Host where a runtime it needs is missing, has other arguments than these, or is
another build
([Providers](../../../packages/orbit-run/src/orbit/run/providers/docker/README.md#docker-on-gvisor)).

- Registered by `path`, `runsc` runs under containerd's runc shim, which passes it
  `runtimeArgs`; gVisor's own shim reads `runsc`'s flags only from a TOML file.
- `--overlay2=none` leaves a container's writes in its Docker filesystem, where Docker sees
  them, as under runc.
- `--allow-suid` runs a setuid program, such as `sudo`, as its owner; `runsc` otherwise
  ignores the bit.
- `--nvproxy-allowed-driver-capabilities=all` allows `graphics`, `video` and `ngx` besides
  gVisor's default `compute,utility`. `runsc` turns nvproxy on only for a container that
  `docker run --gpus` gives GPUs, which needs the NVIDIA Container Toolkit, as under runc.
- `--allow-flag-override` lets a container's annotations, `dev.gvisor.flag.<flag>=<value>`,
  set any flag, as a Sandbox on a rootless daemon sets its overlay.
- `--oci-seccomp=false` keeps the container's seccomp profile out of the sandbox: Docker's
  and Podman's default one, written for runc, denies calls the Sentry implements itself,
  such as `keyctl`, `syslog` and `unshare`, which container engines and the preflight use.
- `--net-raw` gives the raw and packet sockets Docker's default capabilities hold; a packet
  socket still cannot write.
- `--landlock=enabled` makes Landlock ABI 3 available to applications in all three
  runtimes. Applications choose whether to restrict their own file access. Upstream marks
  this support experimental. A restricted process can receive `EACCES` for operations
  that the filesystem cannot yet check. Orbit applies no Landlock rules of its own.
- `--TESTONLY-nftables` gives the Sentry's network stack the nf_tables that distributions'
  `iptables`, Docker and Podman set their rules through.
- `runsc` refuses to mount through a symlink for a container with OCI hooks, as `--gpus`
  adds, so give Docker's data root as a path without one.

Under rootless Docker, do the same by hand without `sudo`: copy `/gvisor` into a directory
of the user's, such as `~/.local/lib/orbit-gvisor/<version>.<build>`, register it in
`~/.config/docker/daemon.json`, and run `systemctl --user reload docker`. Limits need the
systemd cgroup driver and a user manager that delegates the `memory`, `cpu` and `pids`
controllers; `runsc` reaches the manager over the session bus at
`$DBUS_SESSION_BUS_ADDRESS`, else `$XDG_RUNTIME_DIR/bus`, else `/run/user/<uid>/bus`.

A self-hosted CI runner, whose account may not run a script of the job's checkout, which
any job could change, as root, runs a root-owned copy of
[`install-published.sh`](install-published.sh) with `sudo` instead: it takes only a version
and a build id, installs only that build's published image, holds the runtime arguments
itself, and backs up `daemon.json` before changing it. Its header shows how it is
installed; a change to the arguments needs that copy updated too.

## ptq

`ptq` is the server of a rootless Sandbox's disk: libfuse 3.18.3's `passthrough_hp` with
[`ptq.patch`](ptq.patch), whose header lists what it changes, linked
statically.

```bash
ptq --quota-mb N -o allow_other,suid,dev SOURCE MOUNTPOINT
```

mounts the empty directory `SOURCE` at `MOUNTPOINT` as a disk of N MiB and daemonizes
(`--foreground` keeps it attached). `df` shows N MiB and one inode per 16 KiB; a write,
`fallocate` or new inode past either fails with `ENOSPC`, and a file's room returns when its
last link and descriptor are gone.

- It runs in a user namespace without privileges in the initial one, as rootless Docker's
  and Podman's are: Linux then clears setuid, setgid and file capabilities in its writes,
  refuses it device nodes and `trusted.*` attributes, and lets only that namespace use the
  mount.
- `SOURCE` changes only through the mount, which one thread serves without writeback cache,
  so that a write past the size fails as it is made.
- A range `fallocate` reserved counts as held, so writing it never fails for room, as the
  Host writes back the pages a gVisor file store reserved. `ptq` tells reserved ranges by
  FIEMAP, which ext4, XFS and Btrfs have and tmpfs has not; Orbit refuses a disk without it.
- The page cache of what passes through it is charged to its own cgroup, so it belongs in
  the Sandbox's.

## Out of memory

The application's memory is in the Sentry's memory file, which the Host charges to the
container's cgroup; the stubs that run the application map it and do not own it. When the
cgroup is full and cannot swap, the Host's OOM killer takes the stub that maps the most,
which frees nothing until the Sentry has torn its process down, tens of milliseconds later.
Whatever is charged meanwhile invokes the OOM killer again, until it takes a process whose
loss ends the sandbox, such as the Sentry.

In Orbit's runsc, when the container's cgroup v2 has a limit and no swap, the Sentry keeps
the application's memory `--memory-limit-headroom`, 16 MiB by default, below that limit. An
allocation that would pass it waits while the Sentry kills the process Linux's OOM killer
would choose and releases its memory. Like Linux, the Sentry spares the sandbox's init and
any process at `oom_score_adj` -1000. It counts each kill in `oom_kill` of
`/sys/fs/cgroup/memory/memory.oom_control` in the container; the Host's cgroup and Docker
count none. Memory the Sentry does not see when it allocates, such as its own heap, still
reaches the Host's limit, where the Host's OOM killer acts as before.

There the OOM killer chooses among the Sentry, the gofer and the stubs by `oom_score_adj`.
They start with the value of the containerd shim that starts them: -998 under rootful
Docker, one above the user's containerd under rootless Docker. In Orbit's runsc the stubs
get the container's value, and the Sentry and gofer keep the inherited one or the
container's where that is lower. The OOM killer therefore prefers a stub only when the
container's value is above the inherited one, which Docker's default of 0 is not under
rootless Docker; Orbit's Docker Provider passes `--oom-score-adj 500`. `runsc` cannot hold
the Sentry lower instead: an unprivileged process cannot go below the `oom_score_adj` its
user's systemd manager started with.

## GPU memory limit

Orbit uses whole GPUs by default. Sharing is opt-in because managed memory can
interfere with a neighbouring Sandbox even under this limit.

A container asks for a limit on the device memory it may allocate on each of its GPUs, in
bytes, with the annotation `dev.gvisor.flag.nvproxy-gpu-memory-limit`:

```bash
docker run --runtime runsc --gpus device=GPU-... \
    --annotation dev.gvisor.flag.nvproxy-gpu-memory-limit=$((8 << 30)) IMAGE
```

The limit applies to each GPU separately and is shared by all the container's processes.
It counts every allocation of device memory as the driver sizes it, CUDA contexts' buffers
included, for as long as any process holds a handle, export, import or mapping of it. An
allocation beyond it fails as on a full GPU: CUDA returns `CUDA_ERROR_OUT_OF_MEMORY`,
PyTorch raises `torch.OutOfMemoryError`, and the container goes on. The fork's commit lists
the requests it refuses under a limit because it cannot count them. Without the annotation,
or the flag `--nvproxy-gpu-memory-limit` on the runtime, there is no limit.

Not counted: memory the driver allocates for itself, about 6 MiB per CUDA context on an
H100 with driver 570, and managed memory (`cudaMallocManaged`). `cudaMemGetInfo`, NVML and
`nvidia-smi` in the container report the whole GPU, other tenants included, not the limit,
so a framework that sizes its memory pool from them must be configured to stay within it.

## Build

```bash
images/runtimes/gvisor/build.sh WORKDIR
```

Run it on the target architecture, x86_64 or aarch64, with a rootful Docker daemon and about
15 GB in `WORKDIR` and Docker's storage together. It checks out the fork at `GVISOR_TAG`,
verifies it names `GVISOR_COMMIT`, builds gVisor's release tarball with gVisor's own Bazel
pipeline, checks its layout and the version `runsc` reports, and builds
`ghcr.io/agentslastexam/orbit-gvisor:$VERSION` from the `Dockerfile`, which also builds ptq.
A published version is shadowed only in the local Docker.

`.github/workflows/images.yml` builds and boots each architecture on its own native runner
and publishes one multi-platform tag. Another fork commit (`GVISOR_TAG` and
`GVISOR_COMMIT`), a changed ptq patch or a new libfuse release changes the build id: set
`BUILD_ID` in `gvisor.py` to what `build.sh --id` prints, and move every Host to the new
build once it is published.
