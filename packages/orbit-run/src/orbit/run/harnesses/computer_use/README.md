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

Choose an action space with `agent.settings.tools`. The Gateway dialect determines
how to send calls and results. All four dialects accept `functions` and `qwen-cua`
when the endpoint supports structured function calls and image results.

| Gateway dialect | Default | Coordinates with `functions` |
|---|---|---|
| `anthropic` | Claude computer toolset for Claude, functions otherwise | Screenshot pixels |
| `openai-responses` | Native computer | Screenshot pixels |
| `gemini` | Desktop computerUse through generateContent | 0–1000 grid |
| `openai-chat-completions` | Functions | 0–1000 grid |

- `native` uses the provider's computer tools. Chat Completions has no native option.
- `functions` declares separate functions for clicks, pointer movement, drag, scroll,
  typing, key chords and waits.
- `qwen-cua` declares one `computer_use` function based on
  [Qwen-CUA](https://github.com/xlang-ai/Qwen-CUA/tree/main/demo/src/qwen_cua).
  Its 0–999 grid includes both edge pixels. Positive scroll values move up or right.
  This subset supports clicks, movement, drag from the cursor, key chords, typing,
  scroll, wait, screenshot and a standalone terminate. It excludes held inputs,
  explicit drag and move durations and requests for human intervention.
  Select it explicitly. The serving endpoint handles any model-specific chat template
  and returns structured calls.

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
  threshold. The next decision gets the original instruction, the summary and the
  last complete turn including calls, results and its screenshot. A summary with
  tool calls or an incomplete response stops the rollout. Summaries consume time
  and Gateway budget without advancing the desktop.
  Token thresholds require usage reporting and cannot guarantee a request fits
  an endpoint's byte limit.

The adapters draw on [CUA-Lite](https://github.com/cua-lite/cua-lite/tree/2af69268c0573f4c12aac391cc03125e6d5c7974/lite/agents/models).
Orbit uses a 0–1000 grid internally. Drags follow their endpoints and scrolling
uses the dominant axis with distance approximated in wheel clicks. The policy
uses the regular step and time limits and final verification. It has no resumable
native session for `--continue-from` or validation rounds.
