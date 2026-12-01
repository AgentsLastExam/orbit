# Pi coding agent

Runs `pi --mode json` with the prompt on stdin. `PI_CODING_AGENT_DIR` points at
`.pi-orbit/agent`, whose `models.json` holds one custom provider, the episode Gateway.
`PI_OFFLINE` stops version checks, catalog refreshes and telemetry at start.

Settings: `thinking`, `context_window`, `max_output_tokens`, `disabled_tools` and
`input`, the model's `input` in `models.json`.

- Unset, `input` makes pi take the model to be text-only and replace each image, an MCP
  screenshot included, with a note that the model does not support images.
- MCP servers use `direct` exposure, so their tools are declared to the model like
  built-ins; pi's default, `codemode`, reaches them only from a script and records no
  results.
- Pi has no subagents and no provider-side network tool under this configuration.
- Pi trims the prompt it reads, and a prompt that is one of its registered commands, such
  as `/mcp`, runs no turn and fails the invocation.
