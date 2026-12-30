# Podman Provider: problems and decisions

How this Provider works is in the Providers README: [Podman](README.md#podman). This file
records its problems and what we decided. Measurements were made in December 2026 on a
Debian 13 workstation (Linux 6.12), on an Ubuntu 24.04 Slurm compute node (Linux 6.8)
whose AppArmor forbids an unprivileged user namespace, and on a shared Ubuntu 22.04 host
with 8 H100s (Linux 6.8, driver 570), with podman-static 6.2.1.

## A cluster node's Sandbox, run by Orbit

**Problem.** Machines where Docker is absent or banned and no one has root, such as a
cluster's nodes, still need Sandboxes that a later `orbit` process can continue.

**Decision.** A Sandbox is the one a cluster's node runs (`cluster/worker.py`): the same
container under Orbit's runsc, disk of ptq's, seal and save, through new modes of the worker
that take the store they act on. It is not `ClusterProvider` in a job of this machine: a
job's store and worker end with its episode, so nothing could stay running for another
process. Nothing of Orbit's holds a Sandbox here, and a record in the store, rewritten as it
changes, keeps what a container's labels, fixed at its creation, cannot.

## Off Linux it serves no Sandbox

**Problem.** Once `podman:gvisor` led the default `sandbox.providers`, every Run on a Mac
under those defaults failed in Provider selection, macOS Tasks included: its profiles
counted CPUs with `os.sched_getaffinity`, which macOS's Python lacks, before Orchard was
asked.

**Decision.** Rootless Podman and gVisor run only on Linux, so elsewhere it offers no
profile, reads nothing of the machine and refuses every Sandbox as running only on Linux;
selection passes the Sandbox on. A profile with a portable CPU count would instead select
it for Linux container Tasks on a Mac, whose preflight would then fail on `newuidmap` with
Linux install advice.

## Podman's configuration is Orbit's own

**Problem.** On a cluster's compute node the site's `/etc/containers/storage.conf` put
Podman's runtime directory in `/run/user/<uid>`, which a job could not write, and a static
Podman finds none of its helpers by Podman's defaults, whose paths for crun name the
machine's own first: on a node with crun 1.14, podman-static 6.2.1's builds failed there
(`unknown version specified`).

**Decision.** Every Podman command gets `CONTAINERS_CONF`, `CONTAINERS_STORAGE_CONF`,
`CONTAINERS_REGISTRIES_CONF`, `XDG_RUNTIME_DIR`, `XDG_CONFIG_HOME` and `XDG_DATA_HOME` of
the store's, and its configuration names the static build's `conmon`, `catatonit`, `crun`,
`runc` and helper directories, the `cgroupfs` manager and a file events log, as no systemd
manager of the account need exist. A command's environment is built, never inherited,
so it carries no credential of Orbit's. For approved Task builds, the same worker as on
[a cluster](../cluster/AGENTS.md#images-are-prepared-on-the-cluster) passes private files
to Podman by `--secret` and removes them before the framework build.

## A store's locks are its own files

**Problem.** Rootless Podman keeps its locks in one shared-memory segment per account on a
machine (`/dev/shm/libpod_rootless_lock_<uid>`), whatever the store, so every Podman of the
account takes the same mutex. On a cluster's compute node, where the account's jobs ran
Podman 4.9.3, that mutex named a thread that no longer existed, and `podman info` of a new
store, which the preflight runs, waited on it without end; with file locks it answered at
once.

**Decision.** Orbit's configuration sets `lock_type = "file"`: the store's locks are files
below it, which the kernel releases when their holder dies, and no other Podman of the
account shares them.

## Podman's runroot is a short link to the store's

**Problem.** Podman 4 refuses a `--runroot` longer than 50 characters (`the specified
runroot is longer than 50 characters`; Podman 5 does not check), so on a compute node with
Podman 4.9.3 no Sandbox of a 48-character store started, its `run` being 52.

**Decision.** Podman is given `/tmp/orbit-run-<hash of the store's path>`, a symbolic link
to the store's own `run` that every command makes again where it is gone
(`cluster/worker.py`'s `runroot`), for a machine's store and a job's; a job removes it with
its store. Podman's database records the runroot and compares it through links, so a store
an earlier Orbit made keeps its Sandboxes. The state stays on the store's disk: `/tmp` is
cleaned of old files and emptied at boot, and `$XDG_RUNTIME_DIR` differs between processes
that share a store.

## Orbit brings Podman

**Decision.** Where no Podman is configured or on `PATH`, Orbit downloads podman-static's
release, pinned with its SHA-256, as it pins its other downloads: no machine then needs an
administrator for Podman itself, only for the setuid ID mappers and the account's
subordinate IDs, which no download can give. A cluster's jobs run the same build with the
same configuration (`cluster/static_podman.py`).

## The ID mappers and subordinate IDs are required

**Problem.** Without setuid `newuidmap` and a range in `/etc/subuid`, Podman maps the
account alone, and an image's unpack failed (`lchown /etc/shadow: invalid argument`); under
Ubuntu 24.04's `kernel.apparmor_restrict_unprivileged_userns=1` it could not map itself at
all (`failed to reexec: Permission denied`).

**Decision.** The preflight refuses a machine without them, saying what an administrator
installs or adds.

## An SSSD account's ranges can be named by its UID

**Problem.** The static build looks an account up only in `/etc/passwd`, which an SSSD
account is not in, so where `/etc/subuid` and `/etc/subgid` name the account by its UID it
mapped the account alone (`0 4242 1`).

**Decision.** Where only the UID names both ranges, the store's commands run with the UID
as `USER`, as a cluster job's Podman does (`cluster/worker.py`).

## The first command of Orbit's Podman fails under AppArmor

**Problem.** With the mappers and a range, under that restriction, the static build's first
command of a fresh store failed (`failed to reexec: Permission denied`) and the next one
ran, in 3 of 3 fresh stores; a Podman that the distribution installs has an AppArmor profile
that lets it make the namespace at once.

**Decision.** Every process that uses the store first makes its user namespace with `podman
unshare true`, run again once on that error; every later command joins it.

## The store is on the machine's own disk

**Problem.** Podman's overlay store on an NFS home failed (`lsetxattr ... operation not
supported`), and ptq needs a block map.

**Decision.** The store's directory is configurable and the preflight refuses one on a
network filesystem or without FIEMAP.

## The store is named through no symbolic link

**Problem.** On a host whose home directory is a symbolic link, every Sandbox of a store
below it failed to start: runsc refused to mount its disk (`failed to safely mount: expected
to open <home>/..., but found <link target>/...`).

**Decision.** The store's path is resolved before anything uses it.

## Snapshots another machine continues

**Problem.** A long Slurm job runs Orbit with this Provider on one node, and its successor
may land on another node, whose store on its own disk holds neither the snapshots the first
saved nor the image they were taken from; a continuation also requires the image it
started from, which a build on the other node gives another identity.

**Decision.** `shared_fs_dir` names a directory every machine shares, where the store writes
out what a cluster's job writes out to its shared directory, by the same worker operations:
the images it prepares, which the directory's record then names for every machine, and the
snapshots a Run may keep, each with its volume layers. Another machine loads one into its
own store when it first uses it, so its Sandboxes still run on the machine's own disk. The
directory's records are the snapshots `orbit sandbox list` shows, and the store's copy of
one is dropped once they no longer name it.

## Saving over the prepared image

**Problem.** A snapshot stacked over a previous snapshot retains deleted files
and every version of a checkpoint overwritten across validation rounds.

**Decision.** Use the [cluster worker's filesystem checkpoint](../cluster/AGENTS.md#saving-a-sandbox)
and preserve the initial disk usage in the snapshot. The store tracks each node's
checkpoint bundle like a volume layer, including on transfer to another machine.
A deviceless store has no ptq to share a budget across mounts, so a single overlay
contains the root and volume paths.

## CPUs are pinned and each Sandbox has a memory scope

**Problem.** Without its own cgroup an 8 GiB Sandbox saw the Host's entire memory.
A job-wide limit still lets one Sandbox consume another's budget.

**Decision.** Keep CPU affinity. Boot inside a transient user scope with the same memory
allowance as Docker on gVisor and zero swap. Give runsc the scope as its enclosing
cgroup. Probe the scope before lending the leaf, check the kernel limits on every boot
and verify the Sentry stayed inside. A host without a usable user manager needs a
different Provider. Scheduler-owned steps continue to use their scheduler's cgroups.

## Rootless Podman without FUSE or TUN

**Problem.** A container can allow user and network namespaces while withholding the
devices ptq and pasta need.

**Decision.** Only an explicit `deviceless` request uses gVisor overlay limits and an
isolated network namespace with a veth link. The worker seals the link from the outside.
When open, the bridge filters traffic before it reaches passt. Both modes still verify
the user scope and the Sentry's cgroup. A Pod-wide limit cannot replace that scope.

On Ubuntu, AppArmor can deny passt access to the store, including a Pod's `/scratch`.
The worker opens `passt.out` itself, puts the socket and PID file in a private directory
under `/tmp`, and saves the PID for cleanup. Once the bridge connects it can remove the
directory. The socket path also stays under the Unix path length limit.

## pasta, without the gateway's loopback

**Decision.** The static build carries pasta, not slirp4netns. pasta runs with
`--no-map-gw`, so the gateway's address is not the machine's loopback: an open Sandbox
reached no service that listens on `127.0.0.1` alone, as slirp4netns's
`allow_host_loopback=false` keeps a cluster node's.

## pasta cannot open a network namespace under the store

**Problem.** On Ubuntu's hosted runner AppArmor denied pasta read access to
`~/.cache/orbit/podman/xdg/netns/netns-*`. The worker's traceback hid Podman's error.

**Decision.** Keep the engine diagnostic and the final exception together. CI uses the
existing test store setting under a private directory on the runner's disk-backed
`/tmp`, which the profile permits. The operator's store and AppArmor policy stay intact.

## GPU leases are records of the store

**Problem.** A machine without a scheduler gives its GPUs to whoever opens them, several
`orbit` processes may share a store, and a Sandbox outlives the process that made it, so no
process can hold its lease as an open file.

**Decision.** A Sandbox's record holds its GPUs, written under a lock file of the store from
reading what is free until it is written, as its CPUs are, and removed with it; a snapshot,
which stops the Sandbox, drops them. Admission is the Docker leaf's
(`docker/gpu_sharing.py`). What a sharing Sandbox uses is its Sentry's row in the machine's
`nvidia-smi`: the `gvisor_sentry` process listed there has the PID `podman inspect` gives as
the container's, which the record keeps. Other stores and Docker leaves on the machine see
only active compute contexts and memory usage. An idle reservation in another store is
invisible. Keep one store per GPU pool and use whole leases by default because CUDA
managed memory can interfere across Sandboxes.

## GPUs attach as on a cluster's node

**Decision.** A GPU is Podman's CDI device `nvidia.com/gpu=<UUID>`, given under runsc's
nvproxy with `NVIDIA_VISIBLE_DEVICES=void` (`worker.attaching`, which a cluster's node uses
too), and `ldconfig` runs in the Sandbox before its `nvidia-smi` must show exactly the
leased UUIDs; nvproxy reports no PCI address there. A shared Sandbox gets runsc's
`--nvproxy-gpu-memory-limit`, and no watchdog: Docker's lives in the process that holds its
Sandboxes, and none holds these.

## GPUs are offered by nvidia-smi, checked by the preflight

**Problem.** Whether runsc's nvproxy supports the machine's driver can only be asked of
Orbit's runsc, which is in the store once it is prepared, after a Run has selected its
Providers by their profiles.

**Decision.** The profiles offer the GPUs `nvidia-smi` finds among those configured. The
preflight of a Sandbox that asks for GPUs, and its creation, check that a CDI spec in the
directories the store's configuration gives Podman names each of them, and that runsc lists
their driver, and name what is missing; Podman's own default directories, `/etc/cdi` and
`/var/run/cdi`, are written out so that the check and Podman read the same specs.

## Runtime inputs

Rootless Podman stages a build context just as the cluster builder does. Use the same
recipe filter and read-only worker binds so running locally sees the same inputs as on
Slurm.
