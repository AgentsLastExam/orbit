# Computer use

Run a vision model against a desktop Task on Linux, Windows or macOS. The policy runs
on the Host and sends screenshots through the Run's Gateway with the episode token.
The Sandbox receives desktop input through guestd. The policy needs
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

By default `agent.settings.native_cua=true` uses the model's documented desktop
actions when Orbit supports them on the selected endpoint. Other models use **Orbit CUA
Functions**. Set `native_cua=false` to request Orbit CUA Functions even on
a model with native support. Explicit rejection of a desktop tool by the endpoint
fails the Run. Extra tools are independent of this setting.

| Gateway dialect | Built-in model adaptation | Orbit CUA Functions coordinates |
|---|---|---|
| `anthropic` | Claude computer toolset | Screenshot pixels |
| `openai-responses` | GPT computer tool | Screenshot pixels |
| `gemini` | Gemini desktop computerUse through generateContent | 0–1000 grid |
| `openai-chat-completions` | Qwen-CUA computer_use for the specialist checkpoint | 0–1000 grid |

Orbit CUA Functions expose the desktop actions of the supported adapters, including
[Claude](https://platform.claude.com/docs/en/agents-and-tools/tool-use/computer-use-tool),
[Responses](https://developers.openai.com/api/docs/guides/tools-computer-use/) and
[Gemini desktop](https://docs.cloud.google.com/gemini/platform/models/tools/computer-use).
They cover left, double, triple, middle, right, back and forward clicks, movement, drag,
scroll, typing, key chords, waits and explicit observations. The desktop has no browser
navigation API. A back or forward click sends a physical mouse button event.

Use `key_down` and `key_up` to hold keys across calls or turns. `hold_key` takes a
list of keys and a duration in seconds (0–300). It releases only newly pressed keys.
Use `mouse_down`, one or more `move` calls and `mouse_up` for a path with a held
button. A click or a separate drag requires releasing that button first.
`cursor_position` returns the position at that point in the batch in the same units
as the model's input coordinates. The environment releases outstanding holds on
reset and close. A physical key must have a mapping on the guest keyboard.
For a modified click, send `key_down`, the click and `key_up` in one batch. Native
Claude and Responses gestures with modifiers release only the keys they pressed.
Responses drags keep the entire path. Gemini's desktop mouse press and release
also move to the requested coordinates. A browser-only model such as Gemini 3 Flash
Preview uses Orbit CUA Functions on the desktop.

Use `zoom` with a four-integer `region` of left, top, right and bottom edges.
The right and bottom edges are exclusive and may equal the frame width and height
(or 1000 on the grid). For example, `[0, 0, 512, 384]` selects the upper left quarter
of a 1024 by 768 screenshot in pixel units. The Host takes a fresh desktop capture,
crops the region and scales it to fit the usual full-frame bounds, preserving aspect
ratio. A zoom returns only this image. Later calls, including repeated zooms and cursor
queries, still use the full desktop's coordinates. The Claude computer toolset limits
both full frames and zooms to 2576 pixels per side and 4784 tiles of 28 by 28 pixels.

Qwen4 uses Orbit CUA Functions by default. Only model IDs with
a final component of `Qwen-CUA` or `Qwen-CUA-FP8` (case insensitive) select the
[Qwen-CUA](https://github.com/xlang-ai/Qwen-CUA/tree/main/demo/src/qwen_cua)
function. The serving endpoint must return structured calls. Its 0–999 grid includes
both edge pixels. Positive scroll values move up or right. Orbit supports clicks,
movement, drag from the cursor, chords, typing, scroll, wait, screenshot and a
standalone terminate. Held inputs, explicit movement durations and requests for human
intervention are unsupported.

The model receives the initial screen and one screenshot after each batch. Calls run
in order and each gets a result. The first failed action stops dispatch and later
calls get skipped results. A screenshot or zoom can only end a batch. A skipped zoom
returns the full screen with the failure. A model can request a wait if the screen is
still loading. A text answer ends the rollout. For tasks without an answer, the model
can also call `terminate` alone with status `success` or `failure`. Only verification
determines the reward.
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
WebP at the observation resolution. ATIF references PNG blobs of the same pixels,
including any crop or resize, before transport encoding.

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

## Decision context

Keep `trajectory.json` and its episode-relative `blobs/` together. Keep `lock.json`
for settings and `trace.transport.jsonl` for Gateway accounting. The default logging
policy suffices. Debug payloads can repeat sensitive text and Base64 images.

```python
from pathlib import Path
from orbit.run.exporters import computer_use_samples

for sample in computer_use_samples(Path(episode_dir)):
    print(sample.target.step_id, [step.step_id for step in sample.context])
```

The iterator returns the prior ATIF steps in context and the next assistant text and
tool calls, before their results. Tool schemas live in `agent.tool_definitions` once.
Image parts retain their PNG paths. A missing or corrupt image or an opaque replacement
needed for the next decision raises `IncompleteTrainingDataError`. The projection
does not reproduce private provider state, wire encodings or tokenization. See
[Trace](../../../../../../../docs/specs/trace.md#atif-trajectory) for boundary semantics.

The adapters draw on [CUA-Lite](https://github.com/cua-lite/cua-lite/tree/2af69268c0573f4c12aac391cc03125e6d5c7974/lite/agents/models).
Orbit uses a 0–1000 grid internally. It converts each nonzero scroll axis into
wheel clicks, horizontal first, approximating 100 pixels per click and limiting
each axis to 50 clicks. The policy
uses the regular step and time limits and final verification. It has no resumable
native session for `--continue-from` or validation rounds.
