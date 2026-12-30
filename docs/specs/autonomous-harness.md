# Autonomous Harness Integration

The contract for adding an agent program that owns its own interaction loop. Orbit supplies
one instruction, a live Sandbox, a resolved authentication mode, checked settings and
resolved resources; the Harness launches the program in that Sandbox and returns a typed
result. The shipped Harnesses, their pins and their dialects are listed in the
[Harness index](../../packages/orbit-run/src/orbit/run/harnesses/README.md); each one's
README gives its settings and what is particular to its program.

## Required Files

Every shipped autonomous Harness has:

1. an adapter under `orbit.run.harnesses`;
2. a frozen Pydantic settings model with `extra="forbid"`;
3. a complete packaged preset at `orbit/run/presets/<harness>.toml`;
4. adapter-specific and common conformance tests;
5. version and integrity reporting;
6. explicit Skill, MCP and resume checks;
7. episode-local configuration and evidence logs;
8. a deterministic Host-side evidence parser;
9. provenance integration;
10. separately marked live acceptance for model-dependent behaviour.

A native CLI subclasses `CliHarness`, in a package with `adapter.py`, `settings.py`,
`trajectory.py` and `README.md`. The base owns what is the same for every CLI: settings
checks, version and integrity, installation, prompt delivery, the evidence layout, failure
classification and continuation checks. The adapter supplies only native knowledge: its
configuration, command line, how to read one invocation's output, which files belong to a
session, and its pure parser. Other autonomous Harnesses subclass `AutonomousHarness`.

There is no central capability registry. An adapter raises a typed error for configured
behaviour it does not support, before provisioning wherever it can, and never ignores a
field or resource.

## Shipped Integrations

Each integration installs its program's official distribution, never a fork or a patched
build. The Host resolves the files that make up the program and the digest their publisher
states or the adapter pins; the Sandbox accepts each file only by that digest and unpacks it
as the agent with the framework's Python, so no downloaded file runs unless its digest
matches, and no image needs npm, Node.js or Python for a Harness. A Sandbox far from the
Host, such as a cloud one, downloads the files itself where it can; any other gets them
from the Host's cache and needs no network to install.

- A program on npm is its dependency tree as npm resolves it for the Sandbox's platform,
  each package accepted by the registry's integrity value, with no install script run;
  it is reported as `npm:<package>@<version>`.
- A program not on npm is its official release executable, pinned per OS and architecture
  by URL and SHA-256 in the adapter's `release_assets`; its integrity is that table's
  digest.
- A program distributed only through its own installer is installed from one pinned
  artifact, reported as `sha256:` or `git:<repository>@<commit>`.

A JavaScript program runs on the Node.js version its adapter pins, in a private directory
only the program's launcher names, so the agent's own commands find the Task's Node.js, or
none, as the image made it. Whatever else a Harness needs from the image, such as Git, its
README names.

`agent.version` selects an exact version; omitting it uses the adapter's pin. A
release-binary adapter accepts only its pinned version, the one whose digests are known. A
matching installation is reused. The CLI is installed and configured before the agent's
first turn applies the Task's network policy.

Harnesses declare `supported_os` and are checked before Sandbox creation. A release-binary
adapter supports the systems its table covers. On Windows a CLI is launched through Git
Bash, which the base provides; WSL is not required. `cua-desktop` and the adapters' helper
scripts run on the framework's Python, which every account may run.

Every CLI adapter supports local Skills, stdio and Streamable HTTP MCP servers and native
resume at its pinned version, except for a limit its README names. Support follows the
pinned program's verified behaviour, so a new pin updates its checks and acceptance
together.

Claude Code, Codex CLI, Grok Build and Antigravity CLI also support `agent.authentication =
"subscription"` (or `"auto"`); every other Harness rejects it. Credentials stay on the Host
([subscription guide](../guides/subscription-auth.md)), and every Sandbox receives only its
episode Gateway token.

## Settings

The preset lists every public setting, even when its value is a sentinel.

- `default` omits the native option and uses the pinned program's own behaviour; it never
  means that Orbit substitutes a number.
- `unlimited` maps to a documented native no-limit representation, or is rejected.
- A positive number is a concrete native limit.
- `0`, negative values, unknown sentinels, unknown keys and unsupported native options are
  invalid.

Every accepted field changes native configuration or has documented sentinel behaviour.
Unchecked `**kwargs` forwarding is forbidden. A non-default reasoning or thinking setting
that the pinned program cannot apply to the model fails visibly, never falling back to
another level.

## Lifecycle

**Construct.** Construction receives only definition-level values, such as the requested
version and checked settings. One adapter instance may serve concurrent episodes, so
anything holding an episode or Sandbox ID, a path, a token, an observed version or a native
session ID lives in method-local or session state, never on the instance. Construction
never inspects ambient agent homes, touches the network or changes process-global state.

**Check.** `validate_resources()` runs before any Sandbox exists. The base rejects every
optional resource; an adapter that supports resources checks Skills, each MCP transport and
field, built-in MCP names and native restrictions explicitly, raising
`AgentUnsupportedError` or a more specific error.

**Prepare.** After Task setup and before the agent's egress is sealed, `install()` verifies
or installs the pinned program, `install_resources()` stages only the effective resources,
and Orbit checks stdio MCP commands inside the Sandbox. Use only the provider-independent
`Sandbox` API, run agent-owned content as `Identity.AGENT`, and keep native configuration,
Skills, MCP files and state under the episode's `HarnessSession.home`. Never copy an ambient
agent home, an undeclared resource or a subscription profile into it.

**Launch.** `launch()` runs the program as the agent, routes every model call to
`session.gateway_url` with the episode token `session.token` in every authentication mode,
uses `session.model` as the model, writes evidence under the episode home, and returns
`AgentRun`, classifying known refusals and native limits as typed errors. Where the program
accepts only names it knows, it is told the name `native_model()` returns for the model,
which the RunLock records beside it; the Gateway still imposes `session.model`, so a Harness
never refuses a model. A prompt reaches the program as exact bytes, from a file through
stdin or a native prompt-file option where the CLI has one, never through an environment
variable or shell quoting; a prompt longer than the OS allows as an argument fails at launch
rather than being cut. Every invocation appends to one set of evidence logs and records its
prompt and requested session, and a result is read only from the current invocation's
output. The CLI starts from a non-login shell, so the program's environment is the image's
declared one.

A failed launch keeps the exit code and a bounded, redacted diagnostic from native error
events and stderr. A terminal native error is a failure even when the process exits zero;
a recovered transport error or a failed tool call does not invalidate a successful turn.
The Harness never creates, destroys or reopens egress on a Sandbox.

**Resume.** Resume is rejected unless an adapter implements it. Native resume uses the
exact `NativeContinuation`, the Harness and its native session ID, and requires a session
file the adapter recognizes by that ID in the Sandbox it is given. The instruction becomes
the session's next user message; `None` asks the agent to carry on, which a CLI receives as
a fixed recorded prompt. The session is the agent's files, so it continues in a
later episode that adopted the retained solver
([Episode protocol](episode-protocol.md#continuation)), whose RunLock records its own model,
settings and resources. [Validation rounds](episode-protocol.md#validation-rounds) and
[moves](episode-protocol.md#moves) are native resumes too, so one trajectory is one native
session across all turns, and a cut run reports its session with its timeout. Each Harness
declares the files in which its program keeps credentials (`Harness.credentials`), which
Orbit removes before a solver is saved or kept.

An adapter never uses a "latest session" selector, replays the transcript, copies a session
into another Sandbox or silently starts a new conversation. Where the program creates child
sessions, evidence selects the root session by its exact ID.

**Collect and parse.** `Harness.logs` declares, relative to the agent home, the files and
directories that hold the program's record of a run; the
[episode protocol](episode-protocol.md#evidence-capture) mirrors them, and the parser reads
the mirror, never the Sandbox. `parse_trajectory()` is pure Host-side code: identical bytes
give an identical [ATIF v2 trajectory](trace.md#atif-trajectory). It keeps valid events
before malformed or truncated input and reports bounded parse issues. A parser failure
leaves the episode outcome intact. Orbit records a minimal truthful trajectory with
`incomplete_reason: conversion_failed` and keeps the native logs. The logs share the
Sandbox's disk with the agent's work and must not fill it: where a program cannot be told to
leave out a growing record the parser never reads, the Harness empties that record in the
Sandbox once the program has written it.

A CLI trajectory is the native session's conversation in native order; stdout adds only
what the session lacks. A step takes the time its native record was written. The first
step of a model call carries the call's usage once, counted as the Gateway counts it, and
every step of the call names the provider's response ID where the native log records it,
which is how Orbit links steps to Gateway calls. What a native log does not record stays
absent, and the Harness's README says what that is. A child session becomes a subagent
trajectory only when the evidence identifies the call that spawned it; otherwise it stays
raw evidence with an `unlinked_subagent` issue, since a guessed link would misstate who
delegated what. Every agent-visible call form of the pinned program is preserved, and an MCP
call with no matching result is not recorded as a success.

## Resources

Task and Run resources form one deterministic union, in which an operator's resource
replaces the Task's of the same name; the Harness receives them resolved, never Host search
paths. Skills go only into the native episode-local discovery directory, MCP descriptors
become one strict native configuration, and a Harness with no MCP implementation rejects any
MCP declaration. `cua-desktop` is an opt-in built-in MCP server; its
`screenshot_max_dimension` caps the longest side of the screenshots it returns without
changing input coordinates. Its MCP-visible server metadata, ordered tool schemas and
successful result semantics are pinned to AgentsLastExam commit
`783b93ab969e0298014e4996c86d025302ee21ba`; its sandbox-local GUI backend may differ.

The Run can add the [web-search server](../../packages/orbit-run/README.md#web-search).
It exposes `web_search` and `web_fetch` as ordinary Streamable HTTP MCP tools. The episode
binds the Gateway URL and token at each boot. Only a resolved built-in receives them,
since an external server can have the same name. The RunLock records the service,
call limit and implementation digest. The live web contents can vary.

## Limits

- Gateway limits own model calls and provider-reported input, output and total tokens.
- Harness settings own native controls such as Claude Code's `max_turns`. Where the program
  has them, every Harness takes the context window it assumes for the model, the context
  size at which it compacts the conversation and the output-token ceiling it asks for as
  `context_window`, `auto_compact_threshold` and `max_output_tokens`, in tokens, so a Run
  sets them alike for any Harness. A program that places compaction relative to its window
  is given the threshold in its own terms, which needs `context_window`. Each README names
  the program's own settings and the limits it applies to them.
- Episode protocol timeouts own setup, agent and verify wall time.

An adapter never emulates a Gateway limit or hides a native one under a Gateway field, and
never parses Gateway refusals or classifies a provider's failures. The Gateway records the
limit that refused a call, and an agent phase that then fails ends `budget_exceeded`; one
whose program fails while the provider fails its calls ends `env_error`
([Episode protocol](episode-protocol.md#agent-or-oracle)). Adapters classify only their
native limits.

The Gateway does not pre-count input or reserve worst-case budgets. It completes the
current request, accounts provider-reported usage, and refuses the next request once a
ceiling is reached; input tokens include prompt-cache reads and writes, so caching cannot
keep an agent under a ceiling. It accounts every call the program makes, discovery and
compaction included, and drains a stream the client left early. A request is changed only
where its dialect requires it, and a request without an output ceiling is forwarded without
one. Each dialect's routes and changes are in the
[Gateway README](../../packages/orbit-run/src/orbit/run/gateway/README.md); keys and
endpoints follow [Security](security.md#3-provider-credentials-stay-on-the-host).

## Verification

A new adapter is complete when:

- its official documentation, release, settings, resource mechanisms and resume semantics
  have been researched, and the official program accepts the generated configuration;
- `AutonomousHarnessConformance` passes, and a `CliHarness` adapter also passes the shared
  suite in `tests/conformance/test_shipped_autonomous_harnesses.py`;
- unknown settings and unsupported resources fail before provisioning, and concurrent
  episodes have distinct paths, configuration, logs and native state;
- every model request uses the Gateway session, and every tool the provider runs on its own
  side that can reach the network is off unless `HarnessSession.provider_web_tools` allows
  it; the README names each one;
- preset, settings, resources, versions, limits and termination are in provenance;
- behaviour that depends on the model passes a separately marked live test with the pinned
  program, a real model and the selected authentication path: a Skill plus MCP Task, a
  tool-surface smoke Task, a launch followed by two native resumes in one Sandbox, and an
  independent audit that transport evidence, ATIF, native evidence, artifacts, verifier and
  RunLock agree.

A scripted probe, fake Harness, oracle or agent-authored receipt may test plumbing but
cannot pass that live gate; every claimed tool pass needs an observed call and result in the
collected evidence.
