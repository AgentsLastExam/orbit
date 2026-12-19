# Computer use

Run a vision model against a desktop Task on Linux, Windows or macOS. The policy runs
on the Host and sends screenshots to the Run's Gateway with the episode token. The
Sandbox receives desktop input through guestd and Cua Driver. No model SDK, CLI or
provider key is installed for this policy.

```bash
orbit run "$TASK" --agent computer-use --model "$MODEL" \
  --set gateway.provider=openai --set gateway.dialect=openai-responses \
  --set agent.settings.tools=functions
```

Choose the provider that serves the model and the dialect the endpoint accepts.
`agent.settings.max_tokens` caps output per turn and defaults to 2048.

| Gateway dialect | Desktop tools | Screen observations |
|---|---|---|
| `anthropic` (default) | Claude computer toolset or a generic `computer` tool for other models | Explicit screenshot requests |
| `openai-responses` | Native `computer` by default or `agent.settings.tools=functions` for individual desktop functions | First screen and the result of each batch |
| `gemini` | Gemini `generateContent` with desktop `computerUse` | First screen and one result frame for the group of calls |
| `openai-chat-completions` | One text action in the selected model family's syntax | First screen and each result, keeping five frames |

For a vision model served over Chat Completions, select its action format explicitly.
Use `agent.settings.family=qwen3-vl` for JSON inside `<tool_call>` tags or
`agent.settings.family=ui-tars` for an `Action:` line. Both use normalized coordinates.
`ui-tars-1.5-v1` instead expects pixels on the vision processor's 28-pixel patch grid.
This assumes the endpoint uses that processor's standard resize settings.

```bash
orbit run "$TASK" --agent computer-use --model "$MODEL" \
  --set gateway.provider=qwen --set gateway.dialect=openai-chat-completions \
  --set agent.settings.family=qwen3-vl
```

A Responses endpoint can serve several model families. An endpoint that accepts
image inputs and functions can reject the native tool. Select functions explicitly
for that endpoint. Orbit never switches modes during a Run.

The adapters draw on [CUA-Lite's desktop models](https://github.com/cua-lite/cua-lite/tree/2af69268c0573f4c12aac391cc03125e6d5c7974/src/lite/agents/models).
They convert screenshot pixels or normalized positions to Orbit's 0-1000 grid. A
drag follows its endpoints. Scrolling uses the dominant axis and approximates
distance in wheel clicks. A batch gets one final observation. An unsupported
action or request for human confirmation ends the rollout with an agent error.

ATIF records public answers, desktop actions and references to screenshots, including
which frames were automatic. A Run uses the regular time, step and Gateway limits and
final verification. This policy has no resumable native session for `--continue-from`
or validation rounds.
