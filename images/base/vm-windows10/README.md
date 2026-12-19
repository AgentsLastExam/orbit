# Windows 10 base image

Orbit's Windows base is a qcow2 derived from a Windows 10 image on Google Compute Engine: a
cold-boot seed, not an ISO build. Orbit publishes it as a public image at
`ghcr.io/agentslastexam/vm-windows10-base`. The repository keeps the recipe that turns the
seed into the base, not the disk, so a new version is published from a Host that has the
disk. What a Windows image gives a Task, and what Orbit adds to it, is in the
[image contract](../../../docs/specs/sandbox-image.md#what-a-windows-image-needs).

## What the base provides

- The agent account `user`, signed in automatically by Winlogon (`AutoAdminLogon` and
  `DefaultUserName`, which the seed must have) with UAC on; Orbit checks both before it
  installs anything.
- Python 3.12 for all users, and pinned WinGet, Chocolatey, Node.js with npm, and Git Bash,
  for Tasks and agents. CLI Harnesses launch through Git Bash and run on the framework's own
  Python, not the base's
  ([Autonomous Harness](../../../docs/specs/autonomous-harness.md#shipped-integrations)).
- en-US and UTC; no update, rollback, recovery, Reserved Storage, sleep, hibernation, Fast
  Startup, automatic maintenance or background prompts; a page file zeroed at every
  shutdown, so no image saved from the base stores its contents.
- No part of Orbit's framework, no GCP or VMware integration, and none of the seed user's
  credentials, history or caches.

## Prepare the seed

1. Export the GCP image as qcow2 and boot a disposable overlay with QEMU.
2. Make this directory visible to the guest.
3. From an elevated PowerShell session as the agent account, copy it into a local staging
   directory and run:

```powershell
.\prepare.ps1 -AgentUser user
```

Re-running `prepare.ps1` updates an existing seed; after a reboot, `tools.ps1 -CheckOnly`
checks the package managers, Python, Node.js with npm, and Git Bash. Shut the guest down
completely before exporting the disk: Orbit edits it offline and cannot write to one left
hibernated.

## Finish and publish

On the Host, `compact.sh` finishes the disk offline in Orbit's VM builder (`finalize.py`),
since Windows holds these parts while it runs: it turns off Defender, which Tamper
Protection keeps on, deletes the page file and the recovery partition a cloud image keeps
after C:, shrinks C: so that a Sandbox's disk can extend it, and zeroes free space. It then
rewrites the disk uncompressed and without the zeroed clusters: the registry carries it
compressed in chunks, and a Host builds Task layers on the disk it pulled, where compressed
clusters would slow every read.

```bash
uv run images/base/vm-windows10/compact.sh input.qcow2 output.qcow2
```

Qualify the disk with a real visual agent, as the image contract requires of a GUI base,
then publish it under a new version after `docker login ghcr.io`; `orbit vm-image push`
refuses a version that exists. How a disk travels is in
[Registry disks](../../../packages/orbit-run/src/orbit/run/providers/qemu/README.md#registry-disks).

```bash
uv run orbit vm-image push output.qcow2 ghcr.io/agentslastexam/vm-windows10-base:<version>
uv run orbit vm-image pull ghcr.io/agentslastexam/vm-windows10-base:0.1.5 base.qcow2
```

Task-specific software belongs in the Task's `environment/build.ps1`.
