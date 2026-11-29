# GCE Provider: problems and decisions

How this Provider works, and what it costs, is in the Providers [README](../README.md#gce).
This file records the problems peculiar to it: what we saw, what we measured, and what we
decided. Measurements were made in November 2026 in one project, with the Host in Google
Cloud unless they say otherwise.

## The metadata server answers DNS that no firewall stops

**Problem.** A VM the VPC's firewall denies all egress still resolves names: its resolver
is the metadata server, `169.254.169.254`, which no firewall rule applies to. A sealed agent
could resolve whatever it likes and carry data out in the names it asks for.

**Context.** Google documents the metadata server as outside the firewall. A VPC's DNS
server policy can name alternative name servers for every query the metadata server takes.
With one that forwards, by private routing, to an address no subnetwork holds, every name
failed with `SERVFAIL`, sealed or open; with the guest asking `8.8.8.8` instead, an open VM
resolved `example.com` and a sealed one resolved nothing, but for what it had resolved
while open: a Linux guest's systemd-resolved answered `example.com` from its cache right
after the seal.

**Solution.** `orbit gce setup` binds the policy `<network>-no-metadata-dns` to the network
([setup.py](setup.py)), and setup and every run's preflight check that it forwards to that
unused address alone. The guest asks public resolvers, which it reaches only while its
egress is open: the Provider sets a Windows guest's to `8.8.8.8` and `1.1.1.1` at every
start (`Set-DnsClientServerAddress`), and a Linux image gets them as it is adapted to GCE
([images.py](images.py)). Sealing empties the guest's cache of names
(`resolvectl flush-caches`, `Clear-DnsClientCache`).

**Decisions.**
- The network's policy rather than a rule in the guest, which root could undo.
- Every start sets Windows' resolvers again, so a snapshot or an image whose resolvers an
  earlier build changed still resolves only while open.

## A Linux guest cannot resolve its own name

**Problem.** One start in three failed proving the framework root: `sudo -n true` outlived
the check's 30 s. Run by hand in a sealed guest, it took 40 s and said `sudo: unable to
resolve host orbit-...us-central1-a.c.PROJECT.internal`; so would every `sudo` of
the agent's.

**Context.** GCE's DHCP gives the guest its internal FQDN, which systemd-networkd makes its
hostname and which only the metadata server resolves. Orbit's Linux base names no such
host in `/etc/hosts`, and its `nsswitch.conf` (`files mdns4_minimal [NOTFOUND=return] dns`)
has no `myhostname`, so the name goes to DNS, which a sealed guest has none of.

**Solution.** At every start, before anything runs as the agent, the Provider maps the
hostname and its first label to `127.0.1.1` in `/etc/hosts`, as Debian's installer does.

**Decision.** At every start rather than in the image: each instance, and each Sandbox
booted from a snapshot, has a name of its own.

## A firewall change leaves connections open

**Problem.** Taking the open tag away stopped new connections at once, but a connection
the guest had opened while open still worked 30 s later: setup's or an installer's
background process would have kept the internet through the agent's phase.

**Context.** A process in the VM asked `dns.google` over one TLS connection every 0.5
to 3 s. With the tag removed alone, it went on past 30 s. Removing the external address too
killed it 22.6, 22.6 and 24.0 s after the removal began, in three runs. Through the
Provider, whose canary gives each answer 5 s, the canary broke 8.7 s after the removal was
asked for, 4.6 s after GCE had finished it. Opening, an external address and the tag, took 6
to 11 s of API calls. A TLS handshake a second from the guest first completed 9, 25 and 22 s
after the tag was set, in three openings, and then failed now and then, about one in three,
for another 6, 14 and 17 s; every one completed after that. Eight at once, each a connection
of its own, all completed twice in a row and then lost one or two of eight for another 2
to 4 s, in two openings of two. Waiting for 10 s of rounds that all completed, 80
connections made right after each of two openings all completed.

**Solution.** `close_egress` starts a canary first, a framework-Python script on a guestd
connection of its own that opens a TLS connection to `1.1.1.1:443` and sends a request on
it every second, then removes the tag and the external address, and waits, at most 90 s,
until the canary reports its connection broken and, twice in a row, none of eight TLS
handshakes made at once, each a connection of its own, completes. `open_egress` adds the
address and the tag and waits until all eight of every round have completed for 10 s:
one handshake, or a short run of rounds, calls a network open that still drops some new
connections.

**Decisions.**
- Wait on what happens to a real connection rather than a fixed delay: the 22.6 to 24 s
  is GCE's, not a promise.
- A connection the host closes cleanly while still open is replaced, as servers do close
  long-used ones; only a connection that fails counts.
- Without the canary's connection the wait would prove nothing. A canary that could not
  connect, as GCE refuses some new connections even while open, is started again, three
  times in all, and then the seal fails; so does a canary that ends, its guestd connection
  lost, before its connection breaks.
- A canary needs the tag to connect. An instance whose address is left without it, or whose
  seal was cut short, may still hold connections made while open, so it is opened again,
  and waited for, before it is sealed.
- A Sandbox created sealed has neither tag nor address, so there is nothing to wait for.

## The network's MTU

**Problem.** GCE gives a VPC network an MTU of 1460 unless it is told otherwise. A guest
whose interface keeps a larger one sends packets the network drops, and connections that
send them, TLS handshakes among them, stall.

**Context.** Google's own images take the network's MTU through Google's guest environment,
which Orbit's bases leave out, and Google documents that a custom image may keep one of its
own. Orbit's bases keep Ethernet's 1500.

**Solution.** `orbit gce setup` makes the network with an MTU of 1500, and setup and the
preflight report a network of Orbit's name with another ([setup.py](setup.py)).

**Decision.** The network is changed rather than the bases, which stay as QEMU boots them.
It was decided from Google's documentation; no guest in a 1460 network was tried.

## Capacity errors come after the instance appeared

**Problem.** An L4 vWS machine was refused in 13 zones in a row in the US and Canada before
one zone had one; and in `us-west1-a` the instance showed `STAGING` before the create
failed for capacity and GCE deleted it.

**Context.** GCE reports capacity as `ZONE_RESOURCE_POOL_EXHAUSTED`,
`ZONE_RESOURCE_POOL_EXHAUSTED_WITH_DETAILS`, `REGION_RESOURCE_POOL_EXHAUSTED_WITH_DETAILS`,
`POOL_CAPACITY_INSUFFICIENT` or a quota error, either in the answer to the create or only
in its operation's result. T4 vWS was created at the first try.

**Solution.** Every create waits for its operation's result
([api.py](api.py)); a capacity error moves on to the next of `sandbox.gce.zones`, in the
configured order, then to the next machine the Task accepts, after the instance, and any
disk of its name, is shown gone. A zone that offers none of the machine's accelerator is
skipped. When every zone fails, `ProviderCapacityError` names each zone's reason.

**Decisions.**
- Zones are the operator's to list, cheapest or nearest first; the Provider never retries
  one zone in a loop.
- A create, of an instance or of a disk, carries a `requestId`, and one that is cancelled
  or loses its answer is looked up by its name and deleted, as Daytona's is.

## IAP does not know a new instance yet

**Problem.** `gcloud compute start-iap-tunnel` right after the create failed with "Failed
to lookup instance" (close code 4047), and with 4003 until guestd listened.

**Solution.** [iap.py](iap.py) starts gcloud again on those codes until the boot's deadline,
15 minutes.

## gcloud's interpreter and NumPy

**Problem.** Uploads through the IAP tunnel ran at 5.7 MB/s from a Host in Google Cloud,
and 3.9 to 4.0 MB/s from one outside.

**Context.** gcloud masks every WebSocket frame it sends, in pure Python unless NumPy is
importable, and Google's own advice is to install NumPy for the Python gcloud runs on. With
NumPy, uploads ran at 22 to 25 MB/s in Google Cloud and 15 to 17.6 MB/s from outside
(every measured cost is in the [README](../README.md#gce)).

**Solution.** gcloud runs on Orbit's own interpreter (`CLOUDSDK_PYTHON`, with
`CLOUDSDK_PYTHON_SITEPACKAGES=1`), and NumPy is a dependency of `orbit-run`.

**Decision.** gcloud's tunnel rather than an IAP client of Orbit's own: IAP's protocol is
gcloud's alone, and one process per Sandbox is cheap.

## A Windows GPU VM shows a second monitor

**Problem.** A Windows VM with a T4 or an L4 and GCE's display device had two monitors:
the GPU's, primary, and a "Microsoft Basic Display" of 1920x1080 beside it, onto which
windows and the mouse can go.

**Solution.** The instance of a Windows Sandbox with GPUs has its display device off
(`displayDevice.enableDisplay`). A Linux VM keeps it: its desktop is drawn there, and its
GPUs compute.

## Windows needs GCE's virtual workstation accelerators

**Problem.** On a plain T4, Windows offered 13 modes up to 1366x768 and refused 1920x1080.

**Context.** NVIDIA's GRID driver (21.1, 621.40) licenses a plain T4 as "Virtual
Applications" only. With `nvidia-tesla-t4-vws` or `nvidia-l4-vws` it is "NVIDIA RTX Virtual
Workstation, Licensed (Permanent)", offers 29 modes up to 7680x4320, and renders the
desktop: OpenGL 4.6 on "Tesla T4" or "NVIDIA L4", DirectX 12 on the L4. One installer, from
Google's bucket, serves both models; installed silently (`-s -noreboot -clean`) it took 145
to 163 s and worked without a reboot, and an image with it still boots on a machine without
a GPU.

**Solution.** A Windows Sandbox's machine names the vWS accelerator of its model
([machines.py](machines.py)), and a model without one, A100 or H100, is not offered to
Windows, nor any of a series Windows 10 does not run on (G4, A3).

**Decision.** vWS costs more per hour; a desktop the Run's resolution cannot have would
not be a desktop the agent was measured on.

## A Windows VM without a GPU has one display mode

**Problem.** An N2 VM showed Windows' basic display at 1920x1080 alone; no other resolution
could be set.

**Context.** GCE's display device needs Google's Graphics Array driver (GGA 1.1.9@23), which
Orbit's Windows base leaves out with Google's other components. Installed, it offered 25
modes up to 1920x1440, without a restart.

**Solution.** Importing a Windows base into GCE boots it once, installs GGA and saves that
disk as the base image ([images.py](images.py)). The Provider sets the Run's resolution
with `ChangeDisplaySettingsExW` in the agent's session (`_set_windows_resolution` in
[provider.py](provider.py)) and refuses one the display does not offer, naming those it
does.

**Decision.** The published base stays as it is: on QEMU, which has no such device, the
driver would do nothing.

## A Linux desktop on GCE's display

**Problem.** GNOME on a Linux VM ran at the firmware's 1920x1080 alone.

**Context.** GCE's display device (PCI `1ae0:a002`) has no Linux driver, so the kernel drew
on simpledrm. It is bochs-compatible: `modprobe bochs` and its id written to
`/sys/bus/pci/drivers/bochs-drm/new_id` bound it ("Found bochs VGA, ID 0xb0c5", 8 MiB of
video memory), and after the display manager restarted, X (Wayland off) started at 1024x768
and `xrandr` offered 11 modes from 640x480 to 1360x768. 1600x900 and larger failed
("Configure crtc 0 failed"): bochs keeps two frames, which do not fit in 8 MiB.

**Solution.** The import binds bochs before the display manager starts
([images.py](images.py)). The Provider sets the mode with `xrandr`, as the agent, in its X
session, and refuses one `xrandr` does not offer, naming those it does.

**Decision.** A Linux desktop on GCE is at most 1360x768.

## No service account

**Problem.** The metadata server gives an OAuth token of the instance's service account to
anything in the guest that asks, and no firewall stops it.

**Context.** Without a service account the token endpoint answered 404. The guest still
reads every metadata attribute, the project's name and Orbit's own among them.

**Solution.** Every instance has `serviceAccounts: []`. Its metadata holds what the guest
may know: whether the agent may elevate, `orbit-sudo`, which the Windows boot service reads
at each boot, and the volumes to mount, `orbit-volumes`. guestd's token is never there: the
first connection claims it, and the Host keeps it in its cache for whoever attaches.

**Decision.** The grant of elevation is safe in metadata: the guest reads it but holds no
credential to change it.

## A snapshot is the stopped disk

**Problem.** Validation rounds, snapshot verifiers and kept snapshots boot new Sandboxes
from a stopped one, often more than once.

**Context.** Windows took 58 to 142 s from its shutdown to the instance's `TERMINATED`.
The base's setting that zeroes the page file at shutdown is not why: with it on and with it
off, a guest whose page file held 2.7 GB shut down in 58.5 s; what takes the time was not
found. From the stopped disk: a clone in its zone took 3.5 to 4.4 s and a VM booted from it
answered 88 s later; an instant snapshot 2.1 s, but it goes with its disk; a standard
snapshot 186 s, restored in another region in 100 s; an image 175 s. GCE refused a second
clone of a disk, or of any clone of it, within 30 s of the first
(`403 RESOURCE_OPERATION_RATE_EXCEEDED`), so forks booted from one snapshot at once failed.
It also refused to delete with the instance a disk attached read-only ("Only read-write disk
can be set to auto-delete").

**Solution.** `snapshot()` keeps the boot disk, labelled, deletes the instance and records
the snapshot on the Host; every Sandbox booted from it boots a clone in the disk's zone,
and only when that zone has no room a disk restored, in the next zone, from a standard
snapshot made once. A clone GCE refuses for its rate is asked for again every 10 s, for up
to 15 minutes. A verifier that views a snapshot's volumes gets a clone attached once its
guest is up, read-write so that it goes with the instance: a Linux guest mounts it
read-only, and a Windows guest brings it online (it comes up offline, as a duplicate of
its own disk).

**Decisions.**
- The disk rather than an image or a standard snapshot: the common case, a verifier in the
  same zone, waits seconds rather than minutes.
- A view's disk attached read-write and deleted with its instance rather than attached
  read-only and deleted by the Provider: a Host that dies leaves none behind, since GCE
  deletes the instance at its `maxRunDuration`. The disk is the verifier's own copy, so
  what the guest writes to it reaches nothing else.

## GCE boots only whole images of its own

**Problem.** QEMU frames a disk offline as a layer and boots an overlay on it. GCE boots
only its own images and disks, keeps no layers, and offers no way to change a disk before
it boots.

**Context.** Google's import tool, `gcloud compute images import`, is deprecated, and
unless told the disk holds only data it changes the disk itself ("translation"), installing
Google's guest environment. `images.insert` from a raw disk archive in Cloud Storage takes
the disk as it is. The Windows base, framed for GCE and so imported, boots unchanged on N2,
N1 with T4s, G2 with L4s (NVMe) and C3 (gVNIC and NVMe): it carries their drivers.

**Solution.** [images.py](images.py) frames the disk on the Host as for QEMU, flattens the
chain, and imports it through the staging bucket with `images.insert`, declaring
`UEFI_COMPATIBLE` and `GVNIC`. What must change on the disk afterwards, a Task's build,
NVIDIA's driver, Windows' display driver, is done in a VM booted from the image, whose disk
becomes the next image.

**Decisions.**
- An image is named by the hash of what it is made from, which is its prepared identity:
  GCE gives no digest of a disk, and an image found by that name needs no other check than
  its description's key.
- The import is the base's alone; everything built on it is built in GCE, so the Host
  uploads a base once per disk and framework, never a Task's build.

## The Linux base's network is the QEMU runner's

**Problem.** The Linux base sets the address QEMU's runner gives its guest, `172.30.0.2/24`
with `172.30.0.1` as its gateway and resolver, in
`/etc/systemd/network/20-wired.network`; GCE gives an instance its address over DHCP.

**Context.** With that file replaced by `DHCP=ipv4` for `en*`, the base framed for GCE
booted on N2, guestd answering 99 s after the create call, and on C3, with gVNIC and NVMe,
119 s after it. The metadata server, which DHCP names as the resolver, resolves nothing
under the network's DNS policy, so the resolvers go with it (see the first entry).

**Solution.** The import writes the file, a systemd-resolved drop-in naming `8.8.8.8` and
`1.1.1.1`, and the display's unit ([GCE's display](#a-linux-desktop-on-gces-display)) into
a layer the VM builder's `virt-customize` makes offline (`linux_adaptation` in
[images.py](images.py)).

**Decision.** The published base stays as QEMU needs it. The adaptation is part of the base
image's key (`adaptation_identity`), so changing it imports the base again.

## Ubuntu's NVIDIA modules on the Linux base

**Problem.** Installed as Ubuntu installs them, NVIDIA's modules on the Linux base were
neither linked into its kernel's tree nor indexed, so `modprobe` would not find them.

**Context.** On a plain T4 with the Linux base's kernel, `6.8.0-151-generic`, Ubuntu's
prebuilt, signed modules (`linux-modules-nvidia-595-server-<kernel>`) and the 595.91.07
userspace install in about 60 s. The module package links its modules into the kernel's
tree only when `/boot/vmlinuz-<kernel>` exists, and the base keeps the kernel beside its
modules, in `/usr/lib/modules/<kernel>/vmlinuz`. Its postinst then indexes them against
`/boot/System.map`, which the base lacks too, so the index leaves them out. nouveau holds
the GPU until the next boot; after it, `nvidia-smi` showed `Tesla T4, 595.91.07, 15360 MiB`,
to the agent as well.

**Solution.** The install links `/boot/vmlinuz-<kernel>` to the kernel first and runs
`depmod -a <kernel>` after the packages ([images.py](images.py)); the build VM reboots and
checks that `nvidia-smi` shows 595.91.07.

**Decision.** Ubuntu's prebuilt, signed modules for the base's own kernel, pinned per
kernel (`_LINUX_NVIDIA_MODULES`), so nothing is compiled in the guest. A base on a kernel
not pinned is refused, naming the pinned ones; a new base's kernel adds its modules'
version there.

## The Linux driver needs room the base lacks

**Problem.** The driver's install failed with `ENOSPC` while the module package linked its
modules.

**Context.** The packages take 1.6 GB. The Linux base's root, grown to fill its 7 GB disk,
had 1.7 GB free.

**Solution.** A Linux build VM that installs the driver has a disk at least 4096 MB larger
than its image's (`_LINUX_DRIVER_ROOM_MB` in [images.py](images.py)), whatever the
Sandbox's `storage_mb`.

**Decision.** The room is the build VM's: the image it saves keeps the larger disk, and
every Sandbox booted from that image gets a disk at least as large.

## Deleting a VM takes a minute

**Problem.** A Linux snapshot verifier with `timeout_sec = 120` ran out of time: deleting
the verifier counted against it.

**Context.** Deleting a running instance took 45 to 80 s, while its guest shut down.

**Solution.** `destroy()` returns once GCE has accepted the deletion
(`GceApi.delete_instance(wait=False)`); a view's disk goes with the instance. A deletion
that never happens is still bounded by the instance's `maxRunDuration`.

## IAP keeps the guest's side of a closed tunnel open

**Problem.** Continuing a kept Windows Sandbox failed: the new Gateway tunnel could not
listen on the guest's port 7412 (`WinError 10048`).

**Context.** After the Host closed an IAP tunnel, guestd's connections through it stayed
`ESTABLISHED` in the guest, three per attach still open more than 30 s later, so the
earlier Gateway tunnel's connection never ended and it kept its listeners. On Windows,
shutting a socket down does not end a receive already waiting on it.

**Solution.** A new tunnel replaces the one before it: guestd cancels the older one's event
loop (`_Tunnel` in [`guestd/main.py`](../../guestd/main.py)), which closes its listeners.

**Decision.** The other stale connections are left as they are: each holds a thread in
guestd, a few for each attach of a kept Sandbox.
