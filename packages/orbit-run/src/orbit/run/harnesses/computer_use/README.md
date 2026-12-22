# Computer use

Run a vision model against a desktop Task on Linux, Windows or macOS. The policy runs
on the Host and sends screenshots through the Run's Gateway with the episode token.
The Sandbox receives desktop input through guestd and Cua Driver. The policy needs
no model SDK, CLI or provider key inside the Sandbox.

```bash
orbit run "$TASK" --agent computer-use --model "$MODEL" \
  --set gateway.provider=qwen --set gateway.dialect=openai-chat-completions \
  --set agent.settings.image_window=10 --set agent.settings.image_overlap=2 \
  --set agent.settings.image_format=webp --set agent.settings.compact_threshold=64000
```

Choose a provider that serves the model and a dialect the endpoint accepts.
`agent.settings.max_tokens` caps each response at 2048 tokens by default.

## Desktop actions

By default `agent.settings.native_actions=true` uses the model's documented desktop
actions when Orbit supports them on the selected endpoint. Other models use Orbit's
general functions. Set `native_actions=false` to request the general functions even on
a model with native support. Explicit rejection of a desktop tool by the endpoint
fails the Run. Extra tools are independent of this setting.

| Gateway dialect | Built-in model adaptation | General function coordinates |
|---|---|---|
| `anthropic` | Claude computer toolset | Screenshot pixels |
| `openai-responses` | GPT computer tool | Screenshot pixels |
| `gemini` | Gemini desktop computerUse through generateContent | 0–1000 grid |
| `openai-chat-completions` | Qwen-CUA computer_use for the specialist checkpoint | 0–1000 grid |

The general functions cover clicks, pointer movement, drag, scroll, typing, key chords
and waits. Qwen4 uses these by default. Only `qwen-cua` or a namespaced model ID
ending in `/Qwen-CUA` selects the
[Qwen-CUA](https://github.com/xlang-ai/Qwen-CUA/tree/main/demo/src/qwen_cua)
function. The serving endpoint must return structured calls. Its 0–999 grid includes
both edge pixels. Positive scroll values move up or right. Orbit supports clicks,
movement, drag from the cursor, chords, typing, scroll, wait, screenshot and a
standalone terminate. Held inputs, explicit movement durations and requests for human
intervention are unsupported.

The model receives the initial screen and one screenshot after each batch. Calls run
in order and each gets a result. The first failed action stops dispatch and later
calls get skipped results. An explicit screenshot can only end a batch. A model
can request a wait if the screen is still loading. A text answer ends the rollout.
An unsupported action or request for human confirmation ends it with an agent error.

## Extra tools

Desktop input is the default. For GUI and code experiments, grant any subset with
`--set 'agent.settings.extra_tools=["shell","read_file","write_file","edit_file","glob","grep"]'`.
The shell is Bash on Linux and macOS or PowerShell on Windows. File operations use
the guest Python runtime. Editing requires one exact match. A shell grant also
allows programs installed in the Sandbox.

To expose a command installed in the Sandbox, add a definition to the same list.
The following example combines a built-in tool and an order lookup program.

```toml
[agent.settings]
extra_tools = [
  "read_file",
  { name = "lookup", description = "Look up an order", parameters = { id = "string" }, argv = ["/opt/tools/lookup"] },
]
```

Orbit appends one JSON argument such as `{"id":"007"}` to the fixed argument vector.
All declared fields are required and accept `string`, `integer`, `number` or `boolean`.
Each command runs in a fresh process as the Sandbox agent with the Task's network
policy. It has 30 seconds and returns its exit status and up to 8192 characters per
output stream. Keep secrets out of settings and tool arguments, which are recorded.

## Images and context

By default the policy appends all frames as PNG. `image_format=webp` sends lossless
WebP at the original resolution. ATIF always references the original PNG blobs.

- `image_window` bounds the number of screenshots sent. On overflow keep
  `image_overlap` old frames (default zero) and add the new frame. With 10 and 2,
  frame 10 joins frames 8 and 9, counting the initial frame as zero. Text, calls
  and results stay in place. Overlap must be smaller than the window. Native
  Responses requires an image for each computer result and rejects this setting.
- `compact_threshold` opts into whole-context compaction in tokens. Choose a value
  below the model's context limit with room for another batch, image and summary.
  The default `compaction=auto` requests native compaction for Responses and for
  Claude at 50,000 tokens or more. An explicit rejection of that option switches
  the session to Orbit compaction. Other dialects use Orbit directly.
- `compaction=orbit` forces the same model through the Gateway to summarize the
  complete batch when the preceding response's reported token count reaches the
  threshold. The next decision gets the original instruction, the summary and up to
  `compact_keep_turns` most recent complete batches (positive, default 1). Each
  batch retains its calls and results, including any screenshot still in the image
  window. Evicted frames stay evicted. This option applies only to Orbit summaries.
  A summary with tool calls or an incomplete response stops the rollout. Summaries
  consume time and Gateway budget without advancing the desktop.
  Token thresholds require usage reporting and cannot guarantee a request fits
  an endpoint's byte limit.

## Export decision inputs

For later training, add `--set logging.transport_payloads=debug` before running.
Keep the episode directory including `logs/gateway/`, `trace.transport.jsonl`,
`trajectory.json` and `blobs/`. Payloads may contain sensitive content and repeat
images across requests. The default digest-only log cannot recover full requests.

```python
from pathlib import Path
from orbit.run.exporters import computer_use_samples

for sample in computer_use_samples(Path(episode_dir)):
    print(sample.step_id, sample.model_input.frames)
    # Use sample.request as input and sample.target as the assistant label.
```

The iterator checks both payload digests, response and step links, and the ordered
screenshots against the original PNGs. It raises `IncompleteTrainingDataError` for
missing or mismatched evidence. The target contains assistant text and calls in the
API's format. A summary call supplies context only. Keep metadata separate from the
prompt. In particular, `native_compacted` marks a decision where the provider changed
context internally and `native_summary` can contain information returned in that
response. The request captures the API boundary. For exact token evidence see
[Trace](../../../../../../../docs/specs/trace.md#retention).

The adapters draw on [CUA-Lite](https://github.com/cua-lite/cua-lite/tree/2af69268c0573f4c12aac391cc03125e6d5c7974/lite/agents/models).
Orbit uses a 0–1000 grid internally. Drags follow their endpoints and scrolling
uses the dominant axis with distance approximated in wheel clicks. The policy
uses the regular step and time limits and final verification. It has no resumable
native session for `--continue-from` or validation rounds.
