# Codex CLI

Runs `codex exec --json`, or `codex exec resume <thread id>`, reading the prompt from
stdin, with `CODEX_HOME` at `.codex-orbit`.

Settings: `reasoning_effort`, `web_search` (default on), and `context_window` and
`auto_compact_threshold`, which set `model_context_window` and
`model_auto_compact_token_limit` in its `config.toml`.

- Codex lowers `context_window` to the model's catalog maximum, 272,000 for a model its
  catalog does not list, and `auto_compact_threshold` to 90% of the window, which is also
  where it compacts by default. It asks the Responses API for no output-token ceiling, so it
  has no `max_output_tokens`.

- Codex takes a model its bundled catalog does not list to accept text and images. Only a
  whole replacement catalog changes that, so Orbit offers no setting for it.
- Codex enables OpenAI's hosted web search by default. Orbit sets `web_search = "live"`
  when the setting is on and the Task's network is `open`, and `"disabled"` otherwise. A
  model Codex drives through Responses Lite, such as `gpt-5.6-luna`, gets no hosted search
  even then: Codex sends its searches to a `/alpha/search` route the Gateway does not serve.
- Code mode runs the other tools from the JavaScript of one `exec` tool. Orbit records
  Codex's rollout trace (`CODEX_ROLLOUT_TRACE_ROOT`) to recover those calls: each becomes a
  step with `llm_call_count: 0` whose tool call names its `exec` call in
  `extra.orbit.caller`. The trace also stores each model call's whole request, so it would
  grow with the square of the calls: a script beside Codex empties every payload file but
  the responses and those script calls, all the parser reads, within a second of Codex
  naming it.
- Past the Gateway's own retries
  ([Provider failures](../../gateway/README.md#provider-failures)), Codex retries only a
  5xx or a failed connection, giving up within about 30 s. It does not retry a 429, nor a
  503 that names the model overloaded, and reads no `retry-after`.
