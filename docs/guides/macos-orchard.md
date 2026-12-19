# macOS Tasks

macOS Tasks run in macOS VMs on the Mac that runs Orbit, through a local Orchard
controller and Tart worker. A Task with `os = "macos"` goes there with no run settings. How
the Provider frames images, seals networks and cleans up is in
[Providers](../../packages/orbit-run/src/orbit/run/providers/orchard/README.md#orchard).

## Start the local Orchard

On Apple Silicon, run the setup script from the Orbit checkout and leave it running, then
check it from another shell:

```bash
uv run scripts/setup_macos.py
uv run scripts/setup_macos.py --check
```

Setup pins Orchard **0.58.0**, Tart **2.41.1** and Softnet **0.25.0**, verifies their
checksums and runs a private controller and worker, whose state, credentials and images live
in `~/.local/share/orbit/macos`; existing services and system trust settings are unchanged.
`--orchard-path` and `--tart-path` reuse installed binaries of those versions. A setup with
new pins stops the services of the earlier ones, and refuses while those hold VMs.

Setup stays in the foreground as the worker's parent: macOS's Local Network privacy lets a
program started from a Terminal or SSH login reach the VMs only while it descends from that
login, and a worker left behind fails every VM with `no route to host`. Ctrl-C or closing
the login stops the worker; run setup again to restart it, also after a reboot.

sudo asks for the account's password to install Orbit's macOS framer, which frames images
offline as root, and again whenever the framer changes; Orbit refuses to frame with an
outdated copy. On macOS 26 or later setup also installs Softnet, the packet filter that
seals the VMs of `no-network`, `allowlist` and `blocklist` Tasks; `--check` says whether the
worker has it. Without it, as before macOS 26, only `public` Tasks run. Softnet sets the
DHCP lease time of every VM network on the Mac, Internet Sharing's included, to 10 minutes,
and that setting stays after cleanup
([Restricted networking](../../packages/orbit-run/src/orbit/run/providers/orchard/README.md#restricted-networking)).

## Choose an image

Name any Tart OCI image in `task.toml` as `[environment].image`, by SHA-256 digest or by a
tag that does not move (`orbit lint` warns about `latest`):

```toml
schema_version = "0.2"
artifacts = ["/Users/admin/output"]

[task]
name = "acme/macos-example"

[environment]
os = "macos"
image = "ghcr.io/cirruslabs/macos-tahoe-base@sha256:4aaa751fa7538902d73c767f27a066fc87e83f183069da4e4b5022863abd4c77"
cpus = 2
memory_mb = 4096

[agent]
user = "admin"
network_mode = "no-network"
sudo = true
```

Resolving a tag needs the Docker CLI with Buildx, but no Docker daemon; `docker login` gives
it a private registry. A digest needs neither, and Tart pulls the image itself.

The first time a VM runs an image for an account, Orbit frames it on this Mac: it installs
guestd, its own Python and Cua Driver, with the Screen Recording and Accessibility grants
macOS otherwise takes only through System Settings, into a clone of the image, boots the
clone once so macOS finishes the account's first login, and keeps the result as the local
image every later VM clones. Framing takes a few minutes and happens again only for a new
image, account or framework.

The image needs:

- an `admin` account with the password `admin`, which Orchard logs in to every VM as;
  Cirrus Labs' Tart images have it;
- automatic login of the Task's account, with a home and its first login done, so that no
  Setup Assistant appears;
- FileVault off, so that its disk can be framed;
- its APFS container last on its disk, as in Tart's images, so that a VM's disk can grow
  into it;
- the applications and licenses the Task uses, with no model credentials, or an
  `environment/build.sh` that installs them on the image
  ([Task authoring](../specs/task-authoring.md#environment)).

Orbit keeps passwordless sudo for `admin` for itself, so a Task that runs as `admin` must
declare `[agent].sudo = true`. A Task without sudo runs as another account, which
`build.sh` can create: add it with `sysadminctl` and its home at `$ORBIT_HOME`, set
`autoLoginUser` in `/Library/Preferences/com.apple.loginwindow` and its password in
`/etc/kcpassword`, and mark its Setup Assistant panes seen.
`tests/fixtures/tasks/macos-unprivileged` does this, and
`tests/fixtures/tasks/macos-desktop-smoke` drives the desktop.

macOS keeps its swap on the VM's disk, so memory the agent's processes swap out takes from
the Task's `storage_mb`
([Memory](../../packages/orbit-run/src/orbit/run/providers/README.md#memory)).

Every `network_mode` is supported; the sealed ones need Softnet and reach IPv4 addresses
only. Use the [standard Task layout](../specs/task-authoring.md) with `.sh` stage entries.
Every shipped Harness runs on macOS without Node.js or npm in the image; Hermes and
OpenHands CLI need Git in it.

## Run and check

```bash
uv run orbit lint /absolute/path/to/task
uv run orbit prepare /absolute/path/to/task
uv run orbit run /absolute/path/to/task --agent oracle
```

`prepare` resolves tags and runs `environment/build.sh`; the oracle run frames the image if
needed and exercises setup, output collection and verification in a VM.

The Orchard suites run on a Mac whose setup keeps running; the first builds
`macos-unprivileged` there once, and the second runs the CLI Harness installs in macOS VMs:

```bash
ORBIT_TEST_ORCHARD=1 uv run pytest tests/conformance/test_provider_orchard.py
ORBIT_TEST_CLI_OS=macos just test-harnesses
```

## Clean up

Orbit tears down episode VMs. Kept VMs and snapshots are listed by `orbit sandbox list` and
stay until `orbit sandbox destroy <handle>`. If a teardown fails, inspect the reported VM
name and UID in Orchard before reconciling it; do not delete a same-name replacement.

Once no VM or snapshot remains, remove the local services, their state, the framed images,
the framer and Softnet; other deployments and services are left unchanged:

```bash
uv run scripts/setup_macos.py --cleanup
```
