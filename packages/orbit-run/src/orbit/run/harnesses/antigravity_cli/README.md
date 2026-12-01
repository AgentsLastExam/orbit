# Antigravity CLI

Runs Google's Antigravity CLI, `agy`, headless with stream-json input and output, in its
documented Gemini API-key mode aimed at the Gateway. Google-account mode, and with it the
Claude and GPT-OSS models agy serves through Google, is not available: its backend cannot
be redirected to the Gateway.

Setting: `effort` (default `high`; `default` omits `--effort`, so agy uses the model
family's own). agy selects the model by catalog family and effort, so only these run:
`gemini-4-argon`, `gemini-3.8-flash`, `gemini-3.7-flash` and `gemini-3.6-flash` at `low`,
`medium` or `high`, and `gemini-3.1-pro-preview` at `low` or `high`. Any other model or
effort fails before launch.

- `search_web` has Google Search run on Google's side, and no agy setting removes it.
  Unless the Task's network is `open`, a `PreToolUse` hook denies every call to it,
  subagents' included: the model still sees the tool, and a call returns the refusal.
  agy's other web tools, such as `read_url_content`, fetch from inside the Sandbox.
- agy inlines only a small MCP image. A larger one, such as a full desktop screenshot,
  is saved to a file whose path the model receives, and reaches the model only when it
  opens that file with `read_file`.
- agy asks `gemini-3.1-flash-lite-preview` to title a conversation; the Gateway answers
  with the run's model, and the call makes no step.
