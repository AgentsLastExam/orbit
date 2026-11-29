# Run episodes on Google Compute Engine

The `gce` backend runs Linux and Windows VM Tasks as VMs in a Google Cloud project, on
Google Compute Engine (GCE), instead of on the Host's KVM. Use it for VM Tasks that need
GPUs the Host lacks, or to run more VM episodes at once than the Host holds. Each Sandbox is
a fresh VM made for its episode and deleted after it. Your Host keeps the parts that hold
credentials and decisions: the model Gateway, the egress proxy and the episode itself. It
reaches each VM through Google's Identity-Aware Proxy (IAP), so a VM has a public address
only while its network is open. Container Tasks stay with Docker or Daytona, macOS Tasks
with Orchard. How the backend holds Orbit's guarantees on GCE is in
[Providers](../../packages/orbit-run/src/orbit/run/providers/README.md#gce).

## What it gives

- **The same Tasks as QEMU.** A Task's VM disk (`[environment].image`) and its `build.sh` or
  `build.ps1` are made into GCE images in your project the first time a Task needs them, and
  reused by every later run, from any Host, that uses the project.
- **GPUs.** Linux VMs get NVIDIA T4, L4, A100 (40 GB and 80 GB), RTX PRO 6000 or H100;
  Windows VMs get T4 or L4, as NVIDIA RTX Virtual Workstations, which draw the desktop.
  Orbit installs NVIDIA's driver into the Task's image, so a Task's build needs to install
  none.
- **Everything else a VM Task uses:** snapshots for validation rounds, snapshot verifiers
  and `sandbox_retention`, volumes, and every network mode.
- **Desktops** at the Run's `desktop_resolution`, if the VM's display offers that size: a
  Linux desktop's offers sizes up to 1360x768, a Windows desktop's without GPUs up to
  1920x1440, and with GPUs the 29 sizes NVIDIA's driver lists. The default, 1024x768, works
  everywhere, and a size the display does not offer is refused with those it does.

## Before the first run

- **A Google Cloud project with billing**, and these APIs enabled in it:

  ```bash
  gcloud services enable compute.googleapis.com dns.googleapis.com \
    storage.googleapis.com iap.googleapis.com --project PROJECT
  ```

- **The Google Cloud CLI on the Host, signed in.** Orbit signs every call it makes, and
  opens every IAP tunnel, as gcloud's active account, so there is no key to put in `.env`.
  Sign in with `gcloud auth login`, or on a machine without a browser with
  `gcloud auth activate-service-account --key-file KEY.json`. Orbit runs gcloud on its own
  Python, which brings NumPy, the module gcloud's IAP tunnel needs for speed, so there is
  nothing more to install for it.
- **Docker on the Host.** Orbit's VM builder, a container image, installs Orbit's software
  into a VM disk, and it is part of each base image's identity, so every Host that prepares
  Tasks for GCE uses it. The Host that first makes a project's base image from a disk also
  needs `/dev/kvm` and `qemu-img`, as for QEMU, and room in the Orbit cache for the pulled
  disk, a raw copy of it and its compressed archive at once: the Windows base pulls as a
  17.7 GB disk and packs into a 10.6 GB archive.
- **IAM roles for the account.** A project Owner has them all. Otherwise grant:

  | For | Role |
  |---|---|
  | `orbit gce setup`, once | Compute Network Admin (`roles/compute.networkAdmin`), Compute Security Admin (`roles/compute.securityAdmin`), DNS Administrator (`roles/dns.admin`), Storage Admin (`roles/storage.admin`) |
  | Every run | Compute Instance Admin (v1) (`roles/compute.instanceAdmin.v1`), for VMs, disks, images and snapshots; IAP-secured Tunnel User (`roles/iap.tunnelResourceAccessor`); DNS Reader (`roles/dns.reader`), with which each run checks the setup; Storage Admin on the staging bucket, for uploading disks |

- **Quota** in each region you list. GCE counts it per region, and a create past one is
  refused like a create in a zone that is out of stock:

  | Sandbox | Quota |
  |---|---|
  | Every one | `SSD_TOTAL_GB` for its boot disk; `IN_USE_ADDRESSES` while its network is open |
  | Without GPUs | `N2_CPUS` |
  | With T4s | `CPUS`, and `NVIDIA_T4_GPUS`, or for Windows `NVIDIA_T4_VWS_GPUS` |
  | With L4s | `NVIDIA_L4_GPUS`, or for Windows `NVIDIA_L4_VWS_GPUS` |
  | With A100s, RTX PRO 6000s or H100s | the model's GPU quota |

  `gcloud compute regions describe REGION --project PROJECT` lists them with what is used.
  A project may have no GPU quota at all; ask for it on the console's Quotas page.

## Configure the backend

Put the settings in a run TOML, here `gce.toml`, and name `gce` in the Run's Providers. This
list runs container Tasks in local Docker and every Linux and Windows VM Task on GCE
([Provider selection](../specs/sandbox-image.md#provider-selection)):

```toml
[sandbox]
providers = ["docker:runc", "gce"]

[sandbox.gce]
project = "PROJECT"
# In order of preference: each VM goes to the first that offers its machine and has room.
zones = [
  "us-central1-a", "us-central1-b", "us-central1-c", "us-central1-f",
  "us-east1-b", "us-east1-c", "us-east1-d",
  "us-east4-a", "us-east4-b", "us-east4-c",
  "us-west1-a", "us-west1-b", "us-west1-c",
  "northamerica-northeast1-a", "northamerica-northeast1-b", "northamerica-northeast1-c",
]
vpc_network = "orbit-sandboxes"        # the VPC network the VMs live in; the default
image_staging_bucket = "PROJECT-orbit" # disks pass through it on their way into images
lifetime_hours = 24                    # GCE deletes a VM this long after it starts
retained_lifetime_hours = 72           # the same, for VMs kept with sandbox_retention
```

Pass it with `--config gce.toml`, or set `ORBIT_RUN_CONFIG=$PWD/gce.toml` so that every
command reads it. `--set 'sandbox.providers=["docker:runc", "gce"]'` changes the list for
one command. A bucket name is global across Google Cloud, so choose one of your own.

## Set up the project

Once per project, and again after you add zones in a new region:

```bash
uv run orbit gce setup --config gce.toml
```

It makes, in the project, what every run checks for before it starts a VM:

- **The network** `orbit-sandboxes` and, for each region of your zones, a subnetwork
  `orbit-sandboxes-<region>` of its own private range. Nothing else of yours goes in it.
- **Firewall rules** that let only IAP reach Orbit's service in the VMs (guestd, on TCP
  port 7411), deny the VMs all outgoing traffic, and let out only a VM Orbit has opened.
  VMs in the network cannot reach one another.
- **A DNS policy**, `orbit-sandboxes-no-metadata-dns`. Every GCE VM can ask Google's
  metadata server to resolve names, whatever the firewall says; this policy makes it
  resolve none, so a VM whose network is closed cannot look names up, or carry data out in
  them. A VM resolves names through public resolvers while its network is open.
- **The staging bucket**, if you name one, with uniform access and public access
  prevented. It holds a disk only while it is made into an image.

What already exists is left as it is, so running it again is safe. Something that exists
under one of these names but differs from what setup makes is reported and left alone:
change or delete it yourself, or choose another `vpc_network`. A network takes one DNS
policy, so a network that already has another is reported too.

## The first run

```bash
uv run orbit prepare TASK --config gce.toml
uv run orbit run TASK --agent codex-cli --config gce.toml
```

`orbit prepare` makes the Task's images and prints the Provider chosen for each. The first
time a project sees a base disk it imports it, and every Task built on that base reuses it:

| Image | Made once per | Took |
|---|---|---|
| The Linux base | base disk and Orbit version | about 3 minutes |
| The Windows base | base disk and Orbit version | 13 to 16 minutes |
| NVIDIA's driver, for a GPU Task that uses its image directly | base image, the GPU models the Task accepts, and its storage | about 7 minutes on Linux, 12 on Windows |
| A Task's build, with NVIDIA's driver first for a GPU Task | Task, base and Orbit version | on Linux, its build script's time and about 3 minutes more |

Then every episode creates its VMs, and a Task whose agent works without the network also
waits for the network to open for setup and to close again. What each of those took, and
how fast commands and files reach a VM from inside and outside Google Cloud, is in the
[Providers' costs](../../packages/orbit-run/src/orbit/run/providers/README.md#gce).

The Gateway and the egress proxy stay on your Host: a VM reaches them through its IAP
tunnel, closed network or not, so an `allowlist` or `blocklist` Task's downloads pass
through your Host's connection.

## Choose zones

List the zones you want, in order: cheaper or nearer first. Each VM goes to the first zone
that offers its machine and has room for it, and a VM booted from a snapshot to the
snapshot's zone first. A zone that does not offer a GPU model at all is skipped, and a run
whose GPU Task no listed zone serves is refused before anything starts, naming the
accelerator it needs. Which zones offer a model:

```bash
gcloud compute accelerator-types list --filter="name=nvidia-l4-vws" --project PROJECT
```

A zone that offers a model can still be out of it. GCE then refuses the VM, sometimes after
it has started making it, and Orbit removes whatever was made and tries the next zone, then
the next machine the Task accepts. In November 2026 a Windows L4 was refused in 13 zones of
the US and Canada before the 14th had one, while a Windows T4 was made at the first try, so
list many zones for Tasks that may get L4s. When every zone refuses, the episode ends in an
environment error that names each zone's reason, which the Run's `episode_retries` runs
again.

## What it costs

- **A VM is billed while it exists**: its machine, its GPUs and its boot disk. A GPU
  machine of a fixed shape may give more CPUs and memory than the Task declares; Orbit uses
  it, logs a warning naming what it gives, and records it. H100s come only eight at a time.
- **Windows GPUs are virtual workstations**, which cost more an hour than the same GPU
  plain: with a plain GPU Windows cannot show a desktop larger than 1366x768.
- **A public address only while the network is open**: during setup and for Tasks whose
  agent network is `open`.
- **Images are kept** for reuse, and their storage is billed: the Linux base's archive is
  about 2.5 GB, the Windows base's about 10.6 GB, and each Task's image is a whole disk of
  its own.
- **Kept VMs run until `retained_lifetime_hours`**, and kept snapshots, which are stopped
  disks, until you destroy them.

## Kept VMs and snapshots

A VM kept with `sandbox_retention`, and a snapshot, can be continued only from the Host
that kept it, which holds what Orbit needs to reach it; a snapshot is destroyed from there
too. To see and remove them:

```bash
uv run orbit sandbox list --config gce.toml
uv run orbit sandbox destroy gce:ZONE/INSTANCE --config gce.toml
uv run orbit sandbox destroy gce:snapshot:ZONE/DISK --config gce.toml
```

The list shows the project's kept VMs and the snapshots this Host recorded. Orbit labels
everything it makes `orbit-run-managed=true` and acts only on what carries that label, so
other tools in the project are not affected. GCE itself deletes any VM a crashed run left
behind once its lifetime has passed. To see everything Orbit has in a project, its images
included, which no Orbit command deletes:

```bash
gcloud compute instances list --filter="labels.orbit-run-managed=true" --project PROJECT
gcloud compute disks list --filter="labels.orbit-run-managed=true" --project PROJECT
gcloud compute images list --filter="labels.orbit-run-managed=true" --project PROJECT
gcloud compute snapshots list --filter="labels.orbit-run-managed=true" --project PROJECT
```

Images pile up: an image is named by what it is made from, so a new Orbit version, base disk
or Task build makes new ones and the old ones are never used again. Delete those you no
longer need by hand. Its `orbit-run-image` label tells an image's kind, and its description
lists what it was made from. An image a later run needs is made again:

```bash
gcloud compute images list --filter="labels.orbit-run-managed=true" \
  --sort-by=creationTimestamp --format="table(name,labels.orbit-run-image,creationTimestamp)" \
  --project PROJECT
gcloud compute images delete IMAGE --project PROJECT
```

## Checking a project

To check that a project gives every guarantee, run the GCE suites against your settings.
They create billable VMs. The first needs no GPU quota; the second adds GPU Tasks, which
need quota for T4s and, for Windows, T4 virtual workstations:

```bash
ORBIT_TEST_GCE_CONFIG=$PWD/gce.toml uv run pytest -m "needs_gce and not needs_gpu"
ORBIT_TEST_GCE_CONFIG=$PWD/gce.toml uv run pytest -m needs_gce
```

## When something fails

| Message | Cause |
|---|---|
| `gcloud is not installed` | install the Google Cloud CLI on the Host |
| `gcloud gave no access token` | sign gcloud in (`gcloud auth login`) |
| `GCE refused project ... to gcloud's account` | the project name is wrong, its Compute Engine API is not enabled, or the account has no role in it |
| ``lacks what `orbit gce setup` makes`` | run `orbit gce setup`, again after adding zones in a new region |
| `exist under Orbit's names but differ` | something of that name was made another way; change or delete it, or choose another `vpc_network` |
| `the bucket name ... is taken by another project` | choose another `image_staging_bucket` |
| `imports VM disks through sandbox.gce.image_staging_bucket` | set `image_staging_bucket`; it is needed to import a base |
| `no zone of sandbox.gce.zones ... offers` | no listed zone offers the GPU the Task needs: add zones that do |
| `GCE has no machine for` | the Task asks for what no GCE machine holds, such as three T4s or more than 80 CPUs without GPUs |
| `GCE has no room for this Sandbox now` | every zone was out of the machine, or the region's quota was used up (`QUOTA_EXCEEDED`): add zones, ask for quota, or run again later |
| `the IAP tunnel ... did not open`, with `4033` | the account lacks IAP-secured Tunnel User |
| `the IAP tunnel ... did not open`, with `4003` | nothing answered on guestd's port while the VM booted, 15 minutes for a new VM and 2 minutes when continuing a kept one: the VM did not boot, or guestd did not start in it |
| `the IAP tunnel ... did not open`, with `4047` | IAP never found the VM: it is gone, or in another project |
| `offers no ... mode; it offers` | the Run's `desktop_resolution` is larger than the VM's display offers; choose one it lists |
| `pinned for kernel` | the Linux Task's base runs a kernel for which Orbit has no NVIDIA driver |
