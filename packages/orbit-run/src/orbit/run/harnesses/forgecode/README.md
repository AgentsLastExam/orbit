# ForgeCode

Runs `forge --conversation-id <id>` with the prompt on stdin, from ForgeCode's official
release binaries (its npm package is no longer updated). `FORGE_CONFIG` is `.forge-orbit`,
holding `.forge.toml`, the episode token in `.credentials.json`, `.mcp.json` and the Skills.
Forge keeps conversations only in SQLite, so after each invocation `forge conversation dump`
exports the conversation for the parser.

Settings: `reasoning_effort`, `max_output_tokens`, `max_requests_per_turn` and
`input_modalities`. Unset, `input_modalities` makes forge take the model to be text-only,
which only keeps its `read` tool from reading images and PDFs; MCP images and attached
files reach the model either way.

- Forge's self-update is off. Its telemetry reaches the network when the Task's network is
  `open`; a sealed Sandbox refuses it.
- Forge titles an untitled conversation with one extra call without tools. On the
  `anthropic` dialect the pinned version asks for the title in a field the Anthropic API
  rejects with a 400, and the conversation stays untitled, so every invocation records one
  failed Gateway call that counts toward `max_model_calls`. The agent loop is unaffected,
  and no setting turns titling off.
- A stdio MCP server that declares a working directory is refused: forge cannot set one.
- On Windows, forge's shell tool runs `cmd.exe`.
- Forge has no provider-side network tool under this configuration.
- The export records no time or response ID, so steps are untimed and none links to a
  Gateway call. A usage count forge only estimated is left out.
