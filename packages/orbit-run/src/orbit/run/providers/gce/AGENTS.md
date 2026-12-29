# GCE Provider: problems and decisions

How this Provider works, and what it costs, is in the Providers [README](README.md#gce).
This file records the problems peculiar to GCE and what we decided. Measurements were made
in November 2026 in one project, from a Host in Google Cloud.

## The metadata server answers DNS that no firewall stops

**Problem.** A VM whose egress the VPC's firewall denies still resolves names through the
metadata server, `169.254.169.254`, which no firewall rule applies to. A sealed agent could
carry data out in the names it asks for.

**Background.** A VPC's DNS server policy can send every query the metadata server takes to
other name servers; sent to an address no subnetwork holds, every name fails. A guest that
asks public resolvers instead reaches them only while its egress is open, but a Linux
guest's systemd-resolved answered from its cache right after the seal.

**Decision.** `orbit gce setup` binds the policy `<network>-no-metadata-dns` to the network
([setup.py](setup.py)), which every run's preflight checks; guests resolve through `8.8.8.8`
and `1.1.1.1`, and sealing an open guest empties its cache of names. A policy of the network
rather than a rule in the guest, which root could undo. Windows' resolvers are set again at
every start, so a snapshot, or an image whose resolvers an earlier build changed, still
resolves only while open.

## A Linux guest cannot resolve its own name

**Problem.** In a sealed Linux guest every `sudo` waited 40 s on DNS for the guest's own
name (`sudo: unable to resolve host ...`), and one start in three failed to prove the
framework root in time.

**Background.** GCE's DHCP makes the guest's hostname its internal FQDN, which only the
metadata server resolves; Orbit's Linux base names no such host in `/etc/hosts`, and its
`nsswitch.conf` has no `myhostname`.

**Decision.** At every start, before anything runs as the agent, the Provider maps the
hostname and its first label to `127.0.1.1` in `/etc/hosts`, as Debian's installer does. At
every start rather than in the image: each instance, and each Sandbox booted from a
snapshot, has a name of its own.

## A firewall change leaves connections open

**Problem.** Taking the open tag away stopped new connections at once, but a connection the
guest had opened while open still worked 30 s later: a background process of setup or of
an installer would have kept the internet through the agent's phase. Opening has the
converse flaw: after the first TLS handshake went through, about one new connection in three
still failed for up to 17 s.

**Background.** Removing the external address as well broke such a connection 22 to 24 s
after the removal began, in three runs; that delay is GCE's, not a promise.

**Decision.** Sealing removes the tag and the address and waits on what happens to real
connections rather than for a fixed delay: a canary in the guest keeps one TLS connection in
use, and the seal holds once that connection has broken and new handshakes fail. Opening
waits until every handshake has gone through for 10 s.
- A canary that cannot connect, as GCE refuses some new connections even while open, is
  started again, three times in all, and then the seal fails, as it does when the canary
  ends first: without its connection the wait proves nothing.
- A connection the host closes cleanly is replaced, since servers close long-used ones;
  only one that fails counts.
- An instance whose seal was cut short, or whose address is left without the tag, may hold
  connections made while open, so it is opened again, and waited for, before it is sealed.

## The network's MTU

**Problem.** GCE gives a VPC network an MTU of 1460 unless told otherwise. A guest whose
interface keeps a larger one sends packets the network drops, and connections that send
them, TLS handshakes among them, stall.

**Background.** Google's images take the network's MTU through Google's guest environment,
which Orbit's bases leave out; they keep Ethernet's 1500.

**Decision.** `orbit gce setup` makes the network with an MTU of 1500, and setup and the
preflight report a network of Orbit's name with another ([setup.py](setup.py)). The network
changes rather than the bases, which stay as QEMU boots them. This follows Google's
documentation; no guest in a 1460 network was tried.

## Capacity errors come after the instance appeared

**Problem.** An L4 vWS machine was refused in 13 zones in a row before one had room, and in
one zone the instance showed `STAGING` before its create failed for capacity and GCE
deleted it.

**Decision.** Every create waits for its operation's result ([api.py](api.py)); a capacity
or quota error moves on to the next of `sandbox.gce.zones`, then to the next machine the
Task accepts, once the instance and any disk of its name are shown gone. Zones are the
operator's to list, cheapest or nearest first, and the Provider never retries one zone in a
loop. A create carries a `requestId`, and one that is cancelled or loses its answer is
looked up by its name and deleted.

## gcloud's interpreter and NumPy

**Problem.** Uploads through the IAP tunnel ran at 5.7 MB/s.

**Background.** gcloud masks every WebSocket frame it sends in pure Python unless NumPy is
importable, and Google advises installing NumPy for the Python gcloud runs on. With NumPy,
uploads ran at 22 to 25 MB/s.

**Decision.** gcloud runs on Orbit's own interpreter (`CLOUDSDK_PYTHON`, with
`CLOUDSDK_PYTHON_SITEPACKAGES=1`), and NumPy is a dependency of `orbit-run`. gcloud's tunnel
rather than an IAP client of Orbit's own: IAP's protocol is gcloud's alone, and one process
per Sandbox is cheap.

## A Windows GPU VM shows a second monitor

**Problem.** A Windows VM with a T4 or an L4 and GCE's display device had two monitors, the
GPU's and a "Microsoft Basic Display" beside it, onto which windows and the mouse could go.

**Decision.** The instance of a Windows Sandbox with GPUs has the display device off
(`displayDevice.enableDisplay`). A Linux VM keeps it: its desktop is drawn there, and its
GPUs compute.

## Windows needs GCE's virtual workstation accelerators

**Problem.** On a plain T4, Windows offered no mode above 1366x768.

**Background.** NVIDIA's GRID driver licenses a plain T4 for virtual applications only.
With the virtual workstation (vWS) accelerators, `nvidia-tesla-t4-vws` and `nvidia-l4-vws`,
it is licensed as a workstation, offers modes up to 7680x4320 and renders the desktop.

**Decision.** A Windows Sandbox's machine names the vWS accelerator of its model
([machines.py](machines.py)); a model without one, or of a series Windows 10 does not run
on, is not offered to Windows. vWS costs more per hour, but a desktop below the Run's
resolution would not be the desktop the agent is measured on.

## A Windows VM without a GPU has one display mode

**Problem.** A Windows VM without a GPU showed Windows' basic display at 1920x1080 alone.

**Background.** GCE's display device needs Google's Graphics Array driver (GGA), which
Orbit's Windows base leaves out with Google's other components; with it, Windows offered
modes up to 1920x1440.

**Decision.** Importing a Windows base into GCE boots it once to install GGA, and that disk
is the base image ([images.py](images.py)). The published base stays as it is: on QEMU,
which has no such device, the driver would do nothing.

## A Linux desktop on GCE's display

**Problem.** GNOME on a Linux VM ran at the firmware's 1920x1080 alone.

**Background.** GCE's display device (PCI `1ae0:a002`) has no Linux driver, but speaks
bochs' interface: with the `bochs` driver bound to it, X offered modes up to 1360x768.
Larger ones fail, as bochs keeps two frames and the device has 8 MiB of video memory.

**Decision.** The import binds `bochs` before the display manager starts
([images.py](images.py)), and a Linux desktop on GCE is at most 1360x768.

## No service account

**Problem.** The metadata server gives an OAuth token of the instance's service account to
anything in the guest that asks, and no firewall stops it.

**Decision.** Every instance has `serviceAccounts: []`, so the token endpoint answers 404.
The guest still reads every metadata attribute, so the metadata holds only what the guest
may know: whether the agent may elevate (`orbit-sudo`) and the volumes to mount
(`orbit-volumes`). The grant of elevation is safe there, as the guest holds no credential
to change it; guestd's token is never there, since the first connection claims it.

## A snapshot is the stopped disk

**Problem.** Validation rounds, snapshot verifiers and kept snapshots boot new Sandboxes
from a stopped one, often more than once.

**Background.** Windows took 58 to 142 s from its shutdown until GCE showed the instance
stopped. From the stopped disk, a clone in its zone took about 4 s; a standard snapshot
took 186 s and an image 175 s; an instant snapshot goes with its disk. GCE refuses a second
clone of a disk, or of any clone of it, within about 30 s of the first
(`RESOURCE_OPERATION_RATE_EXCEEDED`), and will not delete a disk attached read-only with its
instance.

**Decision.** `snapshot()` keeps the boot disk and deletes the instance. A Sandbox booted
from it boots a clone in the disk's zone, and only where that zone cannot place it a disk
restored in another zone from a standard snapshot made once, so the common case, a
verifier in the same zone, waits seconds rather than minutes. A clone refused for its rate
is asked for again every 10 s, for up to 15 minutes. A verifier that views a snapshot's
volumes gets a clone attached read-write and deleted with its instance, rather than one
attached read-only that the Provider deletes: a Host that dies then leaves no disk behind,
and the guest writes only to its own copy.

## GCE boots only whole images of its own

**Problem.** QEMU frames a disk offline as a layer and boots an overlay on it. GCE boots
only its own images and disks, keeps no layers, and offers no way to change a disk before
it boots.

**Background.** Google's import tool, `gcloud compute images import`, is deprecated and
changes the disk itself, installing Google's guest environment; `images.insert` from a raw
disk archive in Cloud Storage takes the disk as it is. Orbit's bases carry the drivers
GCE's machines need.

**Decision.** [images.py](images.py) frames the disk on the Host as for QEMU, flattens the
chain and imports it with `images.insert`. What must change on the disk afterwards, a
Task's build, NVIDIA's driver, Windows' display driver, is done in a VM booted from the
image, whose disk becomes the next image, so the Host uploads a base once per disk and
framework, never a Task's build. An image is named by the hash of what it is made from,
which is its prepared identity, since GCE gives no digest of a disk.

## The Linux base's network is the QEMU runner's

**Problem.** The Linux base gives itself the static address QEMU's runner expects
(`/etc/systemd/network/20-wired.network`), where GCE gives an instance its address over
DHCP.

**Decision.** The import writes DHCP into that file, a systemd-resolved drop-in naming the
public resolvers and the display's unit ([GCE's display](#a-linux-desktop-on-gces-display))
into a layer the VM builder's `virt-customize` makes offline (`linux_adaptation` in
[images.py](images.py)). The published base stays as QEMU needs it, and the adaptation is
part of the base image's key (`adaptation_identity`), so changing it imports the base again.

## Ubuntu's NVIDIA modules on the Linux base

**Problem.** Installed as Ubuntu installs them, NVIDIA's modules on the Linux base were
neither linked into its kernel's tree nor indexed, so `modprobe` did not find them.

**Background.** The module package links its modules only when `/boot/vmlinuz-<kernel>`
exists, and indexes them against `/boot/System.map`; the base has neither, as it keeps its
kernel in `/usr/lib/modules/<kernel>/vmlinuz`.

**Decision.** The install links `/boot/vmlinuz-<kernel>` to the kernel first and runs
`depmod -a <kernel>` after the packages ([images.py](images.py)). Ubuntu's prebuilt, signed
modules are pinned per kernel (`_LINUX_NVIDIA_MODULES`), so nothing is compiled in the
guest; a base on a kernel not pinned is refused, and a new base's kernel adds its modules'
version there.

## A Sandbox's storage_mb is what its root has free

**Decision.** A boot disk is sized once, as QEMU's overlay is
([QEMU](../qemu/AGENTS.md#a-vms-disk-is-made-for-what-its-image-holds)), from what the root
of its image or snapshot held as it was saved (the image's `orbit-run-used-mb` label, the
snapshot record's `used_mb`) and the room, in whole GiB, as GCE sizes disks; no disk grows
while it runs, and Orbit's reserve holds the rest. A clone's filesystem can shrink as well as
grow between boot and save. As on QEMU, the next clone pays for the change in either
direction, down to zero, and a request too small for the current snapshot fails before any
disk is cloned.

## Deleting a VM takes a minute

**Problem.** Deleting a VM takes 45 to 80 s while its guest shuts down, and an episode
waits for each Sandbox it releases.

**Decision.** `destroy()` returns once GCE has accepted the deletion; a view's disk goes
with the instance. A deletion that never happens is still bounded by the instance's
`maxRunDuration`.

## IAP keeps the guest's side of a closed tunnel open

**Problem.** Continuing a kept Windows Sandbox failed: the new Gateway tunnel could not
listen on the guest's port 7412 (`WinError 10048`).

**Background.** After the Host closed an IAP tunnel, guestd's connections through it stayed
`ESTABLISHED` in the guest, so the earlier Gateway tunnel never ended and kept its
listeners; on Windows, shutting a socket down does not end a receive already waiting on it.

**Decision.** A new tunnel replaces the one before it: guestd cancels the older one's event
loop (`_Tunnel` in [`guestd/main.py`](../../guestd/main.py)), which closes its listeners.
The other stale connections are left, as each holds only a thread in guestd, a few for each
attach of a kept Sandbox.

## IAP closes a connection the Host has sent nothing on for an hour

**Problem.** Every agent phase longer than an hour ended in `GuestUnreachableError`, on a
guest that had not restarted.

**Background.** IAP disconnects a forwarded TCP session after an hour of inactivity. A
Harness command sends its CLI's output to files, and the Host sends nothing while it waits
for the command, so nothing crossed that connection and IAP closed it 3,600 s after the
command's request. gcloud 572 then reconnected to the session, but gcloud 586 ends the
local connection.

**Decision.** While a call waits for its reply, the Host writes a `keepalive` line after
each `KEEPALIVE_SEC` (60 s) in which it wrote nothing
([`guestd/protocol.py`](../../guestd/protocol.py)), on every Provider, as a line a minute
costs nothing.
