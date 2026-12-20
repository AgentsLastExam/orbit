# Run Sandboxes on a Fleet

A Fleet pools the Sandbox capacity of several machines behind one control plane; the
contract is [the Fleet spec](../specs/fleet.md). Run the same Orbit commit on every
machine: a Run uses only Nodes whose framework matches its own, and peers of another
protocol version refuse each other. Put one shared Fleet token in each checkout's `.env`,
which every `orbit` and `orbit-fleet` command reads:

```bash
ORBIT_FLEET_TOKEN=<a long random string>
```

Every Node and every Run's machine must reach the control plane's port (7470), and the
control plane and every Run's machine each node agent's port (7471); one LAN or Tailscale
will do ([Network](../specs/fleet.md#network)). The Fleet does not encrypt, so keep these
ports on a private network.

## Start the control plane

On one always-on machine:

```bash
uv run orbit-fleet serve
```

It keeps its ledger in `~/.local/state/orbit/fleet/fleet.db` (under `$XDG_STATE_HOME` when
that is set; `--db` moves it), and a restart resumes from it.

## Add a Linux Node

On a machine with Docker, and KVM for VMs:

```bash
uv run orbit-fleet node --control-plane http://CONTROL:7470 --address http://NODE:7471
```

`--address` is where every Run's machine reaches this agent. The control plane connects back
to it before it counts the Node; when it cannot, the agent stops with the reason. A loopback
address works only when the control plane listens on loopback too.

The agent lends each of `docker:runc`, `qemu` and `orchard` whose preflight passes, and
offers the machine's CPUs and memory less `--reserve-cpus` (1) and `--reserve-memory-mb`
(4096). `--provider` names the leaves to lend instead, most preferred first, and each must
pass. Placement takes a Node's first
leaf that serves a Sandbox, so this Node keeps gVisor for the Tasks that need a container
feature runc lacks:

```bash
uv run orbit-fleet node --control-plane http://CONTROL:7470 --address http://NODE:7471 \
  --provider docker:runc --provider docker:gvisor --provider qemu
```

On a [rootless Linux machine](setup.md#rootless-linux), use Podman. The Node can
set `--podman-store-dir /path` to a private local directory. Each Node prepares a
container image in one store, so choose Docker or Podman per Node. Both kinds of
Node can join the same Fleet.

```bash
uv run orbit-fleet node --control-plane http://CONTROL:7470 --address http://NODE:7471 \
  --provider podman:gvisor
```

For container leaves, `--gpu INDEX` (repeat) names the Host GPUs they may lease, all by
default, and `--gpu-memory-margin-mb` sets the margin a shared GPU keeps
([GPU memory](../../packages/orbit-run/src/orbit/run/providers/README.md#gpu-memory)).
`--docker-disk-dir /path` selects the daemon Host directory for rootful
[Docker disk images](../../packages/orbit-run/src/orbit/run/providers/docker/README.md#docker-writable-storage).

The Node prepares the images it serves itself, as a local Run would: it pulls bases from
GHCR and builds with its own container engine or VM tools. It keeps the build contexts Runs send, its
journal and its upload space under `$ORBIT_CACHE_DIR/fleet`. Keep `$ORBIT_CACHE_DIR` on
local SSD ([VM overlays](../../packages/orbit-run/src/orbit/run/providers/qemu/README.md#qemu)).

To take a Node out of service, `orbit-fleet drain NODE`, wait until `orbit-fleet status`
shows no running Sandbox on it, then stop the agent: a stopping agent destroys every Sandbox
it holds apart from retained ones. If the agent crashes instead, start it again with the
same options: it drives again the Sandboxes whose Runs still hold them, keeps the retained
ones and the snapshots, and destroys the rest. A process supervisor that restarts it
(systemd's `Restart=on-failure`, launchd's `KeepAlive`) does this unattended.

## Add a Mac Node

A Mac Node is a desktop Mac on mains power with the [local Orchard](macos-orchard.md) of one
account. It offers two macOS VM slots; `--macos-vm-slots` lowers that when the machine runs
macOS VMs of its own.

Run `uv run scripts/setup_macos.py` once from a login, which installs the framer with sudo,
then stop it. The Orchard worker and the node agent then run as LaunchDaemons, which macOS's
Local Network privacy exempts, so the worker reaches its VMs without a login session and
both start at boot. As root, write
`/Library/LaunchDaemons/org.agentslastexam.orbit.orchard.plist`, with `ACCOUNT` the account
and `CHECKOUT` its Orbit checkout:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>org.agentslastexam.orbit.orchard</string>
  <key>UserName</key><string>ACCOUNT</string>
  <key>EnvironmentVariables</key>
  <dict><key>HOME</key><string>/Users/ACCOUNT</string></dict>
  <key>WorkingDirectory</key><string>CHECKOUT</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/ACCOUNT/.local/bin/uv</string><string>run</string>
    <string>scripts/setup_macos.py</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/Users/ACCOUNT/Library/Logs/orbit-orchard.log</string>
  <key>StandardErrorPath</key><string>/Users/ACCOUNT/Library/Logs/orbit-orchard.log</string>
</dict>
</plist>
```

and `org.agentslastexam.orbit.fleet-node.plist` the same way, with its own label and log and
these arguments:

```xml
    <string>/Users/ACCOUNT/.local/bin/uv</string><string>run</string>
    <string>orbit-fleet</string><string>node</string>
    <string>--control-plane</string><string>http://CONTROL:7470</string>
    <string>--address</string><string>http://NODE:7471</string>
    <string>--provider</string><string>orchard</string>
```

Then load both:

```bash
daemon=/Library/LaunchDaemons/org.agentslastexam.orbit
sudo launchctl bootstrap system "$daemon.orchard.plist"
sudo launchctl bootstrap system "$daemon.fleet-node.plist"
```

After updating the checkout, unload both, run setup from a login once more and stop it,
since an update can change the framer and only a login's sudo can ask for the password,
then load both again:

```bash
sudo launchctl bootout system/org.agentslastexam.orbit.orchard
sudo launchctl bootout system/org.agentslastexam.orbit.fleet-node
```

## Run on the Fleet

Name the Fleet in the Run's Providers with its control plane, in a run configuration or with
`--set`. With the Fleet alone, every Sandbox runs there, on a Node whose leaves serve it
([Provider selection](../specs/sandbox-image.md#provider-selection)):

```toml
[sandbox]
providers = ["fleet"]

[sandbox.fleet]
url = "http://CONTROL:7470"
```

```bash
uv run orbit run TASK --agent claude-code --set 'sandbox.providers=["fleet"]' \
  --set sandbox.fleet.url=http://CONTROL:7470
```

`["docker:runc", "fleet"]` keeps on this machine what its Docker serves and sends the rest,
such as VMs, to the Fleet. A Sandbox that no registered Node serves refuses the Run before
anything starts. The Run prints the Nodes its plan chose for each image.

Nodes prepare the images of the Sandboxes they run, so the Run's machine needs neither
Docker nor KVM for what it sends to the Fleet. A Linux Task that names its image by a
registry reference alone still needs the Docker CLI with Buildx there, with `docker login`
for a private registry, since the Run reads the image's manifest to learn its kind.

A Sandbox kept by `sandbox_retention` stays on its Node and keeps its resources reserved
there. A snapshot stays on the Node that saved it, and Sandboxes that boot from it run there
([Lifecycle](../specs/fleet.md#lifecycle)). A snapshot verifier that waits for room on its
Node spends its `[verifier].timeout_sec`. To list or destroy kept Sandboxes and snapshots,
name the control plane:

```bash
ORBIT_FLEET_URL=http://CONTROL:7470 uv run orbit sandbox list
```

## Watch the Fleet

Open `http://CONTROL:7470/?token=TOKEN` once; the page then remembers the token and
refreshes itself. From a shell, with `ORBIT_FLEET_URL` set or `--control-plane`:

```bash
uv run orbit-fleet status           # --json prints the document the page is drawn from
uv run orbit-fleet drain NODE       # place nothing new there; `resume NODE` ends that
uv run orbit-fleet destroy SANDBOX  # release it; its Node destroys it
uv run orbit-fleet cancel RUN       # drop the Sandboxes a Run still has queued
```
