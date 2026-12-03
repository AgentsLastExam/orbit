# Sandbox images

This directory separates Task foundations from the tools that build and run them.

```text
base/
├── container-ubuntu22/  Ubuntu desktop container base
├── vm-ubuntu24/         Ubuntu root filesystem of the Linux VM base disk, and its build
└── vm-windows10/        Windows seed preparation recipe
builders/
└── vm-materializer/     VM builder: makes the Linux base disk; frames and trims VM disks
runtimes/
├── qemu-runner/         container that runs a prepared qcow2 with QEMU/KVM
├── firecracker-runner/  container that runs a container Task as a Firecracker microVM
├── kubernetes-worker/   the Pod in which a Kubernetes Job runs an episode's Sandboxes
├── rdp-client/          the Host's FreeRDP client of a Windows Station's Lanes
└── gvisor/              runsc from Orbit's gVisor fork, a container runtime for Docker
framework/
├── multinode-ssh/       static OpenSSH for the nodes of a Sandbox of several
└── station-x11/         Xvfb, a window manager and a session bus for a Linux Station
```

Task repositories extend or reference only entries under `base/`. A VM Task names a VM
base disk as its `[environment].image` and builds its own layer on it with
`environment/build.sh` (`build.ps1` on Windows); the QEMU runner boots the result. The
Firecracker runner boots a container Task's prepared image as a microVM instead. The gVisor
image only carries files, which an operator installs on the Host
([`runtimes/gvisor/`](runtimes/gvisor/README.md#install-on-a-host)). macOS Tasks name a Tart
image of their own, run by the Orchard that `scripts/setup_macos.py` sets up. The image
contract and identity rules are in
[`../docs/specs/sandbox-image.md`](../docs/specs/sandbox-image.md).

Every image but the gVisor runtime, which
[its README](runtimes/gvisor/README.md#the-image) covers, is published once per version and
never overwritten. The builder, the runners and `framework/` run the engine's own logic, so
they share the engine's version (`packages/orbit-run/pyproject.toml`). A base carries no
part of the framework and has its own version: the Linux bases' in `BASES` in
`packages/orbit-run/src/orbit/run/__init__.py`, the Windows base's in its README. Raise a
base's version to publish it changed.

```bash
just images                                    # pull published images, build the rest
images/build.sh orbit-qemu-runner              # one image
```

The Linux VM base is the exception: a published one is not pulled, since Orbit downloads it
when a Task first names it, and an unpublished one is built into Orbit's cache, where a Task
names it by path.

`.github/workflows/images.yml` publishes each version once, and the gVisor runtime as its
build id changes; run manually with `promote_repository`, `promote_source` and
`promote_version`, it gives an already-published image a version without rebuilding it. It
pushes with this repository's workflow token, so each GHCR package must grant
`AgentsLastExam/orbit` write access (package settings, Manage Actions access); otherwise
pushes fail with `permission_denied: write_package`. VM base disks are published with
`orbit vm-image push`:

```bash
images/base/vm-ubuntu24/build.sh disk.qcow2
uv run orbit vm-image push disk.qcow2 ghcr.io/agentslastexam/vm-ubuntu24-base:VERSION
```

The Windows base's disk is not in the repository, so it is published from a Host that has
it ([`base/vm-windows10/`](base/vm-windows10/README.md)). Do not add Task content or
Provider credentials here.
