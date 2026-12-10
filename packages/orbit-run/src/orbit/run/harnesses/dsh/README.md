# DeepSeek Harness

Runs `dsh --profile headless --json` with the prompt on stdin. `DSH_HOME` is `.dsh-orbit`
and `DSH_AGENTS_HOME` `.dsh-orbit/agents`, so neither the operator's `~/.dsh` nor a shared
`~/.agents` is read. Orbit writes `.dsh-orbit/cordis.patch.yml`, which routes every model
call, subagents' included, to the episode Gateway with the run's model, and turns off
DeepSeek's own model routes, account, credential store, search backends, session upload,
title and goal calls, sandbox, approval prompts and telemetry.

Settings: `reasoning_effort`, `context_window`, `max_output_tokens` and `input`, the model's
reasoning level, `contextWindow`, `maxTokens` and modalities, `auto_compact_threshold`,
`max_request_images` and `catalog`.

- dsh knows nothing of a model on a route of Orbit's own: unset, it does not reason,
  assumes a 1,000,000-token context, asks for 128,000 output tokens on every request and
  takes text only, so no image, an MCP screenshot included, reaches the model.
- dsh takes the threshold as the `thresholdRatio` of its `compaction-basic` row, a fraction
  of the window, so Orbit writes `auto_compact_threshold` over `context_window` there and
  takes a threshold only with a `context_window`. dsh compacts at the smaller of that and
  the window less `max_output_tokens` and 65,536; unset, the fraction is 0.8. Its summaries
  ask for 65,536 output tokens whatever `max_output_tokens` says.
- dsh sends a session's whole history, images included, on every request. Past the route's
  `maxRequestImages`, 50 unless `max_request_images` says otherwise, it replaces the oldest
  images, up to 10 at a time, with text placeholders and sends again. A model that takes
  fewer images per request than that refuses every request once the session holds more.
- `catalog = "deepseek"` names the route `deepseek`, Chat Completions only, so dsh speaks
  DeepSeek's request format and takes its catalog's reasoning levels and limits for the
  model; the preset runs `deepseek-v4-pro` that way at `high`. A route of Orbit's own sends
  a plain OpenAI-compatible request, which is not DeepSeek's.
- On Anthropic Messages a reasoning level is a thinking budget, which gives `xhigh` and
  `max` that of `high`, so Messages refuses both.
- dsh's `web_search` runs through DeepSeek's search API, outside the Gateway, so it is off
  in every Task, `open` ones included. `web_fetch` fetches from inside the Sandbox, under
  its network policy.
- dsh drops every variable whose name contains `KEY`, `PASSWORD`, `SECRET` or `TOKEN` from
  the processes it starts; Orbit's plugin `.dsh-orbit/orbit-env.mjs` gives the agent's
  commands and stdio MCP servers back all of them but the Gateway token and dsh's `DSH_*`.
  dsh also loads a workspace's `.env` and refuses to start when it sets a variable that
  decides startup, such as `PATH` or a proxy.
- dsh has no step or turn limit, so the agent timeout bounds a turn. MCP server names take
  at most 32 of `[A-Za-z0-9_-]`, with no `__` and no final `_`.
- A turn that does not complete, `max-tokens` included, fails the run with dsh's reason. A
  child session becomes a subagent trajectory when its parent's catalog maps the spawning
  call to it; a turn rebuilt from stdout has usage but no times or response IDs.
