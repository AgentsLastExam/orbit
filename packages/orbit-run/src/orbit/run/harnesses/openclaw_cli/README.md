# OpenClaw CLI

Runs `openclaw agent --local --agent main` with `--message-file`. Agent `main`'s store,
`.openclaw-orbit/agents/main/agent/openclaw-agent.sqlite`, holds its sessions.

Settings: `provider` (default `openai`, the provider ID OpenClaw names the model by),
`thinking`, `timeout_seconds` (default `unlimited`), `tool_profile` (default `coding`;
`tools_allow` needs `full`), `tools_allow`, `tools_deny`, `model_params`, and
`context_window`, `max_output_tokens` and `input`, the model's `contextWindow`, `maxTokens`
and `input`.

- Unset, OpenClaw takes a model it does not know to have a window of 200,000 and an output
  ceiling of 32,768. It compacts at 75% of the window, and no setting moves that, so it has
  no `auto_compact_threshold`.

- Unset, `input` makes OpenClaw take the model to be text-only, even one its catalog lists
  as taking images, and drop every image, an MCP screenshot included.
- The CLI starts in `[agent].workdir`, but its tools, its shell included, resolve paths
  against its own workspace, `.openclaw-orbit/workspace`.
- Give the Sandbox at least 4 GiB: OpenClaw grows to 1.4–1.7 GB as it works, and in a 2 GiB
  Sandbox the kernel ends it part-way through a turn with exit code 137.
- Commands run without approval prompts (`tools.exec.mode = "full"`).
- In a `--local` run, `sessions_spawn` starts no subagent: it needs OpenClaw's own gateway
  runtime, and the model receives its error as the call's result.
- OpenClaw puts OpenAI's hosted `web_search` in a request only when the model's base URL is
  OpenAI's own, so behind the Gateway it never does. Its managed `web_search` needs a
  search provider's key and `x_search` an xAI key, and without one neither is offered, in
  `open` Tasks too. `web_fetch` fetches from inside the Sandbox.
