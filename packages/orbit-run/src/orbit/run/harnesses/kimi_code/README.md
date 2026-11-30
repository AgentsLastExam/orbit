# Kimi Code

Runs Kimi Code's print mode, `kimi --prompt --output-format stream-json`, with
`KIMI_CODE_HOME` at `.kimi-orbit` and `--skills-dir .kimi-orbit/skills`, so neither the
operator's nor the project's Skill directories are discovered. Kimi's `kimi`,
`anthropic` or `openai_responses` provider speaks the Gateway dialect. The workspace is
not marked trusted, so a project-level `.kimi-code/mcp.json` stays disabled.

Settings: `max_context_size` (default 262144; Kimi requires one), `capabilities`,
`thinking_effort` (a level other than `default` or `off` needs the `thinking` or
`always_thinking` capability) and `max_steps_per_turn` (default `unlimited`).

- Kimi detects `image_in` from a few model names, and `capabilities` can only add to that.
  It gates `ReadMediaFile` and attached images, not an MCP tool's image, which Kimi sends
  whatever the model. The `kimi` provider sends that image in the tool message, which
  OpenAI's Chat Completions API refuses: it takes images in user messages only.
- Print mode takes the prompt only as an argument, so the OS's argument limits bound it
  (128 KiB on Linux, about 32,000 characters for a Windows command line); a longer prompt
  fails at launch instead of being truncated.
- The Grep tool needs ripgrep, which the bases do not provide and Kimi downloads on first
  use; that fails once egress is sealed, and the agent can still search through Bash.
- Kimi has no provider-side network tool under this configuration.
