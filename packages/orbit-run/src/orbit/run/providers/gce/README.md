# GCE

[All Providers](../README.md)

`GceProvider` runs Linux and Windows VM Tasks on Google Compute Engine, in the Google Cloud
project `sandbox.gce.project`: VMs of the disks QEMU boots, framed with the same guestd,
which the Host reaches only by connections it opens itself. Operating it is in
[`docs/guides/gce.md`](../../../../../../../docs/guides/gce.md), and why each choice below was
made in [`gce/AGENTS.md`](AGENTS.md).

| GCE | What the Provider does |
|---|---|
| Boots only whole images of its own format | Makes the disk a Task names, and each build on it, a GCE image of Orbit's own ([GCE images](#gce-images)). A Sandbox's boot disk is made from the image, `pd-balanced` (`hyperdisk-balanced` on G4), sized as on QEMU in whole GiB ([Writable storage](../README.md#writable-storage)) |
| Lets a VM without an external address take connections from outside Google Cloud only through IAP, from `35.235.240.0/20` | guestd listens on 7411, which the network's firewall and a Windows guest's own open to IAP's range alone. For each Sandbox the Host runs `gcloud compute start-iap-tunnel` to that port from its loopback ([`gce/iap.py`](iap.py)), starting it again whenever it exits while in use, and, right after a create, on IAP's close codes 4047 (it does not know the instance yet) and 4003 (guestd does not listen yet), for up to 15 minutes. Every connection presents the Sandbox's token, which the Host keeps in `gce/sandboxes/<zone>/<instance>` in the Orbit cache. gcloud runs on Orbit's own interpreter, which has NumPy to mask its WebSocket frames |
| Lets no connection from a VM reach the Host | A guestd connection of its own, through the same tunnel, carries the [Gateway](../README.md#gateway-address) and the egress proxy onto the guest's loopback, sealed or not |
| Applies a firewall change to new connections only | `orbit gce setup` makes the network `sandbox.gce.vpc_network`, whose rules deny every Sandbox all egress and let out one tagged `orbit-egress-open`, which also needs an external address ([`gce/setup.py`](setup.py)). Opening gives the instance both and waits until eight TLS handshakes from the guest at once complete, round after round, for 10 s. Sealing takes both away and waits, at most 90 s, until a canary connection the guest keeps using has broken and no handshake completes, twice in a row, then empties the guest's cache of names. A Sandbox created sealed has neither tag nor address |
| Answers every VM at its metadata server, `169.254.169.254`, whatever the firewall: DNS, the instance's metadata, and tokens of its service account | The network's DNS server policy, `<network>-no-metadata-dns`, forwards every query the metadata server takes to an address that answers none, as setup and every run's preflight check. The guest resolves names through `8.8.8.8` and `1.1.1.1` over its own egress, so only while it is open, and a Linux guest names its own host at `127.0.1.1` in `/etc/hosts`, so that `sudo` needs no DNS. No instance has a service account, and its metadata holds only what the guest may read: the grant of elevation (`orbit-sudo`) and the volumes to mount (`orbit-volumes`) |
| Has capacity per zone, and may report a shortage only after the instance appeared | Creates in the first zone of `sandbox.gce.zones` that offers the machine's accelerator. A capacity or quota error moves on to the next zone, once the instance is shown gone, and then to the next machine the Task accepts ([GCE machines](#gce-machines)); when every zone fails, `ProviderCapacityError` names each zone's reason. A Sandbox that boots from a snapshot, or views one's volumes, tries the snapshot's zone first |
| Runs an instance until it is deleted, and may stop it for host maintenance | Every instance has a `maxRunDuration` of `sandbox.gce.lifetime_hours`, or `retained_lifetime_hours` for a kept one, after which GCE deletes it; one that host maintenance stops is not restarted |
| Holds every tool's resources in a project | Instances, disks, snapshots and images are labelled `orbit-run-managed=true`, and instances and their disks also with the episode, role and retention (`orbit-run-episode`, `orbit-run-role`, `orbit-run-retention`); listing and destroying act only on those. A create carries a `requestId`, and one that is cancelled or loses its answer is looked up by name and deleted |

A kept instance, `gce:<zone>/<instance>`, is driven again only from the Host that kept it,
through a new IAP tunnel with the token in its cache; whether it is sealed is read from the
instance, which has no external address while it is.

Each snapshot boot clones the saved disk. Deleting inherited files on the clone releases
space locally and reduces the charge kept with its next snapshot. The size GCE provisions
in whole GiB remains independent of the room available to the agent.

### GCE images

A GCE image is named by the hash of what it is made from, `orbit-<kind>-<40 hex>`, labelled
`orbit-run-managed=true` and `orbit-run-image=<kind>`, and its description lists the hash
and what it covers. GCE gives no digest of a disk, so that hash is the image's prepared and
observed identity, which the RunLock records beside the image's id. An image of the name
that is `READY` is used as it is, and one that `FAILED` is made again. A Host makes each
under a lock in the Orbit cache (`gce-images/<name>.lock`), and waits, up to an hour, for
one another Host is making ([`gce/images.py`](images.py)):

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
  ([VM preparation](../../../../../../../docs/specs/sandbox-image.md#vm-preparation)), with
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

[`gce/machines.py`](machines.py) chooses a Sandbox's machine from its resources and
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
