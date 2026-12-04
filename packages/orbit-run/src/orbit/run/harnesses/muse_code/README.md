# Muse Code

Runs Meta's Muse Code headless, `muse exec --json --prompt-file`, with `--yolo`, so
neither Muse's approval nor its own sandbox stands between the agent and the Orbit
Sandbox, and `--no-foreign-personal-context`, so other agents' personal Skills stay out.
Muse keeps settings in `.config` and sessions in `.local/share` below the agent home
(`XDG_CONFIG_HOME`, `XDG_DATA_HOME`).

Settings: `reasoning_effort`, `max_model_steps` (default `unlimited`), `reminders`
(default on), `web_tools` (default on) and `context_window`, which sets
`context_compaction.provider_context_limit_tokens`, the limit Muse plans compaction
against in place of its catalog's.

- Muse compacts at two fractions of that limit, `context_compaction.soft_threshold` in the
  background and `hard_threshold` before going on (0.75 and 0.9 by default); one token
  threshold does not map onto the pair, so there is no `auto_compact_threshold`. Muse has no
  output ceiling setting either; its requests ask for 128,000 tokens.

- Muse speaks only Meta's own Responses API (namespace tools, dotted tool names), so the
  preset's model provider is `meta`.
- Muse decides from the provider, not the model, whether to send images, and always sends
  them to Meta's; it has no setting for it.
- `reminders` runs Muse's reminder agents, which make model calls of their own; their
  sessions are not converted.
- Muse's `web_search` runs on Meta's side. When `web_tools` is on and the Task's network
  is `open`, Orbit sets `MUSE_WEB_SEARCH_MODE=hosted`, so each model request carries the
  hosted search tool; the default client mode posts to a `/muse-code/search` route the
  Gateway does not serve. Otherwise Orbit passes `--disable-web-tools`, which also removes
  `web_fetch`, though that one fetches locally.
