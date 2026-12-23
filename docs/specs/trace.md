# Unified episode logging

An episode keeps six canonical records. A fact has one authoritative home; other files carry
only stable identifiers, references or small run-level projections.

| Artifact | Owns | Does not own |
|---|---|---|
| `trajectory.json` | agent-visible messages, reasoning actually exposed, tool calls and results, images, audio, subagents | setup and verify commands, rewards |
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

`trajectory.json` is a Harbor ATIF v1.8 document, checked against that schema before it
atomically replaces the previous one. Step IDs start at 1 and are contiguous. The first
user message records the [first prompt](episode-protocol.md#agent-or-oracle) as sent,
including any prefix, suffix and appended run information. Each later turn's prompt is a
user message of the same native session, so one trajectory covers every turn. Native tool-use
and result events form one agent step, and every observation's `source_call_id` resolves to
a tool call in that step. A call that a tool's own program made, rather than a model, is a
separate agent step with `llm_call_count: 0`, so no export treats it as sampled output.

Orbit's extensions live under `extra.orbit`:

- `native_event_ids`, `transport_call_ids`: native identities, and the Gateway calls
  linked to them;
- `attachments`: non-image BlobRefs; `mcp`: the logical MCP server and tool;
- `caller`: on a call a tool's program made, the call that ran the program;
- `normalized_action` records an environment action or a desktop action parsed from MCP.
  A policy records whether the action succeeded and explains rejected or skipped actions.
  For one model call that expands to several inputs, `normalized_actions` preserves
  their order. The original name, ID and arguments stay in the ATIF tool call.
- `automatic`: a screenshot supplied by a policy's protocol. An initial frame has
  `llm_call_count: 0` and consumes no action step. Later frames share the decision
  that requested them, including its public text and provider response ID where available;
- `incomplete`, `incomplete_reason`: a valid prefix after `agent_interrupted`,
  `collection_failed`, or `conversion_failed` when the parser raised;
- `parse_issues`: records, each with a `reason`, of evidence the parser could not convert;
- `validation_round`, `moved`: on the user step where a validation round's next turn, or a
  [moved](episode-protocol.md#moves) turn, begins;
- `resumed_from`: in an episode that continues an earlier one, the earlier episode and
  trajectory, and `native_steps`, the session's steps before this episode. Such an episode
  records only its own part of the session.

The policy records the rendered prompt and the available `agent.tool_definitions`
once. Its settings belong in the RunLock. A screenshot records the pixels supplied
to the policy after cropping and resizing, so a reader can recover the visible
image without a second copy of the desktop. A change in context is a system step
using [Harbor's ATIF context convention](https://github.com/harbor-framework/harbor/blob/main/rfcs/0001-trajectory-format.md#vii-context-management-convention)
in `extra.context_management`. A `pruning`/`truncate` step lists the affected
observation step IDs in `extra.orbit.removed_image_steps`. Only their images leave
the active context. A `compaction`/`replace` step supplies the new prefix in its
observation. Retained turns follow it as `is_copied_context` steps without new
inferences, metrics or evicted images. Readers must exclude copies from action targets.

A policy summary has its own Gateway link. A provider boundary within a response
follows that decision and consumes no separate Gateway call. This ordering keeps
the new summary out of the request that produced it. An opaque replacement cannot
supply a readable prefix. Earlier steps remain available for audit.

Images and audio are ATIF media parts whose `source.path` is episode-relative; their bytes
stay in `blobs/`, never inline base64. Subagents are embedded `subagent_trajectories` with
unique `trajectory_id` values, referenced from the spawning call's result; the root's
`parse_issues` cover the whole tree. Token IDs, masks, log probabilities and other training
fields are written only from exact observed evidence: Orbit never retokenizes text or
invents missing fields.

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
- `replay`: the original call ID, request digest, reason and `charged=false`;
- `trajectory_link`: call ID, trajectory ID and ATIF step ID.

An agent's retries are never counted twice. Only a successful response, a stream that
reached its dialect's terminal event without an in-band error, or a Gateway refusal is
replayed to a retry of the same request; after a provider error the retry is a new `call`,
and so is a retry of a call the provider has not answered once that call's client has gone.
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
its round. Its trajectory is `validation/<round>/trajectory.json`. The episode's own
`trajectory.json` still includes the interrupted turn.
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
runs only the missing episodes. Dirty assets disable reuse. A reused result must pass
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
  trajectory.json    # its evidence, when produced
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
- `transport_payloads = "debug"` retains redacted request and response payloads
  under `logs/gateway/` for diagnostics. Inline media repeat in those payloads.
  The [desktop decision reader](../../packages/orbit-run/src/orbit/run/harnesses/computer_use/README.md#decision-context)
  uses only ATIF and its media files.
- `token_data = "exact"` accepts only a non-streaming response's `orbit_token_data` object of
  observed token data, which moves into the linked agent step. A system summary
  cannot carry ATIF metrics, so its tokens stay under `logs/gateway/tokens/`.
  Malformed agent evidence fails conversion and stays there as well.

## Verification result

`verification.json` keeps the complete Task-authored result; only `reward` becomes an
episode reward. `llm-judge.jsonl` and `agent-judge.jsonl` sit beside it and are collected
even after failure. An Agent Judge produces no ATIF trajectory. Each validation round keeps
the same files in `validation/<round>/`, with the trajectory its verifier received and
the feedback the agent was shown. See [Verification](verification.md).

## Interoperability

Harbor consumes `trajectory.json` directly with the complete reward map. The Prime Verifiers
export carries messages, tools, direct subagents, linked model calls, timings and every
named reward, and raises on audio, which its schema cannot represent. The Prime-RL export
requires exact token data and raises `IncompleteTrainingDataError` without it. A destination
that takes one number needs a caller-supplied aggregation. Schema parity with Harbor is
checked by `tests/conformance/test_harbor_atif.py`.
