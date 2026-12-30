# Unified episode logging

An episode keeps six canonical records. A fact has one authoritative home; other files carry
only stable identifiers, references or small run-level projections.

| Artifact | Owns | Does not own |
|---|---|---|
| `trajectory.jsonl` | agent-visible messages, reasoning actually exposed, tool calls and results, images, audio, subagents | setup and verify commands, rewards |
| `trace.transport.jsonl` | Gateway calls in every authentication mode (Judge calls marked `purpose: judge`), retries, refusals, token usage, call-to-step links | conversation messages |
| `trace.execution.jsonl` | framework phases, Task and framework commands, their output, policy, cleanup failures | agent-owned tool calls, rewards |
| `result.json` | terminal status, every named reward, failure, phase timings, the agent's native continuation, its validation rounds, the solver Sandboxes it worked in, a kept one replaced by its snapshot once `orbit sandbox save` saves it | conversation, provenance |
| `verification.json` | the complete Task-authored result | terminal status, solver trajectory |
| `lock.json` | immutable provenance and enforced termination limits | live run state |

Records carry no compatibility guarantee across engine commits: a record is read by the
engine commit its RunLock records (`framework.commit`), and one whose shape the reading
engine does not accept is refused rather than reinterpreted with values that were never
observed.

## ATIF trajectory

Orbit atomically publishes a single [ATIF v2.0][atif] trajectories document as
`trajectory.jsonl`. A `meta` record identifies the version and document type. Each
`trajectory` record precedes its `step` records. The root comes first. Each child names
its parent trajectory, spawning step and action. Step IDs start at 1 in each trajectory.
Action IDs are unique within a trajectory. When a CLI reuses an ID, Orbit scopes it to
its step and preserves the original as `native_action_id`.

[atif]: https://github.com/harbor-framework/atif/blob/main/spec/v2.0/SPEC.md

The first user step holds the [first prompt](episode-protocol.md#agent-or-oracle) as
sent. Later prompts in the same session stay in order. `content` contains typed parts,
including reasoning and, where interleaving is known, action markers. Each entry in
`actions` keeps the native tool name, arguments, output parts and reported failure.
A missing result has no output or success flag. A deterministic script dispatch is a
system step. Its action names the enclosing call through `parent_action_id`.

`action.canonical` adds cross-Harness semantics such as `shell_command`, `file_read` or
`subagent` when known. MCP provenance lives at `canonical.mcp`. An unknown tool keeps
its original evidence. Media parts refer to immutable bytes by episode-relative
`source.uri`, `digest` and `size_bytes`. Token IDs, masks and log probabilities require
observed evidence. `event_ids` identifies native records. A Gateway link names the
trajectory and step that own the call, including in child sessions. Only successful
agent calls qualify. Ambiguous response IDs stay unlinked with a parse issue.

`step.compaction` records context changes. `replace` removes the selected steps and
puts the summary first in the active context. `truncate` drops whole steps and
`append` adds a summary at the end. `orbit:remove_images` removes image parts
from active content and action outputs, leaving the original steps and blobs intact.
Inclusive ranges refer to preceding original step IDs. Replay preserves current context order.
A replacement can target a newer summary that precedes older retained turns in the
active context. Disjoint ranges are truncated before replacing the range at the head.
Only the summary step owns any separate inference. A boundary returned inside an agent
response follows that decision and affects its successor. Unknown boundaries, opaque
summaries and missing replacement ranges prevent exact replay.

Desktop policies and the built-in desktop MCP server share the same action vocabulary.
The ATIF canonical catalog has no desktop primitive. A canonical `extension` with
namespace `orbit:desktop` holds the normalized action, including
coordinates on the inclusive 0–1000 grid and durations in milliseconds. A single tool
call can expand into several ordered actions under `canonical.multi.actions`. Its
original arguments, outcome and final image stay on the enclosing action. The initial
screen is a system image without an invented tool call. The rendered prompt and
`trajectory.agent.tools` each appear once before the first decision.

Orbit-specific evidence uses `extensions["orbit:trace"]`. This includes
`attachments`, `transport_call_ids`, `native_tool` and `native_action_id`.
Root `parse_issues` describe unconverted evidence.
`incomplete_reason` distinguishes `agent_interrupted`, `collection_failed` and
`conversion_failed`. The Host marks the root user step that delivers round N's feedback with
`validation_round: N` by matching the prompt it sent, in order. This lets a verifier
identify the start of the next turn even if an agent quotes the feedback. A prompt
that resumes a [move](episode-protocol.md#moves) carries `moved`. A continuing episode records
only its own segment. Its `resumed_from` names the earlier episode and trajectory and
gives the number of preceding `native_steps` when known.

## Transport trace

The Gateway writes `trace.transport.jsonl`, and the episode adds the `trajectory_link`
lines once the trajectory is converted. Every line has `schema_version`, a monotonic `seq`,
a timestamp, the episode ID and one of:

- `call`: `call_id`, model, request and response digests, provider response ID, token
  usage, stop reason, latency and a `forwarded`, `failed` or `refused` disposition.
  `input_tokens` counts every input token, and `cache_read_tokens` and `cache_write_tokens`
  how many of them the prompt cache served or stored. A refused call's `refusal_limit` names
  the ceiling or policy that refused it, or `session_suspended` for a call made while its
  session was closed. A failed call's `upstream_error` says how the provider failed it
  (`overloaded`, `rate_limited`, `server_error`, `unreachable` or `quota`);
- `web_tool`: built-in search service, tool, request digest, successful result digest,
  latency, upstream status when available and disposition. The two tools share a separate
  allowance across the episode. Each dispatched request spends one call even on failure
  because the service may bill it. They do not contribute to model calls or tokens;
- `replay`: the original call ID, request digest, reason and `charged=false`;
- `trajectory_link`: call ID, trajectory ID and ATIF step ID.

The Gateway replays a successful model response or a refusal when the agent retries
the same request. A stream succeeds when it reaches its dialect's terminal event without
an in-band error. After a provider error, or when the client disconnects before the
provider answers, the retry is a new `call`.
The Gateway itself retries an agent's call the provider failed, briefly and before anything
reached the client
([Gateway README](../../packages/orbit-run/src/orbit/run/gateway/README.md#provider-failures)).
A call the provider failed does not count toward `max_model_calls`, since it gave the agent
nothing; every call's tokens count. Records hold digests and accounting, not request or
response bodies. Subscription calls take the same path. Orbit records tokens and calls,
never price.

## Execution trace

`trace.execution.jsonl` is the chronological diagnostics channel for Orbit and Task stages,
written through one `orbit.execution` logger bound to the current episode, phase and
component. Task scripts do not write it: the guest protocol captures their output as it
comes. Its event kinds are `phase_started`, `phase_finished`, `command_started`,
`command_finished`, `policy_applied`, `log`, `failure` and `partial_output_recovered`.
Agent-owned tool calls belong only in ATIF.

Large command output becomes a text BlobRef. Credentials, tokens, configured secrets and the
credential variables of the Task and of the Run, MCP headers included, are redacted before
text reaches disk; mirrored native logs are redacted when the agent stops, before
conversion. A binary native log, such as a session database, cannot be redacted; native logs
are kept only as [Retention](#retention) says. A timed-out command's
process group is killed and its output kept with `complete=false`. A torn JSONL suffix is
reported, never silently repaired.

## Blobs

External payloads are stored at
`blobs/<image|audio|video|document|text|binary>/sha256-<digest>[.<extension>]`. The
reference owns path, MIME type, size, SHA-256 and completeness. Identical bytes deduplicate
within the episode, and canonical JSON never embeds base64.

## Result and run status

`result.json` is the episode's terminal truth. A completed result has rewards, `tests/`'s
finite `reward`, unless its Run skipped verification, and no failure. A failed result has
failure information, and rewards exactly when verification still completed after the agent
[stopped early](episode-protocol.md#agent-or-oracle). Orbit supplies no aggregation policy.
Where a result becomes one number, as in an export for training, the agent's own outcome
without rewards, such as `memory_exhausted`, counts as zero, since the agent failed the
Task; any other result without rewards, such as an `env_error` or a `task_error`, has no
score. For example, a verifier timeout leaves the episode unscored. A result whose Run
[skipped verification](episode-protocol.md#verify) has no score either, whatever its
status: it has no rewards and records `verification_skipped`.

Orbit rejects a score if the Task's content digest at scoring differs from the one
recorded at load time. Keep the Task checkout unchanged throughout a Run.
An ignored Task directory absent from the recorded Git commit is uncommitted, even
when Git reports a clean working tree. A reader cannot retrieve it from that revision.

`validation_rounds` lists each [validation round](episode-protocol.md#validation-rounds):
its status, reward, failure, times and the feedback file the agent was shown.
When an interrupted turn leaves a previous submission to score, `scored_round` names
its round. Its trajectory is `validation/<round>/trajectory.jsonl`. The episode's own
`trajectory.jsonl` still includes the interrupted turn.
`segments` lists each solver Sandbox the agent worked in, since each turn after a round or a
[move](episode-protocol.md#moves) runs in a new one, with how it began, its allocation, the
snapshot it booted from and the agent's time it spent; time between segments is no one's.
An episode handed to another process has one result, written by the process that ends it.
`progress.json` beside it is a projection the episode rewrites as it goes, so that it
outlives the process running it.

`runs/<run>/ledger.db` is a rebuildable run-level projection of each episode's state. On a
cluster only the Run's dispatcher writes it, since SQLite's write-ahead log does not hold
across machines. On reopen, stale queued or running rows become interrupted. A resumed Run
reuses an episode's completed result only when its Task, assets, image, agent and
`RunConfig.reuse_hash` match; that hash leaves out the scheduling settings `episodes`,
`concurrency`, `episode_retries` and `resume`, and the credential choices
`agent.authentication` and `verification.agent.authentication`, which the RunLock records.
A resumed Run with a larger count, or that switches between a subscription and an API key,
runs only the missing episodes. Clean [assets](task-assets.md) match by the contents used by this Task across dataset commits. Dirty assets disable reuse. A reused result must pass
the same `--require-reportable` check as a new one.

`episode_retries` (`--episode-retries N`) sets additional attempts for an incomplete
episode, each in fresh Sandboxes with a new Gateway session and trajectory, keeping the
episode ID and seed. Only `completed` stops retries, a zero score included. `timeout`,
`budget_exceeded`, `memory_exhausted`, `storage_exhausted` and `refused` are terminal,
since another attempt would grant a fresh limit or override the agent's decision; so is a
Judge infrastructure failure. With retries enabled, a failed attempt destroys its
Sandboxes whatever retention asked, except one a failed verifier stage kept for debugging.

```text
runs/<run>/<episode>/
  result.json        # the last attempt; only this result counts
  progress.json      # how far the same attempt got
  lock.json          # its provenance
  trajectory.jsonl    # its evidence, when produced
  validation/1/      # each validation round's result, feedback and Judge logs
  attempts/1/        # an attempt a later retry replaced, with its complete records
```

Consumers enumerate immediate episode directories (`*/result.json`); archived attempts are
never additional samples. The same layout applies to calibration and reverification.

## Retention

```toml
[logging]
native_logs = "minimal"        # or "debug"
transport_payloads = "digests" # or "debug"
token_data = "none"            # or "exact"
```

- `native_logs = "minimal"` deletes the mirrored Harness logs after a complete conversion,
  whatever parse issues it reports, so a run whose native logs matter asks for `debug`. A
  failed or interrupted conversion keeps them.
- `transport_payloads = "debug"` may keep provider payloads under `logs/gateway/`.
- `token_data = "exact"` accepts only a non-streaming response's `orbit_token_data` object of
  observed token data. Orbit removes a linked file from `logs/gateway/tokens/` only
  after publishing the final trajectory and its links. Unmatched or ambiguous files
  stay there, as do all files if conversion or publication fails.

## Verification result

`verification.json` keeps the complete Task-authored result; only `reward` becomes an
episode reward. `llm-judge.jsonl` and `agent-judge.jsonl` sit beside it and are collected
even after failure. An Agent Judge produces no ATIF trajectory. Each validation round keeps
the same files in `validation/<round>/`, with the trajectory its verifier received and
the feedback the agent was shown. See [Verification](verification.md).

## Interoperability

The Harbor export returns ATIF v2 JSONL bytes. Rewards travel separately as a complete
map. The [conformance test](../../tests/conformance/test_harbor_atif.py) reads the file
with the official ATIF SDK and Orbit's standalone verifier. The Prime Verifiers export
carries messages, tools, subagents, linked calls, timings and rewards. It rejects audio.
The Prime-RL export requires observed prompt and completion tokens with one log
probability per completion token. Its loss mask must select exactly the completion
positions. Missing or misaligned evidence raises `IncompleteTrainingDataError`.
A destination that takes one number needs a caller-supplied aggregation.
