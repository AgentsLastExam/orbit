# Podman

[All Providers](../README.md)

`podman:gvisor` starts each Sandbox on this machine as a container of rootless Podman under
Orbit's gVisor, for an ordinary account of a workstation, a VM or a cluster's node where
there is no Docker and no root ([`podman/`](provider.py)). Orbit calls the same
[worker operations](../cluster/worker.py) that [cluster jobs](../cluster/README.md)
use on compute nodes. Here the calling account owns the store and starts the Sandbox
directly. It runs only on Linux: on another Host, such as a Mac that runs macOS Tasks, it
refuses every Sandbox for that reason, and a Run passes each to the next Provider it lists.

- **Podman** is `[sandbox.podman].podman`, else the first on `PATH`, else podman-static's
  release (`VERSION` in [`cluster/static_podman.py`](../cluster/static_podman.py)), which Orbit
  downloads into its cache and checks against its published SHA-256. Every Podman command
  gets Orbit's own `containers.conf`, `storage.conf`, `registries.conf`, `policy.json` and
  runtime directory, in the store, and none of the machine's or the account's, so a site's
  configuration does not reach it; its locks are files in the store, not the shared-memory
  segment every Podman of the account shares, and Podman is given its runtime directory by
  a short link in `/tmp` ([AGENTS.md](AGENTS.md)). runsc is copied from
  `orbit-gvisor` as a cluster's node copies it.
- **The store**, `[sandbox.podman].store_dir`, `podman` in Orbit's cache by default, holds
  the images prepared for it, each Sandbox's disk and every snapshot. It must be on the
  machine's own disk: one on a network filesystem or without a block map, as tmpfs, is
  refused.
- **The machine** needs `newuidmap` and `newgidmap` (setuid root or with file capabilities)
  and a range of 65,536 subordinate uids and gids for the account, which an administrator
  adds as for a [Slurm compute node](../cluster/README.md#slurm-compute-nodes); `/etc/subuid` and `/etc/subgid`
  can name it by its numeric UID. Both modes need `ip` and `nsenter`. The default also
  needs `tc`, `/dev/fuse` and `/dev/net/tun`. The preflight names missing tools.
- **Default network.** Each Sandbox has a network namespace of pasta's, whose gateway is not the
  machine's loopback. A seal drops every packet of its interface, outside gVisor; the
  Gateway, and under `allowlist` and `blocklist` the egress proxy, reach the Sandbox's
  loopback through `podman exec`.
- **Without `/dev/fuse` and `/dev/net/tun`**, set `[sandbox.podman].deviceless = true`.
  This requires `unshare` and `passt`. The memory scope requirements below still apply.
  A Pod without a working systemd user manager fails preflight even in this mode.
  gVisor limits one writable root overlay (`overlay2=...,size=`), including
  image `VOLUME` paths and artifact directories. A separate verifier receives
  copied artifacts. Nested
  container storage needs the ptq disk and is unavailable in this mode. The worker
  connects two network namespaces with a veth pair. To seal the Sandbox it takes the
  outer end down. When open, a bridge carries ARP, public IPv4 traffic and DNS queries
  to `passt` over a Unix socket. It filters out the machine's addresses and private
  IPv4 destinations. DNS uses the machine's resolver.
- **CPUs and memory.** A Sandbox runs on as many of Orbit's CPUs as it asks for, those the
  fewest Sandboxes of the store run on, and gVisor counts those. Each Sandbox needs
  `systemd-run --user --scope` and cgroup v2 with memory and swap controls. The Task's limit
  includes gVisor and its helpers, as on [Docker](../docker/README.md#docker-on-gvisor).
  Orbit checks the hard limit, zero swap and the Sentry's membership. Preflight rejects a
  user scope outside an enclosing memory limit. For a scheduler's allocation, use the
  [cluster Provider](../cluster/README.md).
- **GPUs.** The machine's NVIDIA GPUs that `[sandbox.podman].gpus` names, all by default,
  are leased as Docker's are ([GPU memory](../README.md#gpu-memory)) and attached through gVisor's
  nvproxy as Podman's CDI device `nvidia.com/gpu=<UUID>`. A Sandbox's record holds its lease
  from before it starts until it is destroyed: a kept Sandbox keeps its GPUs, and one saved
  as a snapshot, which stops, gives them back. When a Sandbox asks for GPUs, the preflight
  names what is missing: a CDI spec in `/etc/cdi` or `/var/run/cdi` naming each GPU, which
  an administrator generates with `sudo nvidia-ctk cdi generate
  --output=/etc/cdi/nvidia.yaml`, or a driver that `runsc nvproxy list-supported-drivers`
  of Orbit's runsc lists. The Run boots a probe even for a CPU-only Task and tests
  CUDA computation on the first GPU allocation before any episode starts.
- **Retention.** Nothing of Orbit's holds a running Sandbox, so a kept one outlives the
  process that made it. Its handle `podman:orbit-<id>` lets another `orbit` on the machine
  continue it, list it or destroy it. The user's systemd manager must stay up for a
  retained Sandbox to keep running. A snapshot, `podman:snapshot:<id>`, pins the
  prepared image and keeps a [filesystem checkpoint](../cluster/README.md#slurm-writable-storage)
  of the writable changes. Each restore gets a private writable disk. Removing a
  saved file releases space even when another Sandbox is still using the snapshot.
- **A shared file system.** `[sandbox.podman].shared_fs_dir`, unset by default, names a
  shared directory with hard link support for publishing archives. Each image the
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
share_gpus = false            # give each Sandbox whole idle GPUs
gpu_memory_margin_mb = 4096    # free beyond a shared Sandbox's gpu_memory_mb; default 4096
deviceless = false             # set true to use neither /dev/fuse nor /dev/net/tun
```

If pasta reports `Couldn't open network namespace ... Permission denied`, check the Host's
AppArmor log for a denial on `<store>/xdg/netns/`. Set `[sandbox.podman].store_dir` to a
private directory on a permitted local disk. Changing the store selects a separate set
of images and retained Sandboxes.

Its suites run with `uv run pytest -m needs_podman tests`, with the store in
`ORBIT_TEST_PODMAN_STORE_DIR` where Orbit's cache is on a network filesystem, and
`ORBIT_TEST_PODMAN_DEVICELESS=1` where the machine has neither device; its GPU suite
also with `ORBIT_TEST_PODMAN_GPU=1` and two GPU indices in `ORBIT_TEST_PODMAN_GPUS`
(`0,1` by default).
