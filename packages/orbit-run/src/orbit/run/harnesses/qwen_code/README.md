# Qwen Code

Runs Qwen Code headless, `qwen --output-format stream-json --approval-mode yolo`, with the
prompt on stdin and `QWEN_HOME` at `.qwen-orbit`. The model route, MCP servers and native
controls are in `.qwen-orbit/system-settings.json`, which overrides a workspace's own
`.qwen/settings.json`.

Settings: `max_session_turns` (default `unlimited`), `reasoning_effort`,
`context_window`, `auto_compact_threshold`, `max_output_tokens` and `modalities`.
`context_window` and `max_output_tokens` are the route's `generationConfig`
`contextWindowSize` and `samplingParams.max_tokens`. `modalities` replaces what Qwen
detects from the model's name, which takes a name it does not know to be text-only; a
modality the list leaves out is off, so listing only `image` turns off the PDFs Qwen
detects for a Claude model.

- Qwen takes the threshold as `context.autoCompactThreshold`, a fraction of the window, so
  Orbit writes `auto_compact_threshold` over `context_window` there and takes a threshold
  only with a `context_window`. Qwen compacts at the smaller of that and 33,000 below the
  window; unset, the fraction is 0.85 and a model it does not know has a window of 200,000
  and an output ceiling of 32,000. Qwen lowers each request's ceiling to what the window
  leaves.
- The preset's model provider is `qwen`. A DashScope key needs `ORBIT_QWEN_BASE_URL` set
  to DashScope's compatible-mode host, such as
  `https://dashscope-intl.aliyuncs.com/compatible-mode`.
- Usage statistics, telemetry export and the models.dev refresh are off. Orbit also keeps
  Qwen from relaunching itself with a heap of half the host's memory, which the Sandbox's
  memory limit does not bound.
- Qwen's `web_search` has DashScope search on its side, and Qwen offers it only when the
  model's base URL is a DashScope host, so behind the Gateway it is off in every Task,
  `open` ones included. `web_fetch` fetches from inside the Sandbox.
- After the final answer Qwen's managed memory may run its extraction agent, a model call
  that makes no step.
