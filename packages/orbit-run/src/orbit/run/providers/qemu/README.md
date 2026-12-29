# QEMU

[All Providers](../README.md)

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

A VM booted from a snapshot gets its own writable copy. At the next save QEMU rebases that
copy onto the prepared disk and the VM builder trims free clusters. Deleting inherited files
therefore returns room on the next boot, up to the Task's full disk budget. The earlier
snapshot remains usable independently.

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

A Linux disk's framework runs [`guest_volumes.py`](../guest_volumes.py) as the guest boots,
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
