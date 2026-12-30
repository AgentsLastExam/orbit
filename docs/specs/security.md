# Security model

What Orbit guarantees about a result, how, and what it does not guarantee. Read the last
section first if you are deciding whether to run untrusted code here.

## What the guarantees are for

Every claim below protects the **integrity of a number**. An agent that reached undeclared
services or read the answer key is not so much a cheating agent as a result that means
nothing. The threat modelled is a benchmark that silently stops measuring what it says it
measures. Spending a declared subscription credential is allowed when the Run records that
authentication mode.

## 1. A Sandbox has only declared ways out

Every network policy is enforced outside the agent's reach: on the Host, in a runner
around the VM, in a cloud's own network, or on the machine that runs the VM, never by rules
inside the Sandbox, which root there could lift. A Provider that cannot enforce a
Task's policy refuses the Task before any Sandbox exists, never running it open. Each
Provider's mechanism is in the
[Providers README](../../packages/orbit-run/src/orbit/run/providers/README.md).

- **Sealed** (`no-network`, `block` in the RunLock): no route off the Host, and on the
  Host's own address only the episode's Gateway and proxy ports answer. No route out is
  not the same as no way out, since that address answers on every port a Host service
  binds to all interfaces, such as sshd, a database or another run's Gateway.
- **`allowlist` and `blocklist`** keep that deny-all topology. The Sandbox reaches the
  Host's egress proxy through a relay, every command receives proxy variables naming it,
  and on a desktop the agent account's system proxy names it too. The proxy decides
  every connection; direct traffic stays blocked.
- **`open`** is a deliberate escape hatch with ordinary egress. A Task must declare it for
  its agent and for its verifier, whose network is otherwise the agent's, since it runs over
  the agent's work. The RunLock records both policies, `sandbox.network` and
  `verification.network`.

Each phase applies its own policy: the agent's for its turns and the oracle, the
verifier's for `tests/` and `validation/`
([Task authoring](task-authoring.md#resources-and-network)). A solver that a shared
verifier runs in is created with the least open provisioning either phase needs, a list
before `block` before `open`, because a Provider fixes at creation what it can seal and
relay to; the trace records the policy each phase applied. Setup and the Harness's first
installation have the network: they are the Task's trusted preparation and ours.

A Sandbox that spans several [nodes](task-authoring.md#nodes) keeps these guarantees on
every node and adds one way out: its nodes reach one another on a network that reaches
nothing else, with rules outside the agent's reach on every node. A faster fabric the
nodes share, such as InfiniBand, passes no network filter; its boundary is the fabric's own
isolation, which the Provider states.

Every Harness reaches its model only through the Gateway. Subscription provider hosts are
Host-side upstreams and never widen the Sandbox's egress.

Verified by `tests/integration/test_gateway_isolation.py`,
`tests/integration/test_allowlist_relay.py`, `tests/integration/test_verifier_network.py`,
`tests/unit/test_egress_proxy.py` and each Provider's conformance suite.

## 2. Egress is a decision made in our code

Two Host-side services share one per-episode session registry, and neither accepts the
other's sessions.

**The model Gateway** swaps in the selected Host credential, enforces ceilings by
refusing the next call, and records every call, including those that failed upstream. It
forwards only calls it records:

- **The model is imposed** wherever the dialect names it, on every call, a CLI's own
  helper-model calls included: a run that also sampled a second model would not measure
  what it says it does.
- **No endpoint that stores objects with the provider is forwarded**, such as file uploads
  or explicitly cached content. Such an object lives under the Host's account, not the
  episode: a later episode on the same credential could use it, it outlives the episode,
  and its storage is not measured. Automatic prompt caching exposes nothing to reuse and is
  unaffected. Each dialect forwards only the methods it lists and refuses the rest.
- **Provider-side network tools**, such as hosted web search, URL fetch or a remote MCP
  server, act outside the Sandbox's network policy, so they are used only when the Task's
  network is `open`. Each Harness turns them off in its program's configuration otherwise,
  and each dialect refuses a request that asks for one, whoever wrote it. A refusal, rather
  than a quiet rewrite, makes a changed CLI default or an agent using its token directly
  visible in the trace. A Judge's calls are exempt: a Judge evaluates the agent and is not
  evaluated. The RunLock records the decision as `agent.provider_web_tools`.
- **The built-in web-search server** also requires an open Task network because the
  external service fetches pages and follows redirects outside the egress proxy. A Run
  selecting it turns off model-provider web tools for the agent so the same search
  service and allowance apply across Harnesses. Only an active agent session with
  this resource may spend the allowance. The service key stays on the Host.

A policy refusal is a `refused` call naming the policy and, unlike a limit, does not end
the episode. Each dialect's routes, authentication and policies are in the
[Gateway README](../../packages/orbit-run/src/orbit/run/gateway/README.md). In
subscription mode the CLI in the Sandbox still receives only the episode token and the
Gateway URL, and its calls are authorized, held to the run's model and limited as in API-key
mode; only the Gateway's upstream authentication changes, and for a login that serves only
its CLI's native protocol, the dialect.

**The egress proxy** serves `CONNECT` for what the phase's list admits: under an
allowlist the declared hosts, under a blocklist every public host but the declared ones.
A blocklist's refusal does not list the blocked hosts, since a Task may block a site
because it holds the answer. The proxy authenticates only the episode's egress session,
which the Sandbox's relay sends and the Gateway refuses. Its policy is the running phase's
and is suspended at every other moment, so no tunnel opens outside a phase that admits it:
what the agent left running opens none once its turn ends, the agent's turns never reach a
verifier's hosts, and the model token its CLI holds opens none. A tunnel already open runs
until either end closes it.

Both lists are enforced in the proxy rather than with Host firewall rules or a tool in the
image: it needs no extra privilege, does not depend on an image we did not build, and
traffic that bypasses it has nowhere to go. A blocklist is not enforced by dropping
addresses either, because a name's addresses are neither stable nor its own: one CDN
address serves many sites, so such a list would block bystanders and miss the host.

Matching is on the requested name: `pypi.org` is that host and `*.pypi.org` that host and
every name below it. An address or CIDR entry matches a client that asks for that address;
no name pattern admits an address. The proxy connects from the Host, so an entry reaching
loopback or link-local addresses, cloud metadata included, fails when the Task loads, by its
address or by a name that resolves there wherever the Host is, such as `localhost` or
`metadata.google.internal`. A name is the host its addresses are, so under either list the
proxy also resolves the name itself, refuses it when any address is such a one, connects to
the address it checked, and closes a connection that reached the Host itself; otherwise an
allowed name could lead to the Host's own services. An allowlist is not otherwise matched on
resolved addresses: a Task declares `pypi.org` because that is what it means. A blocklist
admits what its author did not name, so under one the proxy also:

- refuses a name when any address is blocked or not public; otherwise a blocklist would
  reach the Host's own networks;
- reads the server names in the client's TLS ClientHello and closes the tunnel when any is
  blocked or the ClientHello cannot be read.

## 3. Provider credentials stay on the Host

In API-key mode the provider key lives in the checkout's gitignored `.env`, which `orbit`
reads once when it starts (`ORBIT_ENV_FILE` may name another file); a variable already set
in the environment takes precedence. Every credential and endpoint variable of Orbit's own
carries an `ORBIT_` prefix, so a checkout's values and those the operator's own tools read,
such as `ANTHROPIC_BASE_URL`, never override each other.

A Harness preset names its model provider with `gateway.provider`, and the Gateway sends
`ORBIT_<PROVIDER>_API_KEY` to `ORBIT_<PROVIDER>_BASE_URL`, or to the provider's own API when
that is unset, below either at the path where the provider serves the dialect, if it has
one, so a key is only ever paired with its own provider's endpoint. `--base-url` and
`--api-key-env` override this for one run. An endpoint other than the provider's must name
the variable holding its key, so a provider's key is never sent to another URL, and names
it rather than its value, so the key stays out of shell history and process listings.

On a cluster each [episode job](lexicon.md) is its episode's Host. The dispatcher hands it
the Run's `.env` in a file only the account reads; no workload manager's command carries
it.

The Sandbox receives a URL and a token that is worthless anywhere else and is revoked when
the episode ends. Subscription credentials stay in checkout-local Host state
([subscription guide](../guides/subscription-auth.md)), go only to the provider's own
subscription endpoint, and replace the episode token only after the Gateway authenticated
the session. Framework-authored results, traces and RunLocks contain neither a raw
credential nor a profile path.

Each Judge names its own provider and credential: an API key, or for the Agent Judge where
the Run selects it, the checkout-local subscription, which a solver of the same Harness
shares. Each episode opens a separate Gateway session per configured Judge. The verifier
receives only the Gateway's address and that session's token, which Orbit redacts from
output and revokes when the episode ends. This trusts reviewed Task verifier code with the
episode's Judge sessions; a malicious Task author is outside this threat model.

The one credential a Sandbox can receive beyond episode tokens is one its Task declares in
an `env` table or its Run gives the agent in `[agent.env]`, or either gives an MCP server in
its `headers` ([Task authoring](task-authoring.md#variables)). It comes from Orbit's `.env`
only, reaches only the commands its table names or the agent's MCP configuration, is
redacted from every record, and can neither refer to an `ORBIT_` variable nor equal a Host
credential, so no model or Judge key leaves the Gateway this way. An MCP header is the
Task's or the Run's own credential for that one server, so the agent's MCP client sends it
directly. The built-in search server receives only the same episode token the model
Gateway uses. What the agent receives it can read and, with network, send anywhere, so
give it only keys scoped to the experiment.

## 4. The agent cannot change what it is measured under

The agent runs as the account the image declares, and so does the oracle that stands in for
it during calibration. Framework work runs as root, or Administrator on Windows, and so does
verification unless the Task names a `[verifier].user`. The agent elevates only as the
Provider sets it at every start: on Linux and macOS the root guest service grants or revokes
the agent's sudo, and on Windows only the Host's grant for that boot, a value of the
platform nothing in the guest can change, permits an elevated agent command. The Provider
verifies both identities before Task code runs
([Permissions](sandbox-image.md#permissions)). This stops an agent rewriting the network
policy that isolates it, the clock its timeouts are measured against, or the guest service
driving its Sandbox. A result obtained under conditions the subject could alter is not a
measurement, malice or not.

The oracle sharing the agent's limits is the load-bearing half: an oracle with more
privilege would pass exactly the Tasks a real agent then fails on access alone.

A Task may declare `[agent].sudo` when it genuinely needs to install software or change
system configuration. The Provider makes the grant at every Sandbox start and, without the
declaration, revokes whatever way up the image gives the agent, so an image never decides
the agent's privileges. The grant is verified rather than assumed, and recorded, because an
episode run that way was less isolated.

A guest service that listens on TCP, which the agent can reach over loopback, accepts a
connection only with the Sandbox's token, which the framework's first connection to the
freshly booted guest claims; nothing but trusted image services runs before then. A
platform service in the Sandbox that runs commands for whoever connects is a way up past
`[agent].sudo`, so the Provider blocks every non-root account from it and proves that as the
agent before handing the Sandbox out.

The agent can create the verifier directory beforehand. Before every verification attempt
Orbit therefore removes a link or file there instead of following it, makes its parent the
framework's alone, and recreates the directory empty for the verifier, so a result the
agent planted is gone and nothing it left running as its own account can write or redirect
one.

Verified by `tests/integration/test_identity.py`, `tests/unit/test_guest_authentication.py`
and `tests/integration/test_verification_security.py`.

## 5. Answers are absent, not hidden

`tests/`, `validation/`, `solution/` and `calibration/` are copied into a Sandbox only for
their own phases, and of `solution/` and `calibration/` only the case an oracle runs. While
the evaluated agent works they are not access-controlled; they are not there. Separate
verification restores only the declared artifact snapshot, and a snapshot verifier boots
from the solver's disk once every stage has been removed from it. There is no "secret" flag
on a Task file: a flag is a promise some future code path could forget to check, while a
file never uploaded cannot be read.

`validation/` runs only in a round's verifier, a Sandbox apart from every solver, or in
calibration's validation check, and the next turn's solver boots from the snapshot saved
before the round ran. Where `tests/` validates it is likewise in no solver while the agent
works. A round's reward, status and feedback are the only channel to the agent, and the
final run of `tests/` has none. What the feedback reveals is the Task author's decision.
`[verifier.validation].visibility` is the one exception: it gives the agent a read-only
copy of the stage that validates, at a path only the framework can write, while every
verifier still runs its own copy staged from the Host.

The agent's Gateway session is open only while one of its turns runs, and a Judge's only
while a verifier runs, so code run during validation cannot spend the agent's model session
and a Judge token that reached the agent is refused. Before a solver is saved or kept, Orbit
removes the credential files every Harness declares.

Verified by `tests/integration/test_episode_e2e.py`, `tests/unit/test_validation_rounds.py`
and, with each real CLI, `tests/integration/test_scripted_cli_harnesses.py`.

## 6. Limits end episodes rather than stalling them

The Gateway enforces token and model-call ceilings by refusing the next call with an error
the client does not retry, and an agent phase that fails after a refusal ends as
`budget_exceeded`. Where an endpoint does not take an output ceiling, the Gateway accounts
the completed response and refuses the next call. Harness limits and phase deadlines are
further layers. Teardown is cancellation-shielded, so a killed phase still reclaims its
Sandbox (`tests/integration/test_limits.py`).

Every terminal state is one typed status. A `task_error`, such as a crashed or silent
verifier, or an `env_error` has no score rather than a zero, because conflating them makes a
broken Task look like a hard one ([Trace](trace.md#result-and-run-status)). A Judge failure
raises; Orbit never invents a zero reward, though a Task may handle the failure by its own
scoring policy.

## 7. A result carries what produced it

The `RunLock` records everything that produced the result: the Task's source digest,
repository and commit, its asset commit, the exact images, the Provider and leaf that ran
each Sandbox, requested and effective resources and GPU allocation, the agent program's
version and integrity, the variables the Task and Run declared and where their values came
from, network policies, verification topology, configuration hash, seed and the engine's
commit. Leaves of one kind isolate a Task differently, so a result names the one that ran
it.

A reportable result can be published, such as on a leaderboard, because it was verified
and can be reproduced exactly. Its Run did not skip verification, its Task is committed in a
Git repository with no uncommitted changes under the Task path, and the lock records the
origin URL without credentials, the commit and the Task path, with the engine commit,
effective resources and committed assets. A run whose lock cannot back a reportable result
says why; `--require-reportable` makes that a non-zero exit.

## 8. Agent resources are declared, not discovered

Orbit never copies ambient Host agent state: Host Skills, MCP configuration and subscription
profiles are outside the Task resource model. A Task's Skills and MCP servers are in its
image. Only what the Harness preset, Run file and CLI declare is added from the Host,
replacing a Task resource of the same name for that run; same-name operator resources with
different digests fail before provisioning. An operator's stdio MCP descriptors and the code
beside them are staged privately below the agent home, where `{mcp}` resolves. A remote MCP
server must be a host the Task's network policy admits, and is authenticated only by the
`headers` its Task or Run declares. `cua-desktop` is opt-in like any other MCP server.

## 9. Native continuation follows the retained solver

A native continuation names the Harness and the exact native session ID, and resumes only
that session, in the episode's own Sandbox, in a retained solver a later episode adopted, or
in one booted from its snapshot. It fails when the session is absent or belongs to another
Harness. There is no "latest session" selector, transcript replay, or copying of native
state between Sandboxes. A retained solver or snapshot records the episode whose agent state
it holds and is used only for that episode, and a continuing episode claims the solver
before its agent starts, so an earlier record never leads to a Sandbox a later agent
changed.

## 10. Root agent judges do not redefine solver output

An Agent Judge runs as the framework so it can inspect and test the completed Sandbox, which
means it can change any byte there; a Task whose `[verifier].user` is not root cannot use
one. The integrity boundary is therefore on the Host: what Orbit collects from the solver,
its artifacts, native logs and trajectory, is final before verification, and bytes a Judge
changed are never republished as solver artifacts. A Task that needs original evidence keeps
it before a Judge changes the workspace.

## 11. Debug retention is explicit and sanitized

Run configuration, not Task content, decides whether solver and verifier Sandboxes are
destroyed, kept or saved as a snapshot
([Teardown and retention](episode-protocol.md#teardown-and-retention)). Before a kept
Sandbox or a snapshot receives a durable handle, evidence capture finishes, every stage of
its Task, the verifier directory and known credentials are removed, and episode
capabilities are revoked, since a later episode may hand the solver to another agent. The
one exception is a Sandbox in which `tests/` or `validation/` ended in an error: it is kept
as the stage left it, for its author to debug, and recorded `unsanitized`, so no Run
continues from or reverifies it.

Every resource Orbit creates is marked as Orbit's, with its episode, role and requested
retention: by labels where the backend has them, by a record of the Host's where it has
none. Clouds and organizations may be shared, so listing and destroying act only on what
carries Orbit's mark. Retained Sandboxes and snapshots are found with
`orbit sandbox list` and removed only through an Orbit handle with `orbit sandbox destroy`.
Retention changes no reward or verification record.

---

## What is **not** defended against

Stating these plainly is part of the model; treating an unlisted gap as covered is how
security claims rot.

**A malicious Task author.** Setup and verification run as trusted framework-controlled
code, and a Task may grant its agent `[agent].sudo`. Tasks are reviewed content: the
identity model protects a result from its agent, not a Host from its Task. `orbit lint`,
`orbit calibrate`, CI and review catch broken Tasks, not hostile ones. A malicious verifier
can only spend its episode's Judge sessions while the episode runs.

**Container escape.** A container Sandbox on a leaf that shares the Host's kernel has a
container's isolation, and a kernel exploit reaches the Host. A leaf whose Sandboxes each
have a kernel of their own, a VM's or one in user space, puts that kernel in between, so
listing such leaves first in `sandbox.providers`, or only them, keeps Tasks off the Host's
kernel. Each [container feature](task-authoring.md#container-features) a Task names exposes
more of its kernel. A cloud Provider's operator sees everything in its Sandboxes and in the
images Orbit pushes there.

**What is said over an admitted tunnel.** Past a blocklist's look at the server name, a
tunnel is opaque by design. An allowlisted host is a trusted host.

**What a blocked host serves, from elsewhere.** A blocklist keeps the agent's programs from
the hosts it names, not from the same content on a mirror, an archive, a search cache or a
fetch service, nor from a blocked host reached at an unnamed address by a client that hides
its server name. A Task that must keep content from the agent withholds the network or
allows only what it needs.

**A provider-side network tool the Gateway does not name.** A tool a provider adds after a
dialect's list is forwarded until it is listed, though a Harness that does not offer it
never sends it.

**Exfiltration through the model service.** An agent can put anything in a prompt. The
Gateway records calls but does not police their content.

**A compromised image.** The exact image content is recorded, so a change is detectable.
Nothing verifies that its base or build was benign. Grant a
[build secret](sandbox-image.md#build-secrets) only to a trusted builder and reviewed
Task. Code that mounts the secret can copy or transmit it. Downloaded files can persist in
layers, caches and published images.

**Processes the agent leaves running.** Orbit does not stop them, because a Task may ask
for a service that verification then checks, except where a validation round saves the
solver, which stops every process in it. In shared verification such a process keeps
running while the verifier runs, with the verifier's network, and can change the Sandbox
before or during scoring. A snapshot verifier boots fresh, but whatever the agent set to
start at boot starts again. A verifier's network is the agent's unless the Task declares
another, so such a process reaches nothing the agent could not, and `orbit lint` flags a
`public` verifier there beside an agent that is not. A Task that needs a strict boundary
uses separate verification.

**Programs on the agent's disk.** A shared or snapshot verifier, and a validation round's
verifier there, runs as root, or as the Task's `[verifier].user`, on the disk the agent
left. With `[agent].sudo` the agent can change any program on it, the Python
`ORBIT_VERIFY_PYTHON` selects included, and so what the verifier computes or the feedback a
round gives; without it, only what its account can write. A Task whose verifier must not run
agent-changed code withholds sudo or uses separate verification.

**Unscored rather than low.** With `[agent].sudo` the agent can also make a snapshot or a
round's save, or the boot from it, fail. The episode then ends as an environment or Task
error rather than with a low score. A Task where that difference matters withholds sudo.

**Resource exhaustion by a co-tenant.** CPU, memory, writable storage and Orbit-managed
GPUs are admitted per Sandbox or rejected. Network bandwidth and what processes outside
Orbit consume are not reserved. On a shared GPU one Sandbox can take another's device
memory where nothing limits it, until its Provider's watchdog acts, and through managed
memory, which no watchdog sees.

**Side channels between concurrent episodes.** Sandboxes on one Host share its hardware and
clock, and container Sandboxes on its kernel also share a kernel and a page cache.
