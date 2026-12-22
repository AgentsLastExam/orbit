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

| Gateway dialect | Desktop tools | Coordinates |
|---|---|---|
| `anthropic` (default) | Claude computer toolset, or a generic `computer` function for other models | Pixels for Claude, 0–1000 grid otherwise |
| `openai-responses` | Native `computer` by default, or `agent.settings.tools=functions` for endpoints that only accept functions | Pixels |
| `gemini` | Native `generateContent` with desktop `computerUse` | 0–1000 grid |
| `openai-chat-completions` | Structured `tool_calls` and images in tool results | 0–1000 grid |

The model receives the initial screen and one screenshot after each batch. Calls run
in order and each gets a result. The first failed action stops dispatch and later
calls get skipped results. An explicit screenshot can only end a batch. A model
can request a wait if the screen is still loading. A text answer ends the rollout.
An unsupported action or request for human confirmation ends it with an agent error.

## Extra tools

Desktop input is the default. For a GUI and code experiment, add
`--set 'agent.settings.extra_tools=["python","shell"]'` or select either tool alone.
Each call runs a fresh process in the same Sandbox as the agent account, with the
Task's network policy. The image must provide Python 3 or the selected shell (Bash
on Linux and macOS, Windows PowerShell on Windows). Commands have a 30-second
timeout and return the exit status and up to 8192 characters per output stream.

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
  threshold. The next decision gets the original task, summary and latest screen.
  The summary consumes time and Gateway budget without advancing the desktop.
  Token thresholds require usage reporting and cannot guarantee a request fits
  an endpoint's byte limit.

The adapters draw on [CUA-Lite](https://github.com/cua-lite/cua-lite/tree/2af69268c0573f4c12aac391cc03125e6d5c7974/src/lite/agents/models).
Orbit uses a 0–1000 grid internally. Drags follow their endpoints and scrolling
uses the dominant axis with distance approximated in wheel clicks. The policy
uses the regular step and time limits and final verification. It has no resumable
native session for `--continue-from` or validation rounds.
