# Container and VM sandbox image specification

Normative for standard container and VM Tasks. Every solver and dedicated verifier runs
in a container or a VM. A Linux container builds `environment/Dockerfile`; a VM builds
`environment/build.sh` (`build.ps1` on Windows) on the VM image `[environment].image` names;
an image named alone is used directly ([Source selection](#source-selection-and-identity)).
How a Task author writes each is in [Task authoring](task-authoring.md#environment).

## What a Linux image needs

A Linux Task may build from a glibc image for its execution architecture. Linux VMs use
x86-64; Linux containers default to x86-64 and can target a configured arm64 batch site.
The image needs:

- the agent account the Task names with `[agent].user`, with a home; a VM build's base must
  have it already, since Orbit installs the framework for it before the build runs;
- for a container, a long-lived command that Orbit does not replace;
- for a VM, a qcow2 disk of a bootable systemd system (the VM base is one);
- for GUI work, a running desktop session, such as an X server with a window manager,
  that starts at the [desktop resolution](#desktop-resolution) it is given.

Everything Orbit itself needs it adds when it prepares the image, as one more layer on top
of the Task's own build or the image it names (the framework layer, listed in
`orbit.run.framework`):

- guestd, the guest service every sandbox operation goes through, under root-only
  `/opt/orbit`, so every sandbox speaks the protocol of the engine driving it;
- the framework's own Python at a pinned version (`/opt/orbit-python`;
  `C:\ProgramData\Orbit\python` on Windows), which guestd runs isolated, so neither the
  image's Python and `PYTHON*` variables nor the agent's files change it. Every account may
  run it, so the agent's desktop tool and Harness helpers need no Python of the image's; the
  agent's PATH never includes it;
- Cua Driver at a pinned version for screen capture, pointer queries and ordinary
  desktop actions, with usage reports off. A guest worker handles held keys, mouse
  buttons and motion with a pressed button using X11 XTest on Linux, SendInput on
  Windows or CoreGraphics on macOS. Each guestd connection or desktop MCP process
  owns its holds and releases them on disconnect. The guest needs a desktop session
  with permission to post input. Unavailable input fails explicitly.
- sudo, installed with the image's package manager when the image lacks it, so any
  sandbox can be granted elevation; an image with neither serves only a Task that asks for
  none, and the grant itself is never part of the image ([Permissions](#permissions));
- a check that the agent account exists, and a marker recording which framework the image
  carries;
- for a Linux or Windows VM, the boot-time service that starts guestd, and for a Task
  whose Sandbox spans several nodes, a static OpenSSH at `/opt/orbit-ssh`, so no image
  needs one of its own.

Harness programs are not part of the image either: each run installs the selected one,
with the Node.js a JavaScript one runs on; what else a Harness needs from the image, its
README names ([Autonomous Harness](autonomous-harness.md#shipped-integrations)).

A Linux or Windows VM disk gets the same pieces, installed offline into a layer on the disk
so that nothing on the disk runs on the Host; a disk that already carries this framework is
used as it is. An image or disk handed straight to a Provider rather than prepared from a
Task gets the same layer from the Provider, so every sandbox runs the guestd of the engine
driving it however it was made.

There are no image labels to declare. Whether a sandbox has a desktop is read from the
image's own configuration before anything starts: a VM has one when its systemd enables a
display manager (`display-manager.service`), and a container has one when its image sets
`DISPLAY` or `WAYLAND_DISPLAY`, which is how a desktop image tells its processes where to
draw. An image that ships X only as a tool, such as Xvfb for a headless browser, sets
neither and is headless; a desktop base can be made headless with `ENV DISPLAY=`. A
sandbox whose desktop never becomes ready fails.

## What a Windows image needs

A Windows Task's image is a Windows VM disk, used directly or as the base its
`environment/build.ps1` builds on. Orbit's Windows base signs its agent account in to a
desktop automatically, with UAC on, and carries none of the framework; the Python it
installs for all users is for Tasks and agents. Orbit installs the framework offline into
the disk, or the build VM's disk before it boots, so a build talks to the same guestd as
every later sandbox. A boot service starts guestd and Cua Driver in the agent's session with
the account's elevated token, so Cua Driver can reach elevated windows.

Before writing anything, Orbit checks that the disk has the agent account, signs exactly
that account in, keeps UAC on and was shut down completely, not left hibernated by Fast
Startup, each failing with the one thing it lacks. How the install works is in
[Providers](../../packages/orbit-run/src/orbit/run/providers/qemu/README.md#qemu).

## What a macOS image needs

A macOS Task may use any Tart image that signs the Task's account in to its desktop
automatically. Orbit adds the framework as it does to a Linux or Windows disk, offline into
a copy of the image, once per image, framework and account, with a Python of its own, since
a stock macOS has none recent enough, and Cua Driver with the privacy grants macOS
otherwise takes only through its settings. The copy is booted once, so macOS finishes the
account's first login, whose one-time notices would otherwise appear in every sandbox. What
else the image must allow is in the
[Orchard Provider](../../packages/orbit-run/src/orbit/run/providers/orchard/README.md#orchard).

## Desktop resolution

The Run's `desktop_resolution` (`WIDTHxHEIGHT` from 1024x480 to 3200x1800, 1024x768 unless
set) is the size of every Sandbox's desktop in logical pixels, which are points on macOS, so
one value fits as much of a window on every system. It is never part of a prepared image, so
one prepared image serves every resolution: each Provider applies it as a Sandbox starts,
refuses a desktop that reports another size, and records it with the allocation in the
RunLock. A container's desktop is its image's own X server, so the image must start it at
the size `VNC_RESOLUTION` names, a variable VNC desktop images share that asks for no VNC.
How each Provider sets it is in
[Providers](../../packages/orbit-run/src/orbit/run/providers/README.md#desktop-resolution).

## Orbit base images

- `container-ubuntu22-base`: an Ubuntu 22.04 GNOME desktop container with the `user`
  account.
- `vm-ubuntu24-base`: a published VM disk of Ubuntu 24.04 with systemd, GNOME/GDM and the
  `user` account. It has no firewall of its own: network policy is enforced outside the
  guest ([Security](security.md#1-a-sandbox-has-only-declared-ways-out)).
- The Windows 10 base: a signed-in desktop, system Python, WinGet, Chocolatey and the
  runtimes autonomous agents need.

No base carries guestd, Cua Driver or the framework's Python, and none contains domain
stacks, benchmark data or Task-specific tools: a Task adds its dependencies in its own
`environment/`, never as a domain base in Orbit. Changing a base changes every Task built
on it and requires the image contract tests. Where each image's sources live is in
[`images/`](../../images/README.md).

A GUI image, a base or a Task's, is qualified by a real visual agent completing a task whose
decisive input exists only on screen, with its trajectory, screenshots, actions, artifact
and reward inspected; a Windows base also by autonomous agents installing, running and
reaching the Gateway. An oracle-only run checks plumbing, not agent readiness.

## Versions

Every Orbit image is published once per version and never overwritten, and no `latest` tag
is published, since a tag that every change overwrote would change every checkout's next
build behind its back. The gVisor runtime is the one exception while Orbit is in
development: a build id tells its builds apart, and each engine refuses another build than
the one it names ([gVisor](../../images/runtimes/gvisor/README.md#the-image)).

The VM builder, the runners and the framework's own images run the engine's logic, so they
are published under the engine's version, and an engine runs exactly those of its own
version. A base carries no part of the framework, so it has its own version, raised when
the base itself changes, and any engine runs any version of it.

A Task may build from any image. Task repositories maintained with Orbit name an exact
version of an Orbit base, such as `container-ubuntu22-base:0.1.3`, so a Task keeps building
from the same base until its author moves it; `orbit new-task` writes the base's current
version.

## Task image

A container image builds `environment/Dockerfile` with `environment/`, less `setup/` and
[read-only runtime inputs](task-assets.md#runtime-inputs), as its sole ordinary build
context. A Task never inherits another Task's final image, so no
contract runs across Tasks; Docker's layer cache handles repeated installation. `COPY .`
cannot expose `setup/`, `tests/`, `solution/` or `calibration/`: the last three are outside
the context. Orbit excludes setup and mounted inputs after the Task's own `.dockerignore`
rules so that it cannot bring them back.

Software assets are deployed while the image is built and saved into it; runtime never
downloads them. For assets an image script downloads, Orbit hashes the authored reference,
not the unseen remote bytes, so the script must pin and verify the expected digest.

### Build secrets

A Task can request a named secret for a Dockerfile. The Host preparing that image must
authorize the ID and supply its value, including on a cache hit. Orbit gives the builder
access for that Dockerfile alone. Only `RUN` instructions mounting the secret receive it.
Secret IDs affect image reuse. Values stay out of Orbit's records and cache keys, so
rotating a token does not force a download or recheck upstream access.

The supported ID is `hf_token` for
[gated Hugging Face downloads](../guides/development.md#gated-models).

## Source selection and identity

Before any solver model call, Orbit prepares the Task's image; failure is terminal. The Task
folder decides how:

- `environment/Dockerfile` builds a Linux container. When a prebuilt container is also
  named, it takes precedence for reproducible image reuse. The Run setting
  `force_build = true` selects available Dockerfiles instead, retaining build caches.
  A pull failure never switches sources. A prebuilt container accepts no build secrets.
  A VM path cannot accompany a Dockerfile. Windows and macOS reject Dockerfiles.
- A build script, `environment/build.sh` on Linux and macOS or `environment/build.ps1` on
  Windows, builds a VM on the VM image `[environment].image` names, which it requires.
- `[environment].image` alone is used directly, resolved by the Provider selected for it.

The Task folder decides every image's kind as the Task loads: Windows and macOS images are
VMs and a Linux absolute path is a VM disk. Imported Harbor images must be containers.
Only a native Linux image named alone by a registry
reference may be either, and its manifest decides: an OCI manifest whose `artifactType` is
`application/vnd.orbit.vm-disk.v1` is an Orbit VM disk, a container image's manifest or
index is a container, and anything else is refused. The Run reads each such manifest once,
with the Host's Docker credentials, before it selects a Provider, since selection, placement
and the record all depend on the kind; [Fleet](fleet.md) Nodes receive the kind decided. An
image only the local Docker daemon holds cannot be named: nothing could pin it and no other
Host could run it.

On Linux and Windows, `[environment].image` may also be an absolute Host path to a
standalone qcow2, which is checked and SHA-256 hashed at preparation; a macOS image is
always a Tart OCI reference. A disk with backing or external data files is rejected, since
Orbit knows a layer's parent only for the layers it makes, and the operator must keep a
local disk unchanged while it is in use. Any other Linux or Windows VM image is a disk
published to an OCI registry with `orbit vm-image push`, identified by its manifest digest
and stored as separately compressed chunks, since a whole disk in one layer approaches
registries' limits; every chunk is checked against its digest before the disk is used
([Registry disks](../../packages/orbit-run/src/orbit/run/providers/qemu/README.md#registry-disks)).

A Provider may keep a prepared VM disk as a chain of layers, each holding only what changed
on the one below, so a Host stores a base once under all the Tasks built on it. A layer's
identity is the hash of its parent's identity and the SHA-256 of its own bytes, as an OCI
ChainID is, so the top layer's identity covers the whole disk without hashing it whole; a
chain in which a layer sits on another parent than the one it recorded is refused.

The image source digest covers the build context except its asset root
([Task assets](task-assets.md)) and `setup/`, so a setup change never rebuilds the image.
An unchanged context, with unchanged assets and framework, reuses its prepared image
without a rebuild, so a base tag that moves is not followed: name exact base versions. A
build is recorded by the immutable digest it produced, never by a tag a concurrent build
could overwrite. RunLock schema 3 records declaration, preparation, Provider and the exact
observed identity; it never invents a whole-disk content digest.

## VM preparation

A Linux or Windows Task image is built in a temporary VM whose disk is a framed layer on the
resolved base. Orbit stages `environment/`, less `setup/`, runs `build.sh` or `build.ps1`
there under the framework's identity with network access, within `build_timeout_sec` (one
hour by default), then removes the build materials, shuts the VM down and keeps its disk as
the Task's layer on the base. Linux and Windows share this one path, its cache and its
layers, and a Task never assembles boot or a disk itself; reuse covers the whole build,
keyed by base, framework, builder and every file staged. A Provider that keeps no layers
keeps the build VM's whole disk instead
([GCE images](../../packages/orbit-run/src/orbit/run/providers/gce/README.md#gce-images)). A
macOS Task image builds the same way on the local Orchard and is kept as a local Tart image
on the Mac.

An episode boots a fresh Sandbox of its image, or of the snapshot it continues; only a
continuation of a kept solver runs in a Sandbox that already ran. Orbit keeps no ready
snapshot or warm pool. A guest reports its OS,
agent account, home and whether it has a desktop, and a Task whose `os` disagrees with its
image is rejected. Tasks may install ordinary OS packages and services, Docker included;
VM boot machinery stays engine-owned.

## Verifier images

Shared verification uses the solver image, and a snapshot verifier boots from a snapshot of
the solver, so it has the solver's image too. Separate verification uses one of:

1. `[verifier.environment].image`, used directly and resolved through the verifier's
   Provider; its kind follows the [solver's rules](#source-selection-and-identity);
2. on Linux, a container built from `tests/Dockerfile` with `tests/` as context, which
   requires separate verification and fails a Windows or macOS Task;
3. otherwise the very image the solver runs, checked by the verifier's Provider when that
   is not the solver's, so the two never resolve a tag apart. Where either Provider
   prepares its own images, such as the Fleet or GCE, the verifier's prepares it again from
   the solver's declaration: a named image at the digest the solver's resolved to, except
   after a Fleet solver, whose Node resolves a tag only as it provisions, and a built image
   by building it again. Either way the verifier can get another image than the solver's.

The solver's image precedence and `force_build` apply here too.
A named image is resolved to an immutable identity before a Sandbox runs it. A
separate verifier of [validation rounds](task-authoring.md#validation) has its image by the
same rules, from `[verifier.validation.environment].image` or `validation/Dockerfile`, or
else the one it inherits: a separate verifier's of `tests/`, else the solver's. Any
verifier image must satisfy the same guest contract and let Orbit stage `orbit_verify`.

## Runtime behavior

Each Sandbox keeps a guest connection for file discovery and reads apart from its command
connection, one per node of a multi-node Sandbox, so a long-running command never blocks
log collection; a Provider closes them on startup failure, retention, destruction and image
save. Every TCP guest connection presents
the Sandbox's token
([Security](security.md#4-the-agent-cannot-change-what-it-is-measured-under)).

`Sandbox.list_files`, `read_file` and `file_digest` never pass through a symbolic link or
Windows reparse point anywhere on their path, and a listing skips those below it: the agent
may replace any directory below its home with a link, and one could point at a file only
the framework may read.

Retained handles are always provider-qualified, such as `docker:<id>` or `fleet:<sandbox>`;
an unqualified handle is rejected. Listing, destroying and attaching are Provider
operations, routed by the Provider a handle or RunLock names, so a new backend needs no CLI
change; `orbit sandbox` reaches the Fleet at `$ORBIT_FLEET_URL`. Each Provider's handles,
transport and observed image identity are in the
[Providers README](../../packages/orbit-run/src/orbit/run/providers/README.md).

## GPUs

GPU workload libraries such as CUDA, PyTorch and simulators, and the Vulkan ICD and GLVND
EGL vendor files a renderer loads, remain the Task image's responsibility, since not every
injection path mounts those files. Tasks request a count and the models they accept
([GPUs](task-authoring.md#gpus)). Provider configuration may narrow the devices a Provider
leases but never widens the models a Task accepts, and Orbit records the actual UUIDs and
models.

On every Provider a GPU sandbox gets a whole NVIDIA driver, the Host's where it has one, as
far as the driver has each part (CUDA, Vulkan, EGL, the video codecs), registered with the
sandbox's linker, so a Task finds the same driver whichever backend runs it. The Provider,
not the image, decides which Host driver files enter the sandbox, because an image would
otherwise choose what of the Host reaches it. A Provider whose VMs have no Host driver
installs NVIDIA's into the image a GPU Sandbox boots
([GPU driver capabilities](../../packages/orbit-run/src/orbit/run/providers/README.md#gpu-driver-capabilities)).

### GPU memory

A Sandbox takes its GPUs whole by default. Sharing requires both an operator opt-in and
a Task that names `gpu_memory_mb`. Device memory accounting can miss managed memory,
so sharing risks interference with another episode's score. A capability profile says how a leaf
holds such a Sandbox, shared under a limit, shared and watched, or whole, and each GPU
model's memory where the leaf knows it, so selection never chooses a leaf whose admission
could not serve the need. A leaf that shares a GPU:

- admits a Sandbox to it only while no Sandbox holds it whole and its headroom, the memory
  free there less what the sharing Sandboxes reserved and do not use yet, leaves the need
  and a margin for other tenants' growth, deciding under one lock so two never take the
  same memory;
- holds the Sandbox to its share with a limit where its runtime has one, under which an
  allocation past it fails as on a full GPU. Where none does, it watches what the Sandbox
  uses and kills its largest process past the share, as the OOM killer would: memory past a
  share is memory another Sandbox was admitted with, and going past it is the Sandbox's own
  doing, so the episode goes on. Where a limit's accounting fails, which is Orbit's
  failure, the episode ends in an environment error;
- records in the RunLock what it reserved on each GPU, how the Sandbox is held to it, and
  each GPU's total and free memory at admission.

How each leaf does it is in
[Providers](../../packages/orbit-run/src/orbit/run/providers/README.md#gpu-memory).

## Permissions

Setup and artifact collection and restoration use the framework's elevated identity, root
on Linux and macOS and Administrator on Windows, and so does verification unless the Task
names a `[verifier].user`, whatever the agent's `[agent].sudo`. Solver and oracle use the
image's agent account.

Directory uploads ignore Host permissions: POSIX files get `0644` and directories `0755`,
owned by the selected framework or agent identity, and Windows ACLs are reset to the same
effect. Task entry scripts run through their interpreter, so they need no executable bit.
Every Provider streams a tree through guestd's `put_tree`, which applies these rules as it
writes, so they have one implementation. A link or hard link already at a destination is
replaced, never written through, because the writer is root. A write for the agent's
identity gives the agent each directory it creates, so nothing the framework makes in the
agent's home belongs to root. Orbit does not pre-create artifacts or repair their
ownership; image, setup and agent code own them.

Elevation is never part of an image. The Provider sets it as every sandbox the agent works
in starts, before Task code runs, so one prepared image serves a Task with and without
`[agent].sudo`, its solver and verifier alike, and a Sandbox booted from a snapshot gets
what its own request asks for. On Linux and macOS the root guestd grants the agent's account
elevation, or revokes every way up through sudo and the administrator groups
([Providers](../../packages/orbit-run/src/orbit/run/providers/README.md#agent-elevation-on-linux-and-macos)).
On Windows guestd runs elevated in the agent's session and launches agent commands with the
desktop's limited token, unless the Host grants elevation for that boot through a value of
the VM's platform that nothing in the guest can change; UAC and a limited session are
required. Nothing keeps a root account from elevating, so a root agent's `[agent].sudo` is
true unless written, and a Task writing it false fails to load. Grants, and their absence,
are verified and recorded: a sandbox is refused when its guest service lacks the framework's
privilege, when a requested grant does not work, or when an agent that did not request one
can still elevate.

## Provider selection

A Task states what its Sandboxes need and never names a Provider or runtime, so it runs
unchanged wherever a Provider serves it. A Provider is one of two classes. A
[leaf](lexicon.md) starts and drives the Sandbox itself, locally or in an allocation, and
declares each real combination it can start as a [capability profile](lexicon.md)
(`orbit.core.capability.CapabilityProfile`). A scheduler places Sandboxes on machines it
manages and offers what the leaves there do: the Fleet those its registered Nodes lend,
Daytona the one of its own Sandboxes. Which leaves a scheduler uses, and in which order, is
its own configuration, never a Run's.

A Sandbox needs its image's kind, operating system and architecture, its network mode, its
resources (CPUs, memory, writable storage, GPUs with the models it accepts and the memory it
needs on each, container features, [nodes](task-authoring.md#nodes)), the snapshots it saves
or boots from, and its volume artifacts. A solver that serves a shared verifier needs the
least open of the two networks, since it applies both. One rule
(`orbit.core.capability.unmet`) compares needs with a profile, naming each need it misses,
wherever a Provider or Node is chosen: in a Run's selection, in every leaf's `create` and in
the Fleet's placement, so a Sandbox is accepted or refused the same way wherever it is asked
for. A leaf's own rules beyond its profiles
([Providers](../../packages/orbit-run/src/orbit/run/providers/README.md#provider-ids-and-profiles))
are asked at selection too, so a request that `create` would refuse is refused before the
Run starts.

The Run's `sandbox.providers` defaults to `podman:gvisor`, `qemu` and `orchard`.
This gives local Linux containers a user-space kernel under an ordinary account.
An unavailable default does not silently fall back to a shared-kernel container.

The Run's `sandbox.providers` lists provider ids in order of preference. Each Sandbox, a
solver and a separate verifier by its own needs, goes to the first Provider with a profile
that serves it and no rule of its own against it. A snapshot verifier and its solver go
together to the first with one profile that serves both, since only the leaf that saved a
snapshot boots from it. The choice is by capability alone, never by load, so one
configuration always chooses the same way. Every Task is selected once its image kinds are
decided and before any image is prepared or Sandbox started; a Run with a Sandbox that no
listed Provider serves is refused whole, naming each such Task and role and why each
Provider does not serve it.

Standalone image preparation on a cluster checks the image target and uses the
builder's resources. Episode placement is checked when a Run selects its Sandboxes,
so one cluster can prepare images for another with different runtime capacity.

Each [validation round](episode-protocol.md#validation-rounds) saves the solver and boots
the next turn's solver from the snapshot on the same leaf, so a solver plans its saves in a
row: one for each round still to come, or calibration's validation check, and one at its
end when it is kept as a snapshot or saved for a snapshot verifier. Selection chooses only
a leaf whose profile saves that many in a row (`max_saves`). Under shared verification a
solver with rounds also carries the needs of its rounds' verifiers. Volumes ask nothing of
selection: a verifier views the solver's volumes where its leaf serves that, and copies
them otherwise.


Before any episode starts, the Run has each selected leaf run its preflight with the needs
of its Sandboxes, and for each set of container features they ask for, starts one throwaway
Sandbox and probes each feature in it as root; one the leaf lacks refuses the Run. A profile
says what a leaf gives, but only the Host shows that it gives it here, where a kernel
setting or a missing device can take a feature away. A cluster's Sandboxes start only in its
episodes' jobs, which check them there, and a scheduler's leaves run on machines the Run
does not reach, so the Run probes neither.

A prepared image belongs to the Provider selected for it, so an image is prepared once for
each Provider that runs it. A kept or snapshotted Sandbox is reached only through the
Provider that kept it, so a continuation is refused unless the Run selects that Provider
for it. The RunLock records, for each Sandbox, the Provider selected and the leaf that
started it ([Security](security.md#7-a-result-carries-what-produced-it)).

## Provider contract

A Provider turns a SandboxRequest into a running Sandbox that holds the guarantees below,
or rejects the request before any Task code runs; it never degrades one silently. It owns
isolation (resources, network, identity, enforced where the agent cannot reach), the
channels (Host to guestd, sandbox to Gateway), the lifecycle (create, destroy, retain,
snapshot, attach) and truthful observation. It does not own phase timing (the episode
protocol), command and file semantics (guestd), credentials (the Gateway) or image and
Task content (the engine).

- **Profiles.** It declares its capability profiles and refuses, before creating anything,
  a request they or its own rules do not serve, by the check the Run's selection made.
- **Framework.** Every Sandbox runs the framework of the engine driving it, whatever image
  or disk it was handed.
- **Identity.** Agent work runs as `[agent].user`, framework work as root or Administrator,
  and the agent elevates exactly when `[agent].sudo` asks, whatever image or snapshot it
  starts from.
- **Files.** Uploads land with the fixed modes and owner of their identity; a Host file
  arrives whole, streamed, so the Host's memory does not grow with its size; reads,
  listings and digests proceed while a command runs and never pass through a link; replies
  of any size arrive whatever Python variables the image sets.
- **Network.** After `open_egress` a Sandbox has the network; after `close_egress` it
  reaches its Gateway, and under `allowlist` or `blocklist` the hosts its egress session
  admits, and nothing else; an `open` request is never sealed. Every Sandbox reaches its
  Gateway at the same fixed port, so a reattached one reaches a later run's Gateway at the
  address its agent's native session kept.
- **Observation.** Resources and container features are applied or rejected, and the
  RunLock records the observed image and allocation, with the Provider selected and the
  leaf whose profile served it.
- **Memory.** A process past the Task's memory is ended alone where the kernel can, and the
  Sandbox goes on; a Sandbox or guest service lost after an OOM kill in it raises
  `MemoryExhaustedError` with what showed it, and a loss nothing records is a lost guest
  ([Memory](../../packages/orbit-run/src/orbit/run/providers/README.md#memory)). A leaf that
  can set no limit for an ordinary account, as rootless Podman without a cgroup of its own,
  records `memory_limited = false` in the allocation rather than claim one.
- **Storage.** Each node has `storage_mb` for its current writable state over the image.
  Restoring a snapshot charges that state once and fails if it cannot fit. The copy is
  private so that deleting or replacing its files can release space without changing the
  snapshot. A write past the limit fails as on a full disk
  ([Writable storage](../../packages/orbit-run/src/orbit/run/providers/README.md#writable-storage)).
- **Lifecycle.** Destroy is idempotent. Retained Sandboxes and snapshots are listed and
  destroyed through their Provider, a snapshot never under a Sandbox booted from it. Any
  number of Sandboxes boot from a snapshot, each with its own request's role and resources;
  a Provider without snapshots refuses them before provisioning. A Provider that can names
  each Sandbox by a `handle` by which another process on the machine reattaches or discards
  it
  ([Reattaching](../../packages/orbit-run/src/orbit/run/providers/README.md#reattaching-by-handle)).
- **Deadlines.** A Provider that holds a Sandbox only until a set time declares the longest
  it holds one (`max_duration_sec`), gives each its `deadline`, starts one whose request
  names a `duration_sec` only where it lasts that long, and explains one its scheduler ended
  with `AllocationEndedError` ([Moves](episode-protocol.md#moves)).
- **Nodes.** A Sandbox of several nodes is one Sandbox: its commands and files are node
  0's; every node gets its image, account, resources and network policy; the nodes reach
  one another, and nothing else, on a network of their own; `ssh` reaches every node from
  every node, for root and the agent alone; `/shared` is one directory every node sees; and
  a snapshot keeps every node's disk and `/shared`.
- **Desktop.** A declared desktop can be captured and driven, at the Run's resolution,
  which the RunLock records.
- **Platform services.** No platform service inside the Sandbox gives the agent more than
  its account.

`open_egress` and `close_egress` are abstract: a default that did nothing would let a new
backend run the agent, or a verifier, with the network while its RunLock said `block`. A
backend that cannot change policy at runtime raises there, and one that cannot apply a
policy leaves its mode out of its profiles. A Provider is complete when it passes
`orbit.core.testkit.ProviderConformance`, which every Provider's suite in
`tests/conformance/` runs; deadlines and nodes are tested by
`tests/integration/test_slurm_segments.py` and `tests/integration/test_slurm_nodes.py`. An
escape the suite cannot observe, such as a platform's own in-sandbox service, is that
Provider's to close and to check in `create`.
