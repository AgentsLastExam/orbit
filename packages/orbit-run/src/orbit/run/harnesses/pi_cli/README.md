# Pi coding agent

Runs `pi --mode json` with the prompt on stdin. `PI_CODING_AGENT_DIR` points at
`.pi-orbit/agent`, whose `models.json` holds one custom provider, the episode Gateway.
`PI_OFFLINE` stops version checks, catalog refreshes and telemetry at start.

Settings: `thinking`, `context_window` and `max_output_tokens`, the model's
`contextWindow` and `maxTokens` in `models.json`, `auto_compact_threshold`,
`disabled_tools` and `input`, the model's `input`.

- Pi compacts once the context passes the window less `compaction.reserveTokens` in its
  `settings.json`, so Orbit writes `context_window` less `auto_compact_threshold` there and
  takes a threshold only with a `context_window`. Unset, a model Orbit declares has a window
  of 128,000 and a reserve of 16,384. Pi lowers each request's `maxTokens` to what the
  window leaves, less 4,096.

- Unset, `input` makes pi take the model to be text-only and replace each image, an MCP
  screenshot included, with a note that the model does not support images.
- MCP servers use `direct` exposure, so their tools are declared to the model like
  built-ins; pi's default, `codemode`, reaches them only from a script and records no
  results.
- Pi has no subagents and no provider-side network tool under this configuration.
- Pi trims the prompt it reads, and a prompt that is one of its registered commands, such
  as `/mcp`, runs no turn and fails the invocation.
