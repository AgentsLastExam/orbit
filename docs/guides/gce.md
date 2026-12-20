# Run episodes on Google Compute Engine

The `gce` backend runs Linux and Windows VM Tasks as VMs in a Google Cloud project instead
of on the Host's KVM: for GPUs the Host lacks, or more VM episodes at once than it holds.
Each Sandbox is a fresh VM, deleted after its episode. The Gateway, the egress proxy and the
episode stay on your Host, which reaches each VM through Google's Identity-Aware Proxy
(IAP); a VM has a public address only while its network is open. Container Tasks stay with
Docker or Daytona, macOS Tasks with Orchard. How the backend works is in
[Providers](../../packages/orbit-run/src/orbit/run/providers/gce/README.md#gce).

A Task runs as on QEMU: its VM disk and its `build.sh` or `build.ps1` become GCE images in
your project the first time a Task needs them, reused by every later run that uses the
project. Linux VMs can have NVIDIA T4, L4, A100, RTX PRO 6000 or H100 GPUs, Windows VMs T4
or L4 as NVIDIA RTX Virtual Workstations; Orbit installs NVIDIA's driver itself. Snapshots,
volumes, retention and every network mode work as elsewhere. A `desktop_resolution` the
VM's display does not offer is refused with the sizes it does; the default, 1024x768, works
everywhere.

## Before the first run

- **A Google Cloud project with billing** and these APIs:

  ```bash
  gcloud services enable compute.googleapis.com dns.googleapis.com \
    storage.googleapis.com iap.googleapis.com --project PROJECT
  ```

- **The Google Cloud CLI on the Host, signed in** (`gcloud auth login`, or
  `gcloud auth activate-service-account --key-file KEY.json`). Orbit acts as gcloud's active
  account, so there is no key to put in `.env`.
- **Docker on the Host**, for Orbit's VM builder. The Host that first imports a base disk
  into a project also needs `/dev/kvm`, `qemu-img` and room in the Orbit cache for the disk,
  a raw copy of it and its archive at once.
- **IAM roles for the account.** A project Owner has them all. Otherwise grant:

  | For | Role |
  |---|---|
  | `orbit gce setup`, once | Compute Network Admin (`roles/compute.networkAdmin`), Compute Security Admin (`roles/compute.securityAdmin`), DNS Administrator (`roles/dns.admin`), Storage Admin (`roles/storage.admin`) |
  | Every run | Compute Instance Admin (v1) (`roles/compute.instanceAdmin.v1`); IAP-secured Tunnel User (`roles/iap.tunnelResourceAccessor`); DNS Reader (`roles/dns.reader`); Storage Admin on the staging bucket |

- **Quota** in each region you list, which GCE counts per region:

  | Sandbox | Quota |
  |---|---|
  | Every one | `SSD_TOTAL_GB` for its boot disk; `IN_USE_ADDRESSES` while its network is open |
  | Without GPUs | `N2_CPUS` |
  | With T4s | `CPUS`, and `NVIDIA_T4_GPUS`, or for Windows `NVIDIA_T4_VWS_GPUS` |
  | With L4s | `NVIDIA_L4_GPUS`, or for Windows `NVIDIA_L4_VWS_GPUS` |
  | With A100s, RTX PRO 6000s or H100s | the model's GPU quota |

  `gcloud compute regions describe REGION --project PROJECT` shows them. A new project may
  have no GPU quota; ask for it on the console's Quotas page.

## Configure the backend

Put the settings in a run TOML, here `gce.toml`, and name `gce` in the Run's Providers. This
list runs container Tasks in local Docker and every Linux and Windows VM Task on GCE
([Provider selection](../specs/sandbox-image.md#provider-selection)):

```toml
[sandbox]
providers = ["docker:runc", "gce"]

[sandbox.gce]
project = "PROJECT"
zones = ["us-central1-a", "us-central1-b", "us-east1-b", "us-east4-a"]  # preferred first
vpc_network = "orbit-sandboxes"        # the default
image_staging_bucket = "PROJECT-orbit" # disks pass through it into images; globally unique
lifetime_hours = 24                    # GCE deletes a VM this long after it starts
retained_lifetime_hours = 72           # the same, for VMs kept with sandbox_retention
```

Pass it with `--config gce.toml`, or set `ORBIT_RUN_CONFIG=$PWD/gce.toml` so that every
command reads it.

Each VM goes to the first listed zone that offers its machine and has room, and a VM booted
from a snapshot to the snapshot's zone first. GPUs, Windows L4s above all, are often out of
stock in a zone that offers them, so list many zones for GPU Tasks. Orbit removes whatever a
refused create left and tries the next zone, then the next machine the Task accepts; when
every zone refuses, the episode ends in an environment error naming each zone's reason. To
see which zones offer a model:

```bash
gcloud compute accelerator-types list --filter="name=nvidia-l4-vws" --project PROJECT
```

## Set up the project

Once per project, and again after you add zones in a new region:

```bash
uv run orbit gce setup --config gce.toml
```

It makes the network `orbit-sandboxes` with a subnetwork per region; firewall rules that let
only IAP reach guestd (TCP 7411), keep VMs from one another and deny outgoing traffic except
from a VM Orbit opened; a DNS policy that stops the metadata server resolving names for a
VM; and the staging bucket, if you name one. What exists is left alone, so running it again
is safe; something under one of these names that differs from what setup makes is reported
for you to change, delete or avoid with another `vpc_network`.

## Run

```bash
uv run orbit prepare TASK --config gce.toml
uv run orbit run TASK --agent codex-cli --config gce.toml
```

`orbit prepare` makes the Task's images and prints the Provider chosen for each. Importing a
base disk into a project takes minutes, a Windows base about a quarter of an hour; every
Task on that base then reuses it. The Gateway and egress proxy stay on your Host, so an
`allowlist` or `blocklist` Task's downloads pass through your Host's connection.

## What it costs

- A VM is billed while it exists: machine, GPUs and boot disk. A GPU machine of a fixed
  shape may give more CPUs and memory than the Task declares; Orbit uses them, warns and
  records it. H100s come only eight at a time.
- Windows GPUs are virtual workstations, dearer than the same GPU plain, since with a plain
  GPU Windows shows no desktop larger than 1366x768.
- A public address exists only while the network is open.
- Images are kept for reuse and their storage is billed; each Task's image is a whole disk.
- Kept VMs run until `retained_lifetime_hours`; kept snapshots stay until you destroy them.

## Kept VMs, snapshots and images

A kept VM or snapshot can be continued, and a snapshot destroyed, only from the Host that
kept it:

```bash
uv run orbit sandbox list --config gce.toml
uv run orbit sandbox destroy gce:ZONE/INSTANCE --config gce.toml
uv run orbit sandbox destroy gce:snapshot:ZONE/DISK --config gce.toml
```

Orbit labels everything it makes `orbit-run-managed=true` and acts only on what carries the
label, so other tools in the project are unaffected; GCE itself deletes a VM a crashed run
left once its lifetime has passed. No Orbit command deletes images, and a new Orbit version,
base disk or Task build makes new ones, so delete the ones you no longer need; a later run
makes again any it needs. The `orbit-run-image` label tells an image's kind:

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
| `the IAP tunnel ... did not open`, with `4003` | nothing answered on guestd's port while the VM booted: the VM did not boot, or guestd did not start in it |
| `the IAP tunnel ... did not open`, with `4047` | IAP never found the VM: it is gone, or in another project |
| `offers no ... mode; it offers` | the Run's `desktop_resolution` is larger than the VM's display offers; choose one it lists |
| `pinned for kernel` | the Linux Task's base runs a kernel for which Orbit has no NVIDIA driver |
