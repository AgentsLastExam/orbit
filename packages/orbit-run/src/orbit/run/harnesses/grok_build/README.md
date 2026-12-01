# Grok Build

Runs Grok headless with `--prompt-file`, from the platform build that its npm package
`@xai-official/grok` names as an optional dependency, with `GROK_HOME` at `.grok-orbit`.

Settings: `max_turns` (default `unlimited`), `reasoning_effort` (default `high`) and
`disabled_tools`. Orbit always removes the interactive `ask_user_question`,
`enter_plan_mode` and `exit_plan_mode`.

- Grok takes every model to accept images, but gives the model an MCP tool's image as
  data-URL text, which it truncates past its MCP output limit and then drops. The model
  never sees an MCP screenshot, such as `cua-desktop`'s.
- `web_search` is a request of its own carrying xAI's hosted `web_search` tool, sent to
  the run's model through the Gateway. Unless the Task's network is `open`, Orbit passes
  `--disable-web-search`, which also removes `web_fetch`; that one fetches from inside the
  Sandbox and is off in Grok by default.
- Grok's session records no usage or response IDs. Steps take their times and usage from
  Grok's own log, `.grok-orbit/logs/unified.jsonl`, paired in order, and none links to a
  Gateway call. When the log and the session disagree on the number of prompts or calls,
  nothing is paired (`unpaired_log_records`). The call that titles a session makes no step.
