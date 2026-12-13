# Claude Code

Runs `claude --print --output-format=stream-json` with the prompt on stdin and
`CLAUDE_CONFIG_DIR` at `.claude-config`, which holds the native sessions.

Settings: `max_turns` (default `unlimited`), `permission_mode` (default
`bypassPermissions`; `manual` passes Claude's own `default` mode), `allowed_tools`,
`disallowed_tools`, `append_system_prompt`, `effort`, and `context_window`,
`auto_compact_threshold` and `max_output_tokens`, which set
`CLAUDE_CODE_MAX_CONTEXT_TOKENS`, `CLAUDE_CODE_AUTO_COMPACT_WINDOW` and
`CLAUDE_CODE_MAX_OUTPUT_TOKENS`.

- Claude Code applies `context_window` only to a model ID it does not recognize; a Claude
  model it knows keeps that model's window, and `auto_compact_threshold` still moves its
  compaction. It compacts about 33,000 tokens below `auto_compact_threshold`, which it
  raises to 100,000 at least, and lowers a `max_output_tokens` above 128,000 to 128,000.
- A subscription's setup token serves only Claude Code: the Messages API answers another
  client's request with `429 rate_limit_error`. Orbit therefore probes no model with it; an
  Agent Judge's model access is checked when Claude Code runs in the verifier.
- Claude Code sends the model every image, an MCP tool's included; it has no setting for a
  model without image input.
- It defers WebSearch, WebFetch and every MCP tool: the model loads one with `ToolSearch`
  before it can call it.
- WebSearch runs Anthropic's `web_search` server tool, so unless the Task's network is
  `open` Orbit adds it to `--disallowedTools`. WebFetch fetches from inside the Sandbox.
- Orbit raises the CLI's HTTP idle timeout and stream watchdog from 300 s to 600 s, so a
  stream the provider holds quiet, such as a long `tool_use` input, does not make the CLI
  abandon a call the Gateway is still receiving.
- Past the Gateway's own retries
  ([Provider failures](../../gateway/README.md#provider-failures)), Claude Code retries a
  408, 409, 429, 5xx or failed connection ten times over about three minutes, honoring a
  `retry-after` up to 60 s. It does not retry a quota.
