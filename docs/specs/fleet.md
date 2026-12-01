# Fleet

A Run drives every Sandbox from the one machine that runs it, or, on a cluster, from the
[episode job](lexicon.md) that runs each of its episodes, and a machine holds only so many:
a Mac starts at most two macOS VMs, and a Linux machine is bounded by its CPUs, memory and
disk. The Fleet pools many machines behind one control plane. Each machine is a **Node**;
its **node agent** drives the machine's own leaves, and the control plane keeps the ledger
of what every Node holds, places each Sandbox, queues what does not fit and reconciles its
ledger with what the Nodes report.

The control plane is thin and the Nodes are thick: isolation, image identity, the guest
service and the network policy stay with the Providers that already enforce them, on the
Node, so the Fleet adds scheduling without a second implementation of any guarantee. It
boots nothing before a request: an idle macOS VM would hold half of its Mac.

One control plane (`orbit-fleet serve`) serves the Fleet, with its ledger in one SQLite
file, and every peer authenticates with the one Fleet token, `ORBIT_FLEET_TOKEN`. The
control plane and the node agent are the `orbit-fleet` package, which builds on the engine;
the engine never imports it. A Run reaches the Fleet through the FleetProvider, one of its
Providers, and all three speak the protocol in `orbit.core.fleet`. Setting one up is in the
[Fleet guide](../guides/fleet.md).

## Network

Orbit builds no network of its own; how the machines are connected is the operator's choice.
The Fleet needs only that every Node and every Run's machine reaches the control plane, and
that the control plane and every Run's machine reach each node agent's port. Nodes never
need to reach each other, and a Run's machine accepts no connection: the Run opens every
connection it uses. The Fleet does not encrypt, so its ports belong on a private network.

Connectivity is checked when a Node joins: before the control plane counts a Node, it
connects back to the address the node agent advertised and checks that the agent answering
there is the one registering, and refuses the registration with the reason when it cannot.
A loopback address is refused unless the control plane itself listens only on loopback. A
Run that cannot connect to a Node it was placed on treats it as that Node refusing
([Lifecycle](#lifecycle)); a connection lost midway is an infrastructure failure instead.

## Nodes

A node agent registers with its **declaration**, then sends heartbeats. The declaration is
probed, never configured: the capability profiles of each leaf the Node lends, which the
leaf's own preflight finds on the machine and, where it leaves a check, one Sandbox of the
leaf passes; the machine's resources (CPUs, memory, disk, GPUs by model and
`macos_vm_slots`); the identity of the framework its engine installs; and the machine's
boot ID. An operator can only narrow it: labels, resources kept for the machine itself,
fewer leaves and their order of preference, named by provider id as a Run names its
Providers. A Node lends no scheduler, since it is itself where Sandboxes start.

Profiles are real combinations, not independent lists: a Mac that runs macOS and arm64
Linux does not run x86-64 Windows, and a declaration that listed systems and architectures
separately would say it did. macOS VM slots are counted per machine, apart from CPU and
memory, because Apple's Virtualization framework refuses a third macOS VM whichever runtime
starts it. The boot ID changes when the machine restarts, which ends every Sandbox on it.

A heartbeat carries the Node's full **roster** (every Sandbox it holds, with its state and
lease expiry), the images and snapshots it keeps, and its free disk. A Node that stops
sending heartbeats is offline.

## Placement

A Run asks for each Sandbox with a **demand**: what it needs, as
[Provider selection](sandbox-image.md#provider-selection) compares with a profile, the key
of its image, the Run's framework identity, the episode's retention, and any snapshot it
boots from or whose [volumes](task-authoring.md#volumes) it views. A Sandbox runs the
framework of the engine driving it, so only a Node with the same framework identity serves
it. Every Node prepares the images it serves itself and Nodes never copy images from one
another; an image's **key** is the identity of what it is prepared from, which the Run knows
before any Node prepares it.

1. **Filter.** A Node is a candidate when it is online, not draining, has a profile that
   serves the demand by the one rule a Run's selection uses, has not refused this Sandbox,
   and can be reached by its Run; placement takes the Node's first such profile. A boot
   from a snapshot, or a view of its volumes, is served only by the Node and the leaf that
   saved it. The solver of a snapshot verifier needs one profile that serves both and a
   Node whose capacity holds the verifier, which boots there. A demand that no registered
   Node could serve even when idle fails at once, naming what the closest profile misses.
2. **Score** each candidate by the estimated time to a ready Sandbox there and take the
   lowest, keeping each image on the same few Nodes, since a Node prepares every image it
   serves ([how it scores](../../packages/orbit-fleet/README.md#placement)). Every
   scheduling pass scores a waiting Sandbox again, so it never waits for a Node it would no
   longer choose.
3. **Reserve** the resources in the ledger and sign a short-lived **grant** naming the
   Sandbox, its Run, the Node and the demand. A Node creates a Sandbox only on a grant that
   names it, so every Sandbox a Node holds is one the ledger reserved, and it admits the
   grant's demand rather than whatever the creating request claims.
4. **Queue** what is not placed now. The queue serves Runs in turn, longest-waiting first,
   so a large Run cannot starve a small one, and a request that fits nowhere does not hold
   back the same Run's later requests that fit elsewhere.

A Sandbox holds its Node's resources from placement until the Node no longer lists it, so a
macOS VM that is shutting down still counts against its Mac. What the ledger cannot see,
such as the memory free on a GPU that Sandboxes share, the Node's leaf decides when it
creates the Sandbox.

## Lifecycle

A Sandbox is `queued`, `placed`, `starting`, `ready`, `releasing` and `released`; `retained`
once kept after its episode, `failed` when no registered Node could serve its demand, and
`lost` when its Node stopped reporting it. A queued or placed Sandbox that its Run stops
asking about lapses.

- **Idempotent requests.** The Run names each Sandbox. Asking again with the same name
  returns the same Sandbox, so a lost reply never makes a second; the same name with other
  terms is refused.
- **Refusal.** A Node that refuses a grant before creating anything, its own admission
  disagreeing with the ledger, sends the Sandbox back to the queue, never to that Node. A
  Node whose leaf has no room now sends it back too, to another Node or, after a growing
  wait, to the same one, since its room may free. A Run that cannot reach the Node it was
  placed on refuses it the same way, and that Run's Sandboxes go there no more.
- **Leases belong to the Node.** Every Sandbox but a retained one has a lease its Run
  renews with the Node directly. The Node destroys a Sandbox whose lease ran out, whether
  or not the control plane is up, so a Run that crashes leaves nothing behind.
- **Reconciliation** resolves every disagreement toward what the Node reports
  ([cases](../../packages/orbit-fleet/README.md#reconciliation)). A Sandbox lost with its
  Node is not moved: whether its episode runs again elsewhere is the Run's retry policy.
- **Retention.** A retained Sandbox and a snapshot outlive their Run, so the ledger owns
  them. A retained Sandbox keeps its resources reserved until it is destroyed or a later Run
  continues in it; a snapshot belongs to the one Node that keeps its disk.
- **Restarts.** The ledger is written through on every change, so a restarted control plane
  resumes where it stopped and gives every Node its timeout to check in again.

## Node agent

`orbit-fleet node` lends a machine's leaves to the Fleet. It drives the very Provider and
Sandbox objects a local Run would, so every guarantee of the
[Provider contract](sandbox-image.md#provider-contract) holds on a Node as it does on the
Run's own machine; the agent only carries the calls.

- **Creation.** The agent creates a Sandbox only on a grant that names this Node, whose
  demand matches the request, from the image this Node prepared for the grant's image key,
  and only when its own count of what it holds has room. Asking again for the same Sandbox
  joins the creation under way.
- **The Sandbox API** mirrors the Sandbox contract. A command streams its output and is
  cancelled in the Sandbox when its caller goes away. Directories travel as tar streams
  that keep their links and are uploaded by the Node's Sandbox, so upload semantics stay the
  guest service's, and no file is held whole in the Node's memory. What the Node's leaf
  logs to the execution trace returns to the Run, which records it as a local leaf's.
- **Leases.** A Sandbox whose lease ran out is destroyed. An agent that an operator stops
  destroys every Sandbox it holds but retained ones, since stopping takes the Node out of
  service; one that crashes, which nobody chose, keeps them for their Runs.
- **Crashes.** The agent journals what it needs to drive each Sandbox again. The next agent
  on the machine, before it takes connections, reattaches each one whose lease still runs,
  destroys the rest and keeps the retained Sandboxes and snapshots its Providers still have.
  A command under way at the crash fails as an infrastructure failure.
- **Images.** The agent prepares every image it serves through the preparation a local Run
  uses. The Run sends only what that reads: the image's inputs, with every image's kind
  [decided](sandbox-image.md#source-selection-and-identity), and, for an image built from
  the Task folder, its build context. The agent keeps each under the image's key. Sending
  prepared images instead would cost the Run's uplink once per Node.
- **Gateway tunnel.** A Node's Provider points a Sandbox at a port on the Node, where the
  agent carries each connection over a WebSocket the Run opened to it, to the Run's Gateway
  or egress proxy. The Node names only an index into the Run's own list of addresses, so it
  cannot make the Run connect anywhere else.

## FleetProvider

A Run uses the Fleet through one Provider, `fleet`, a scheduler that `sandbox.providers`
names with the control plane's `sandbox.fleet.url`. To a Run the Fleet is a Provider like
any other, so neither the Harness nor the episode protocol knows it is there.

- **Images** are prepared on the Nodes, never on the Run's machine, under a key over
  everything preparation reads: the image's role and declaration, the Task's operating
  system, the build context and the framework. The first Sandbox on each Node sends it the
  inputs, and the Node prepares the image once however many Sandboxes wait for it. A build
  context that changed since the Run named it fails the Sandbox, since the Node would keep
  it under the old key. Every kind goes this way, so a macOS Task's `build.sh` runs on its
  Mac Node.
- **Profiles** are those of the leaves that registered Nodes running the Run's framework
  lend, as they were when the Run first asked. Which Node serves a request is placement's
  decision.
- **Retention** happens on the Sandbox's Node and in the ledger. The handle is
  `fleet:<sandbox>` or `fleet:snapshot:<sandbox>`. `--continue-from` continues in a kept
  Sandbox through the Run's own Fleet connection, so the Run must select the Fleet for that
  Task.
- **Each Sandbox** is acquired under a fresh name, created with its grant and driven
  through the node agent while the Run renews its lease. A call whose connection the Node
  refused, as while its agent restarts, never reached it, so the Run makes it again for a
  while.
- **Failures keep their kind.** An error the Node's Sandbox raised is raised as the same
  error; a Node that cannot be reached, or no longer holds the Sandbox, raises
  `GuestUnreachableError`, an infrastructure failure the Run's retry policy may run again
  elsewhere.
- **The RunLock** records `fleet` as the Provider, the Node's leaf as the allocation's
  `leaf`, the Node and that leaf in its `node`, and the image as its Node prepared it.

## Run plan and progress

A Run knows every Task it will run before it asks for a Sandbox, so it sends the control
plane its **plan**: each Task's demand and episode count, and the Run's concurrency. The
control plane assigns each image to as few Nodes as its episodes that run at once need,
Nodes that hold the image first; placing each episode wherever room appears first would
soon have every Node prepare every image. A Node prepares an image only for a Sandbox
placed on it. The plan only steers placement: a Run without one is placed by score alone.

The Run also reports each episode as it starts and ends, which the control plane counts per
Task. Scores, trajectories and logs stay in the Run's own output.

## Operating

The control plane serves one status document, `GET /v1/status`, which its page at `/` and
`orbit-fleet status` show: Nodes, the queue with why each Sandbox waits, each Run's
progress, recent Sandboxes, image preparation and the latest events. An operator's actions
([Fleet guide](../guides/fleet.md#watch-the-fleet)) are events in the ledger.
