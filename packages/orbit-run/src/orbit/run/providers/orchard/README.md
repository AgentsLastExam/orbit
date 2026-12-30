# Orchard

[All Providers](../README.md)

Every macOS VM is a fresh Tart VM on the local Orchard controller and worker that
`scripts/setup_macos.py` runs; the Provider reads their address, credentials and Tart
from its state directory, so macOS needs no run settings. Setup and cleanup are in the
[macOS guide](../../../../../../../docs/guides/macos-orchard.md), and why each choice below was
made in [`orchard/AGENTS.md`](AGENTS.md).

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
every Sandbox takes its own [resolution](../README.md#desktop-resolution), and Software Update is told
to download nothing by itself. The guest then shuts itself down, and the stopped VM becomes
the local Tart image `orbit-framed-<key>`; every Sandbox boots a clone of it, which on APFS
copies no data.

In each Sandbox the agent works in, the Provider starts the Driver in the account's login
session and waits until it captures; desktop pointer actions use `delivery_mode:
foreground`, as the Driver otherwise refuses to move the real pointer over a background
app's window. Elevation for `[agent].sudo` is set at every boot, as on Linux ([Agent
elevation](../README.md#agent-elevation-on-linux-and-macos)). `admin` keeps passwordless sudo for Orbit,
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
snapshot takes from `storage_mb` the space still held over the image, recorded in
`/opt/orbit/storage.json`. Deleting files on the clone returns that space to its next boot,
up to the Task's disk budget.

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
new ones open after ([`orchard/AGENTS.md`](AGENTS.md)); a worker that restarts the
VM rather than change its rules fails the change. `open_egress` stops guestd's egress relay
before it opens the rules, and so does shutting the guest down for a snapshot or a
`build.sh` image. A VM driven again is sealed when its record's `netSoftnetBlock` is not
empty, and then gets this run's egress relay.

On a shared Mac, Softnet sets `bootpd`'s lease time to 600 seconds and has it ignore DHCP
client identifiers, for every VM and Internet Sharing on the Mac; cleanup leaves that
setting. Any local account can run its set-user-ID program.
