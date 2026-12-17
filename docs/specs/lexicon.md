# Lexicon

Normative. Every term below has exactly one meaning.

| Term | Definition | Never |
|---|---|---|
| **Sandbox** | An isolated execution instance supplied for one episode. | never called an Environment |
| **Provider** | A backend adapter that turns a SandboxRequest into a Sandbox holding the guarantees of [the Provider contract](sandbox-image.md#provider-contract), or refuses it before any Task code runs. | not a model vendor or Task-selected setting |
| **Fleet** | The machines one control plane pools, and the control plane that places Sandboxes on them; [Fleet](fleet.md). | not a warm pool: it starts no Sandbox before a request |
| **Node** | One machine that offers its Sandbox capacity to the Fleet. | not the Host that runs a Run and its Gateway, nor a Sandbox node |
| **Sandbox node** | One of the machines a Sandbox spans (`nodes`), numbered from 0; [Nodes](task-authoring.md#nodes). | never a Fleet Node |
| **Node agent** | The process on a Node that registers it, drives its leaves and holds its Sandboxes' leases. | never a scheduler: it creates only what the control plane granted |
| **FleetProvider** | The scheduler through which a Run's Sandboxes run on the Fleet (`fleet`). | not a Node's leaf |
| **Leaf** | A Provider that starts and drives the final Sandbox itself, locally or in an allocation it requests. | never places the request with another Orbit Provider |
| **Station** | A machine the Host reaches over SSH as its administrator, such as the user's own computer, on which the station Provider runs Sandboxes in Lanes and which `orbit station uninstall` leaves as it was. | not a Fleet Node: no node agent serves it, and only the Runs that use it reach it |
| **Lane** | One Sandbox on a Station: an account of the machine for it alone, made for it and removed with it unless kept, or, where the system breaks under that, one the Station keeps and puts back as it was, with its own desktop session and a share of the machine's resources. | never two Sandboxes' at once, nor holding what an earlier Sandbox left |
| **Scheduler** | A Provider that places Sandboxes on machines it manages, where leaves start them, such as `fleet` or `daytona`. | never one of its own leaves, and never told by a Run which leaves to use |
| **Provider id** | The name by which a Run's `sandbox.providers`, a Node and a capability profile know a Provider, such as `docker:gvisor`. | not the prefix of its handles, which is `docker` for every Docker runtime |
| **Capability profile** | One real combination of capabilities a leaf can start under its provider id, which one rule compares with a Sandbox's needs wherever a Provider or Node is chosen; [Provider selection](sandbox-image.md#provider-selection). | not independent lists of systems and architectures |
| **Container feature** | A kernel feature from a closed set, such as `perf` or `mount`, that a container Sandbox gets only when its Task names it; [Container features](task-authoring.md#container-features). | never a Provider or runtime a Task names, and never asked of a VM |
| **Model provider** | The vendor whose API the Gateway or a Judge calls, named by `gateway.provider` or a Judge's `provider`. | never a Sandbox Provider |
| **Episode protocol** | The administration layer that turns one Task into one Episode: provision, setup, agent, validation rounds where given, verify, teardown; [Episode protocol](episode-protocol.md). | not selected or replaced by a Task |
| **Task folder** | The complete self-contained authored source of a Task: `task.toml`, instruction, environment, tests, and optional validation, calibration cases and agent resources. | not dependent on a sibling Task, a shared domain image or a repository Kit |
| **Task id** | `[task].name`, `org/name`, unique in its collection; in Orbit's form each part is a lowercase slug. | never parsed into a folder path |
| **Environment** | The Task's definition of the machine the agent starts on: `[environment]` and `environment/`. | never a Sandbox or the episode protocol |
| **Task source digest** | A digest of the Task folder's paths, bytes, executable bits and link targets, without its [asset roots](task-assets.md) and generated state. | not a hash of `task.toml` alone or of asset bytes |
| **TaskSpec** | The frozen, serializable specification of one Task: its checked `task.toml` and its instruction. | not the folder on disk |
| **Task operating system** | `linux` (default), `windows` or `macos`; it selects path and stage-entry semantics and must match the image. | not a Provider name inferred from an image tag |
| **Task** | One self-contained Task folder bound to its TaskSpec. | not a collection or loader |
| **Task collection** | A directory or source holding several independent Task folders for selection. | not a Task or an execution contract |
| **Image declaration** | A solver's or separate verifier's image as its Task folder states it: an image used directly, a Dockerfile, or a VM build script on a base; [Source selection](sandbox-image.md#source-selection-and-identity). | not a Provider selection or build flag |
| **Task image** | The container or VM image prepared from a Task's image declaration. | not a base shared between Tasks |
| **Prepared Task image** | The immutable, kind-aware output of preparation that a Sandbox request consumes. | not mutable Sandbox state |
| **Orbit base image** | An Ubuntu container, Ubuntu VM disk or Windows VM disk that meets the [image contract](sandbox-image.md) for Tasks to build on; Orbit adds the guest service when it prepares an image. | not a domain image or Task-specific dependency bundle |
| **VM builder** | Orbit's versioned image that edits VM disks offline, such as to install the framework into one. | not the temporary VM a Task's build script runs in |
| **Task assets** | Optional ignored files in a Task's [asset roots](task-assets.md), synchronized explicitly with a Hugging Face dataset; to the runtime, ordinary stage files. | not a configuration declaration or an implicit runtime download |
| **Setup** | Trusted framework-controlled Task work that creates per-episode state after the Task image starts. | not package installation, fixed compilation or fixed input download |
| **Framework Verification Library** (`orbit_verify`) | The engine-owned Python package staged for verification: optional checks, Judges that return data, and atomic result writing. | not a repository Kit, Host verification service or plugin |
| **Judge Invocation** | One attributable LLM or agent Judge execution with its configuration, attempts, usage, verdict and evidence. | not a Task configuration declaration or reusable profile |
| **Calibration case** | A known final state and the scores the Task's verifier must give it: the reference solution, `solution`, or a further `[[calibration]]` entry's directory; [calibration](task-authoring.md#calibration). | not an evaluated agent's Episode; its expectation never scores one |
| **Validation round** | One run of the stage that validates, `validation/` or else `tests/`, on what an agent's turn submitted, whose result the agent receives as its next turn begins; [Validation rounds](episode-protocol.md#validation-rounds). In specs, "validation" names these rounds alone. | never the final run of `tests/`, nor calibration's validation check, which no turn follows |
| **Submission** | The state an agent's turn leaves when the agent ends it normally, which a validation round or, last, `tests/` scores. | never the state of a turn that its time, a limit or a failure cut, nor a command the agent runs |
| **Move** | Saving a solver whose Sandbox's deadline cuts the agent's turn and booting it again from that snapshot, the turn going on in the same native session; [Moves](episode-protocol.md#moves). | never a turn's end or the agent's stop |
| **Hand-off** | A move whose next solver boots only in a later process, as when a batch job's wall time ends, where the same episode goes on; [Moves](episode-protocol.md#moves). | not `--continue-from`, which begins another episode |
| **Segment** | One solver Sandbox the agent worked in: the first, one booted for the next turn, or one the solver moved to; the result lists each. | not a turn, which may span several |
| **Verification Result** | The verifier's `reward.json`, with an optional complete `verification.json`; only `reward` has scoring semantics; [Result](verification.md#result). | not the Episode Result or solver trajectory |
| **Artifact snapshot** | Immutable file and directory evidence of the declared artifacts, captured after the solver stops and before verification, with each source path, its path below the start directory when declared relative, type, mode and content identity. | not post-verifier bytes or an implicit workspace copy |
| **Separate verifier** | A new verifier Sandbox of the solver's image, a Task-local verifier build or an external image, given the declared artifacts as copies or as views of their volumes. | not a second setup run or a copy of the whole solver filesystem |
| **Volume** | An artifact directory a Provider mounts as a filesystem of its own from the solver's start, which the solver's snapshot keeps and every Sandbox it serves mounts a view of; [Volumes](task-authoring.md#volumes). | not a Task field |
| **Snapshot verifier** | A new verifier Sandbox booted from a snapshot of its stopped solver (`environment_mode = "snapshot"`). | not a separate verifier: it boots from a snapshot, not an image, and restores no artifacts |
| **Retained sandbox** | An Orbit-managed Sandbox kept after its episode with a durable handle and cleanup command: sanitized where run policy requests `keep`, for reverification and continuation, or as a failed verifier stage left it, for a person to debug. | not Task-controlled, nor an unmanaged leaked container |
| **Sandbox snapshot** | A solver's sanitized disk saved with a Provider handle, for run policy's `snapshot` or for a snapshot verifier, validation round, move or validation check to boot from. | not an Artifact snapshot; holds no running process |
| **Episode** | One complete administration of one selected Task by one agent. | not a trial or job |
| **Run** | One batch invocation of Episodes plus its Run Status Projection. | — |
| **Episode job** | One batch job of a cluster's workload manager that runs one Episode, or the part of it its wall time allows, as that Episode's Host. | not a Sandbox, an allocation that only holds Sandboxes, or a retry |
| **Harness** | The adapter binding an agent program to Orbit. An Autonomous Harness owns its loop; a Policy Harness drives a framework-owned Task environment. | not an agent identity or Task setting |
| **CLI Harness** | An Autonomous Harness that runs one pinned native command-line agent through `CliHarness`. | not a wrapper for arbitrary commands |
| **Harness Preset** | Complete version-controlled configuration selected automatically for one Harness. | not an implicit constructor default |
| **Skill Source** | An operator's explicitly declared local directory holding one Skill or a collection of Skills. | never ambient Host agent state |
| **MCP Server** | A checked stdio or Streamable HTTP server definition made available to an agent. | not a vendor-native config file |
| **Effective Agent Resources** | The Task's Skills and MCP servers together with the preset's, Run's and CLI's, which replace a Task's of the same name. | never ambient configuration |
| **CUA Desktop MCP** (`cua-desktop`) | Orbit's built-in screen-control MCP server, selected at Run level. | not selected by a Task or injected by an image |
| **Desktop resolution** | The size, in logical pixels, that every Sandbox's desktop starts at, set by the Run's `desktop_resolution`; [Desktop resolution](sandbox-image.md#desktop-resolution). | never part of an image's identity, nor the size of an agent's screenshots |
| **Native Continuation** | One Harness's exact native agent session, by its native ID, resumed wherever its files are. | not Run resume, transcript replay, or a copy of the session |
| **Limit Termination** | The recorded layer, limit, configured value and cause that stopped an Episode. | not an untyped process exit |
| **GuestServer** (`orbit-guestd`) | The in-Sandbox service through which execution, file transfer and observation flow. | never Provider-specific |
| **Gateway** | The Host-side service through which solver model traffic is controlled, metered, credentialed and recorded. | Judge traffic is attributed separately from solver traffic |
| **ATIF Trajectory** | The Harbor ATIF document of the complete ordered agent-visible interaction Orbit can observe; [ATIF trajectory](trace.md#atif-trajectory). | not setup, verification internals, or a native transcript |
| **Transport Trace** | The append-only Gateway record of solver model calls, refusals and accounting. | not full conversation storage |
| **Execution Trace** | The append-only record of framework phases, commands, Task-stage output, policies and diagnostics. | not agent-owned tool activity |
| **Episode Result** | The sole terminal outcome of an Episode: status, rewards when verified, stats, failure, phase timing and timestamps. | not a scalar reward |
| **Blob** | An immutable episode-local content-addressed payload referenced by path, media type, size and digest. | not short inline text or a Task artifact |
| **Native Log** | A Harness's own record of a run, mirrored to the Host while the agent runs and parsed into the trajectory. | not canonical while unparsed, and not a Task artifact |
| **Run Status Projection** | The rebuildable Run-level view of each Episode's state, rewards and failure. | not an Episode evidence store |
| **RunLock** | The provenance record, RunLock schema 3, binding a result to its declaration, prepared image, observed Provider, Task, data, agent, framework and effective configuration. | not a qcow2 byte-hash cache |
| **Workspace** | The image-declared agent home; a relative path in `task.toml` starts at `[agent].workdir` below it. | not a repository or fixed framework directory layout |
