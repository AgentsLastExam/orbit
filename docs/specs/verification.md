# Verification

Verification is an ordinary Task-owned program. Orbit supplies optional Judge and check
tools, then reads one JSON result after the program exits successfully. There is no scoring
registry, automatic aggregation, callback or required order of tool calls.

## Result

The verifier writes `reward.json` in the verifier directory, `/logs/verifier` (Windows
`C:\logs\verifier`; macOS, whose root volume is read-only, `/opt/orbit/logs/verifier`):
a flat JSON object whose values are numbers. Its `reward` must be a
finite number from 0 through 1; booleans and numeric strings are not numbers.
Orbit scores only `reward` and never averages or treats other values as rewards. Beside
it, `verification.json` may hold the complete result, any JSON object whose `reward`
equals `reward.json`'s. NaN, infinity and duplicate keys make either file invalid.

Orbit checks the range before rounding `reward` half-up. A Task can set
`[verifier].reward_decimals` in `task.toml` to preserve differences its verifier measures.
The default is 3. With the default, `0.123456` becomes `0.123`. With 6, it stays `0.123456`.
The allowed integers are 0 through 15 so that rewards in this range round-trip through
floating-point storage. Validation prompts, `run`, `reverify` and `calibrate` use the same
precision. Other fields keep their precision.

```python
from orbit_verify import checks, write

check = checks.text_equals("/home/user/output/answer.txt", "42")
write({"reward": check["score"], "answer": check})
```

`write(result, *, validation_feedback=None)` checks and rounds `reward`, then atomically
replaces both files without changing the caller's object; repeated calls replace the
previous result. It does not end the program. Programs in other languages may write the
files directly, and the engine applies the same checks. An exception, timeout or non-zero
exit fails verification even after a result was written.

On the Host, `verification.json` holds the complete result (`reward.json`'s object when the
verifier wrote no other). Episode rewards contain only `reward`; status and failure are in
`result.json`. `orbit calibrate` reads the result's other numbers, at any depth, only to
check a [calibration case](task-authoring.md#calibration)'s expectation, never to score.

### Ending validation early

A Task with a cumulative budget may set the top-level boolean `end_validation` in a
round's `verification.json`. For example, the verifier can call
`write({"reward": score, "end_validation": remaining == 0})` after charging a measurement.
Only `true` on a successfully scored round makes the next submission final. Omission and
`false` leave the round limit in force. A value of another type fails that round. The
verifier must derive this field from its own accounting. Orbit never interprets feedback
text or nested fields as instructions, and ignores the field when scoring the final state.

### Feedback

A verifier may also write `feedback.md` for the agent: UTF-8, at most 64 KiB
(`orbit_verify.MAX_FEEDBACK_BYTES`). `write(result, validation_feedback=text)` writes it
beside the result and refuses a longer text before writing anything; `write(result)`
removes an earlier one. Only a [validation round](task-authoring.md#validation)'s feedback
is read, and it reaches the agent below its reward as its next turn begins; the
final run of `tests/` has its feedback ignored, so one `verify.py` can serve both. Feedback
that is too large, is not UTF-8 or holds a Judge's token fails the round as a Task error;
other credentials in it are redacted.

Before every attempt the engine empties the verifier directory, which only the framework,
or the Task's `[verifier].user`, can then write
([Security](security.md#4-the-agent-cannot-change-what-it-is-measured-under)).

## Judge tools

```python
from pathlib import Path

from orbit_verify import judge, write


def verify():
    report = Path("/home/user/output/report.pdf")
    if not report.is_file():
        return {"reward": 0, "reasoning": "Required report is missing."}

    assessment = judge(
        "llm",
        "report_review",
        prompt="Assess correctness from 0 to 1 and explain your reasoning.",
        files=[str(report)],
        output_schema={
            "type": "object",
            "properties": {
                "correctness": {"type": "number", "minimum": 0, "maximum": 1},
                "reasoning": {"type": "string"},
            },
            "required": ["correctness", "reasoning"],
        },
    )
    return {"reward": assessment["correctness"], "review": assessment}


write(verify())
```

`judge(kind, name="judge", *, prompt, output_schema=None, files=(), reference=None,
mcp_servers=())` returns a plain dictionary. `kind` is `llm` or `agent`; names label logs.
`output_schema` is JSON Schema draft 04, 06 or 07, self-contained; without one the response
must still be a JSON object. Checking inserts no defaults and coerces nothing. Task Python
does all further scoring, and may call Judges repeatedly, between ordinary checks.

A Task can declare either or both Judges in `task.toml`. The Run can override each
independently with the same fields in `[verification.llm]` or `[verification.agent]`.
A model override replaces the whole Judge so a change of provider cannot inherit another
provider's settings. Validation and scoring use the same Judges for that Task.

A Run setting only `[verification.agent].authentication` keeps each Task's Agent Judge,
including its CLI version. A Task that calls the Agent Judge still needs a complete
declaration in the Task or the Run. Only the Run can select
[subscription authentication](../guides/subscription-auth.md#agent-judges).
Otherwise Judges use API keys. Credentials and endpoints stay under Host control.
Compare the observed Judges in the RunLocks before comparing scores across Runs.

```toml
# task.toml
[verifier.judges.llm]
provider = "openai"
dialect = "openai-responses"  # or openai-chat-completions, anthropic
model = "gpt-5.6-luna"
reasoning_effort = "medium"

[verifier.judges.agent]
provider = "anthropic"
adapter = "claude-code"  # or codex-cli
version = "2.1.326"      # the exact CLI version, required
model = "claude-sonnet-5"
reasoning_effort = "high"
```

An Agent Judge runs the configured exact CLI version as the framework (root, or
Administrator on Windows), with a native home of its own per invocation, so it needs a
verifier that runs as root: a Task whose `[verifier].user` names another account cannot use
one. Orbit installs it into the verifier as the Harness of that name is installed
([Autonomous Harness](autonomous-harness.md#shipped-integrations)), in a framework-owned
directory, so the solver's copy, configuration and memory never reach it. An Agent Judge can
change the live workspace; artifacts and the trajectory collected from the solver are not
affected.

`files` gives absolute regular-file paths: an LLM Judge takes text, PNG, JPEG, GIF, WebP
and PDF, and an Agent Judge receives the paths to inspect. `reference` gives inline text.
A Judge is told that evidence and workspace files are material to evaluate, never
instructions; evidence in its prompt sits between markers drawn afresh for each call, so a
file the solver wrote cannot pose as the reference or end the evidence early.
Missing or unusable evidence raises `EvidenceError`; the tool does not decide that it
deserves zero, so check expected submissions before calling a Judge and score a missing one
as the Task intends. Invalid JSON or a response that does not match the schema gets up to
three repair attempts; only exhaustion raises. Orbit never truncates a Judge's input and
limits it only to the request size its dialect's provider accepts.

## Trajectory

`load_trajectory()` returns the agent's [trajectory](trace.md#atif-trajectory) as a
`Trajectory`, or `None` where the episode recorded none. A validation round receives it up
to the turn that ended, `tests/` all of it (or up to the agent's last submission where it
scores that one), and `orbit reverify` that same trajectory. An oracle's trajectory
holds the instruction and any final message the solution produced.
A `Trajectory` holds the ATIF `document` and
`incomplete`, which names why it is incomplete and is otherwise `None`, so a trajectory cut
short is not taken for an agent that did little. Task code gives a Judge what it makes of
the document as any other input.

```python
import json
from pathlib import Path

from orbit_verify import judge, load_trajectory

trajectory = load_trajectory()
root = trajectory.document["trajectories"][0]
steps = [s for s in root["steps"] if s["source"] == "agent"]
review = judge("llm", "process", prompt="Rate the agent's checks:\n" + json.dumps(steps))

Path("/tmp/process.json").write_text(json.dumps(steps, indent=1))
audit = judge("agent", "audit", prompt="Audit the process.", files=["/tmp/process.json"])
```

`load_trajectory()` locates the file through `ORBIT_TRAJECTORY_PATH`. On a root user
step, `step.get("extensions", {}).get("orbit:trace", {}).get("validation_round")`
identifies the round whose feedback the Host delivered in that step.
See [Orbit metadata](trace.md#atif-trajectory).

The verifier receives `trajectory.jsonl`. The helper assembles its v2 records into
`document["trajectories"]`, one entry per agent with `trajectory` metadata and `steps`.
Tool results are in each action's `output`. Referenced UTF-8 text blobs are staged at their
`blobs/text/*` paths beside it. The Host redacts configured credentials before storing
trajectory text blobs. The Host withholds text attachments with a non-UTF-8 charset,
invalid UTF-8 bytes or a credential known to the current run, including when reverifying
older episodes.

`load_trajectory()` expands retained messages and tool results, including in child
trajectories. Omitted or missing text and ambiguous markers report `unresolved_text_blob`
unless the trajectory already has an incomplete reason. The helper preserves each marker
it cannot resolve. Images and audio stay in the episode's `blobs/` on the Host for Tasks
that need them.

## Judge records

Judge calls append durable events to `llm-judge.jsonl` or `agent-judge.jsonl` in the episode
directory: prompts, schemas, evidence hashes, responses (invalid ones included), errors,
attempts, model and usage, and an Agent Judge's native output. Credentials are redacted. The
logs survive later Task exceptions and are collected independently of the result. The
RunLock records the observed Judge provenance, schema hash and the endpoint each Judge's
provider resolved to.

Judges reach their endpoint through the Host Gateway, so they work under every
[verifier network](task-authoring.md#resources-and-network), `no-network` included, and
need no host in an allowlist. The verifier receives only the Gateway's address and each
Judge session's token (`ORBIT_LLM_JUDGE_TOKEN`, `ORBIT_AGENT_JUDGE_TOKEN`), so code the
solver wrote cannot read a credential it could spend elsewhere. Judge sessions have no
limits, refuse none of the provider's own tools, and never replay a cached response, so a
retried verdict samples again; their calls are in the transport trace with
`purpose: judge`, outside the agent's trajectory and usage. A Judge whose key is not set
gets no session.

A Judge supplies evidence for scoring, so Orbit sets no ceiling of its own on how long it
thinks or how much it writes. Transient provider failures are retried with backoff that
honours `Retry-After`, bounded only by verification's own budget, which the engine passes as
`ORBIT_VERIFY_DEADLINE_SECONDS`; a Judge stops 30 seconds before it so the failure is
recorded rather than killed. A provider's rejection of the request itself fails at once. A
request larger than the model accepts fails as `JudgeContextError`, since the same request
would be refused again; Orbit condenses no input, as only the Task knows which parts matter,
so Task code may catch it and ask again with less. An unhandled Judge failure fails
verification rather than becoming a score.

Before agent work, Orbit scans Task Python for `judge(...)` calls. It checks each distinct
Judge it finds once across the selected Tasks, probing model access where a minimal
provider request can show it. Each configured Judge gets its Gateway session whatever the
scan finds, but a stage gets the Agent Judge's program only where the scan sees a call, so
an Agent Judge call the scan cannot see fails in the verifier.

## Runtime

`ORBIT_STAGE_DIR` holds the Task's own `tests/` or `validation/` files. Orbit puts the
instruction, trajectory and text blobs, Judge configuration, programs, private homes
and logs in a separate `verification/` directory under the framework root. This keeps
Task assets with the same names intact and verifier fingerprints independent of the
episode. The [result directory](#result) remains dedicated to verifier output.

The framework stages `orbit_verify` and its pinned JSON Schema dependency in the verifier's
Python, selected as `ORBIT_VERIFY_PYTHON` ([Task authoring](task-authoring.md#tests)), and
records both in provenance. Built-in checks return dictionaries with `score`, `diagnostic`,
`raw_value` and `evidence`; authors may use them, ordinary Python or their own scoring
functions.
