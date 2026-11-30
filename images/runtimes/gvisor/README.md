# gVisor runtime

This directory builds Orbit's gVisor runtime: `runsc` from an official gVisor release with
the numbered patches in [`patches/`](patches/) applied in order, and [ptq](#ptq), the
server of a rootless Sandbox's disk. The patches are Orbit's own and not sent upstream,
apart from backports of upstream changes no release has yet; a stock `runsc` lacks them.
Every patch but 0010 has a header that says what it changes, why, and how it was verified.

- `0001-runsc-rootless-systemd-cgroups`: under rootless Docker, `--memory` and `--cpus` are
  enforced through the user's own systemd manager, and a container starts without the
  device filter an unprivileged user cannot load; stock `runsc` fails or must drop limits.
- `0002-runsc-container-oom-score-adj-on-stubs`: the container's `oom_score_adj` goes to the
  stubs, not the Sentry and gofer, so the Host's OOM killer takes the allocating process
  rather than the whole sandbox ([Out of memory](#out-of-memory)).
- `0003-runsc-oom-score-adj-of-exiting-process`: under rootless Docker, a container whose
  process exits at once starts instead of failing with `permission denied` on
  `oom_score_adj`.
- `0004-nvproxy-gpu-memory-limit`: a per-GPU limit on the device memory a container
  allocates, so that Sandboxes can share a GPU ([GPU memory limit](#gpu-memory-limit)).
- `0005-runsc-tmp-on-writable-rootfs`: an image's empty `/tmp` stays on a writable root
  rather than an in-memory tmpfs, so its files take disk, not memory, and a snapshot keeps
  them.
- `0006-nftables-batch-subsystem-in-host-byte-order`: nf_tables takes the batches the
  `iptables` 1.8.7 of Ubuntu 22.04 writes, as Linux does, so that its dockerd starts.
- `0007-nftables-xt-tcp-udp-matches`: the xtables `tcp` and `udp` matches that `iptables`
  1.8.7 writes match only the ports and flags they name, not every packet.
- `0008-netstack-nftables-connection-state-of-its-own`: nf_tables tracks and NATs
  connections apart from iptables, instead of panicking the Sentry when both NAT a packet.
- `0009-runsc-sentry-oom-killer-below-cgroup-limit`: the Sentry keeps the sandbox below its
  cgroup's memory limit and kills one process, as a guest kernel would, instead of at times
  losing the whole sandbox ([Out of memory](#out-of-memory)).
- `0010-enclosing-memory-cgroup`: `--enclosing-memory-cgroup=DIR`, with `--ignore-cgroups`,
  applies 0009 to the limit of a cgroup v2 directory something else manages, such as a
  cluster job's.
- `0011-rdmaproxy-mlx5-data-direct`: a backport of upstream
  [#17524](https://github.com/google/gvisor/pull/17524): NCCL with a newer libmlx5, such as
  the AWS EFA installer's, uses InfiniBand instead of falling back to TCP without an error.
- `0012-rdmaproxy-bind-mounted-uverbs-devices`: under `--rdmaproxy`, an InfiniBand device
  that rootless Podman bind-mounts rather than lists is usable.
- `0013-runsc-shared-mount`: `--shared-mount=PATH=UID:GID` makes a bind mount a directory
  other machines share, such as a Slurm Sandbox's `/shared`: an ordinary account creates
  files there, each owned by `UID:GID` in the sandbox, and sees other machines' new files.
- `0014-nvproxy-coherent-arm-gpus`: a backport of upstream
  [#16643](https://github.com/gvisor/gvisor/pull/16643): CUDA's unified memory works on
  coherent ARM systems such as GB200.
- `0015-gofer-one-mappable-per-file`: a POSIX semaphore in a Host directory bound into the
  container, as `/dev/shm` is under Docker's `--ipc=shareable`, wakes its waiters whatever
  name each opened it by, as Python's multiprocessing needs.
- `0016-tmpfs-statfs-of-its-file-store`: `df` of an overlay whose file store is on disk
  shows that disk instead of 8 EiB.
- `0017-pgalloc-commit-disk-backed-pages-as-allocated`: a file store on disk reserves space
  for its pages in 4 MiB blocks, so a write past the disk fails with `ENOSPC` at once
  instead of being lost at writeback.
- `0018-runsc-tar-upper-layer-of-a-mount`: `runsc tar rootfs-upper --mount PATH` exports
  the upper layer of any overlay mount, so a snapshot keeps what a Sandbox wrote to each
  volume.
- `0019-runsc-overlay-the-mounts-an-annotation-lists`: the annotation
  `dev.gvisor.overlay2.mounts` limits `--overlay2=all` to the mounts it lists.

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
prints, is a digest of the gVisor release, each patch's change and the `Dockerfile`'s
instructions. The image carries the id as the label `orbit.gvisor.build`, and
`runsc --version` reports `release-20261116.0+orbit.0.1.0.<build id>`. Each engine names the
build it runs (`BUILD_ID` in `packages/orbit-run/src/orbit/run/providers/docker/gvisor.py`):
Docker's preflight refuses a Host whose `runsc` is another build, and a Slurm node such an
image from the registry.

## Install on a Host

Copy `/gvisor` into a directory of its own build, so that an upgrade never replaces the
binaries of a sandbox that is running:

```bash
version=0.1.0
image=ghcr.io/agentslastexam/orbit-gvisor:$version
docker pull "$image"
build=$(docker inspect -f '{{index .Config.Labels "orbit.gvisor.build"}}' "$image")
dir=/usr/local/lib/orbit-gvisor/$version.$build
id=$(docker create "$image")
sudo mkdir -p "$dir"
docker cp "$id":/gvisor/. - | sudo tar -x -C "$dir"
docker rm "$id"
"$dir/runsc" --version
```

Register it three times in `/etc/docker/daemon.json`, the same on every Host, with GPUs or
without, with the build in place of `<build>`, and apply it with `sudo systemctl reload
docker`, which leaves running containers alone:

```json
{
  "runtimes": {
    "runsc": {
      "path": "/usr/local/lib/orbit-gvisor/0.1.0.<build>/runsc",
      "runtimeArgs": [
        "--overlay2=none",
        "--allow-suid",
        "--nvproxy-allowed-driver-capabilities=all",
        "--allow-flag-override"
      ]
    },
    "runsc-net-raw": {
      "path": "/usr/local/lib/orbit-gvisor/0.1.0.<build>/runsc",
      "runtimeArgs": [
        "--overlay2=none",
        "--allow-suid",
        "--nvproxy-allowed-driver-capabilities=all",
        "--allow-flag-override",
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
([Providers](../../../packages/orbit-run/src/orbit/run/providers/README.md#docker-on-gvisor)).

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
- `--net-raw` gives the raw and packet sockets Docker's default capabilities hold; a packet
  socket still cannot write.
- `--TESTONLY-nftables` gives the Sentry's network stack the nf_tables that distributions'
  `iptables`, Docker and Podman set their rules through.
- `runsc` refuses to mount through a symlink for a container with OCI hooks, as `--gpus`
  adds, so give Docker's data root as a path without one.

Under rootless Docker, copy `/gvisor` without `sudo` into a directory of the user's, such as
`~/.local/lib/orbit-gvisor/$version.$build`, register it in `~/.config/docker/daemon.json`,
and run `systemctl --user reload docker`. Limits need the systemd cgroup driver and a user
manager that delegates the `memory`, `cpu` and `pids` controllers; `runsc` reaches the
manager over the session bus at `$DBUS_SESSION_BUS_ADDRESS`, else `$XDG_RUNTIME_DIR/bus`,
else `/run/user/<uid>/bus`.

## ptq

`ptq` is the server of a rootless Sandbox's disk: libfuse 3.18.3's `passthrough_hp` with
[`patches/ptq.patch`](patches/ptq.patch), whose header lists what it changes, linked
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
  Host writes back a gVisor file store's pages (patch 0017). `ptq` tells reserved ranges by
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

With patch 0009, when the container's cgroup v2 has a limit and no swap, the Sentry keeps
the application's memory `--memory-limit-headroom`, 16 MiB by default, below that limit. An
allocation that would pass it waits while the Sentry kills the process Linux's OOM killer
would choose and releases its memory. Like Linux, the Sentry spares the sandbox's init and
any process at `oom_score_adj` -1000. It counts each kill in `oom_kill` of
`/sys/fs/cgroup/memory/memory.oom_control` in the container; the Host's cgroup and Docker
count none. Memory the Sentry does not see when it allocates, such as its own heap, still
reaches the Host's limit, where the Host's OOM killer acts as before.

There the OOM killer chooses among the Sentry, the gofer and the stubs by `oom_score_adj`.
They start with the value of the containerd shim that starts them: -998 under rootful
Docker, one above the user's containerd under rootless Docker. With patch 0002 the stubs get
the container's value, and the Sentry and gofer keep the inherited one or the container's
where that is lower. The OOM killer therefore prefers a stub only when the container's value
is above the inherited one, which Docker's default of 0 is not under rootless Docker;
Orbit's Docker Provider passes `--oom-score-adj 500`. `runsc` cannot hold the Sentry lower
instead: an unprivileged process cannot go below the `oom_score_adj` its user's systemd
manager started with.

## GPU memory limit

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
PyTorch raises `torch.OutOfMemoryError`, and the container goes on. The patch's header lists
the requests it refuses under a limit because it cannot count them. Without the annotation,
or the flag `--nvproxy-gpu-memory-limit` on the runtime, there is no limit.

Not counted: memory the driver allocates for itself, about 6 MiB per CUDA context on an
H100 with driver 570, and managed memory (`cudaMallocManaged`). `cudaMemGetInfo`, NVML and
`nvidia-smi` in the container report the whole GPU, other tenants included, not the limit,
so a framework that sizes its memory pool from them must be configured to stay within it.
On that GPU and driver, a single `cudaMallocManaged` of 1536 MiB or more did not return
under gVisor, with or without the patch; 1024 MiB worked.

## Build

```bash
images/runtimes/gvisor/build.sh WORKDIR
```

Run it on the target architecture, x86_64 or aarch64, with a rootful Docker daemon and about
15 GB in `WORKDIR` and Docker's storage together. It checks out `GVISOR_TAG`, verifies it
still names `GVISOR_COMMIT`, applies the numbered patches in name order, builds gVisor's
release tarball with gVisor's own Bazel pipeline, checks its layout and the version `runsc`
reports, and builds `ghcr.io/agentslastexam/orbit-gvisor:$VERSION` from the `Dockerfile`,
which also builds ptq. A published version is shadowed only in the local Docker.

`.github/workflows/images.yml` builds and boots each architecture on its own native runner
and publishes one multi-platform tag. A changed patch, a new gVisor release (`GVISOR_TAG`
and `GVISOR_COMMIT`, with the patches rebased) or a new libfuse release changes the build
id: set `BUILD_ID` in `gvisor.py` to what `build.sh --id` prints, and move every Host to the
new build once it is published.
