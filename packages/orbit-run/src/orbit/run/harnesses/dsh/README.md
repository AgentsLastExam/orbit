# DeepSeek Harness

Runs `dsh --profile headless --json` with the prompt on stdin, from the official npm
package `@deepseek-ai/dsh` pinned at 0.2.2-rc.5 on Node.js 24.15.0 (it needs 24.9 or
later). `DSH_HOME` is `.dsh-orbit`, holding the declared Skills in `skills`, and
`DSH_AGENTS_HOME` is `.dsh-orbit/agents`, so neither the operator's `~/.dsh` nor a shared
`~/.agents` is read. Orbit writes `.dsh-orbit/cordis.patch.yml`, the home layer that
outranks the profile's own, as JSON: one pi-ai provider route, `orbit` or the `catalog`'s
name, to the episode Gateway with the run's model alone, as `agent-default-model` too, so
subagents, workflows and team members run on it; sessions as uncompressed JSONL, where
dsh's default is Zstandard; tool-result spill files in `.dsh-orbit/spill` instead of
`$TMPDIR`; and the MCP servers, inserted as `dsh-mcp-client` rows; a server's name takes at
most 32 of `[A-Za-z0-9_-]`, with no `__` and no final `_`. The route reads the episode token
from `ORBIT_GATEWAY_TOKEN` on each request and stores only that name. The patch turns off
DeepSeek's own model routes, account, login, credential store and API extensions, its
search backends, the session-log upload, the model-written session title and the goal
features, which make model calls or start turns of their own, and live reload.
`DSH_PERMISSION_MODE=danger-full-access` turns off dsh's own sandbox and its approval
prompts, `DSH_TELEMETRY_DISABLED` its telemetry export, and `NARB_DISABLE_NATIVE_CACHE`
keeps its native addons loading from the installation rather than from a copy in `$TMPDIR`.

The Gateway dialect selects pi-ai's API, as for Pi: `openai-completions` for Chat
Completions, the default, `anthropic-messages` or `openai-responses`. The settings are
`reasoning_effort`, `context_window`, `max_output_tokens` and `input`, the model's
`reasoningEfforts`, `contextWindow`, `maxTokens` and `input`, and `catalog`. dsh knows
nothing of a model on a route of its own, so by default it does not reason, assumes a
context of 1,000,000 tokens, asks for 128,000 output tokens on every request and takes text
only, so no image, an MCP screenshot included, reaches the model. A `reasoning_effort` is
declared as the model's one level and sent on every request: as `reasoning_effort` in Chat
Completions, as `reasoning.effort` in Responses and as a thinking budget in Messages, which
gives `xhigh` and `max` the budget of `high`, so Messages refuses both.

pi-ai sends a route of Orbit's own the request of a plain OpenAI-compatible endpoint, which
is not DeepSeek's: `store`, an OpenAI `reasoning_effort` without DeepSeek's `thinking`, and
no `reasoning_content` on an assistant tool call that had none. `catalog = "deepseek"`
names the route `deepseek` instead, Chat Completions only, so pi-ai speaks DeepSeek's format
and takes its catalog's entry for the model: its reasoning levels, so a level the entry
lacks fails at launch, and its limits, beneath the other settings. Without a
`reasoning_effort` that route sends `thinking: disabled`. The preset runs deepseek-v4-pro
there at `high`, as dsh's own DeepSeek route does, through the Gateway provider
`deepseek`, DeepSeek's own API.

dsh's `web_search` runs through DeepSeek's search API or a DeepSeek model route, both of
which would bypass the Gateway, so it is off in every Task, `open` ones included; behind
the Gateway it has no search backend and would fail on every call. dsh has no other
provider-side tool. `web_fetch` fetches from inside the Sandbox and stays under its network
policy.

dsh chooses each session's ID, `session-<uuid>`, and reports it in its first JSON event; a
resume passes it to `--session-id`, which adopts exactly that session, in the same
working directory. The session is
`.dsh-orbit/sessions/<project>/<session id>/session.v4.jsonl`. The exit code is 0 only when
the last turn completed; a turn that ended otherwise, `max-tokens` included, fails the
run with the reason from the terminal `final` event, and a failure outside a turn, such as
an unknown session, with its `error` event.

The parser follows the session in native order. A prompt is a `user/message` from the
user; the session context, Skill list and subagent notices dsh adds as user messages are
system steps, as is a turn that did not complete. Each `assistant/message` is one model
call, written once its response has streamed: its step takes that time, the call's `usage`
as metrics and its `responseId`, the provider's response ID, in
`extra.orbit.native_event_ids` after the message's own ID, so Orbit links it to its
Gateway call. `prompt_tokens` adds the cache reads and writes to `inputTokens`, which
leaves them out, and `completion_tokens` is `outputTokens`, which includes reasoning; dsh
does not record reasoning tokens apart. A failed attempt or a retry makes no step, and nor
does a compaction's summary call; the summary is a system step. Tool images are read from
`.dsh-orbit/attachments` by their SHA-256. An MCP call is named
`mcp__<server>__<tool>`; one whose name dsh shortened or changed ends in a hash and is
recorded without its server and tool, as is a tool whose own name ends like that.
When the mirrored session ends during a turn, the parser keeps its model steps and fills
missing observations and later steps from that invocation's JSON events. A turn missing
entirely is rebuilt from those events, a step per model step with its usage but no time
or response ID. Most event strings are limited to 8 KiB. The terminal event preserves
the full text of the last assistant message that contained text.

The `subagent` and `subagent_fork` tools return at once; the child's session sits beside
its parent's. It becomes an embedded trajectory when the starting call's result names the
child and the parent's `subagent/catalog` maps that name to the child's session, whose
header names the parent; a forked child's inherited history is left out. Other child
sessions are named in `parse_issues`.

dsh runs a turn until the model stops and has no step or turn limit of its own, so the
agent timeout bounds it. It retries a refused call five times, about 16 seconds, before the
turn fails.

dsh starts every child process without the variables whose names contain `KEY`,
`PASSWORD`, `SECRET` or `TOKEN` in any case, so a Task's or the Run's credentials would
never reach the agent's commands. Orbit gives back all of them but `ORBIT_GATEWAY_TOKEN`
and dsh's own `DSH_*`, alike on every system: the dsh plugin `.dsh-orbit/orbit-env.mjs`
passes them to each process dsh's subprocess service starts, the agent's Bash or
PowerShell commands among them, and a stdio MCP server's `env` is an expression dsh
evaluates as it loads the row. A variable the process or server sets itself wins, with
case-insensitive names on Windows. dsh loads a workspace's `.env` for names the environment
leaves unset and refuses to start when it sets one that decides startup, such as `PATH`,
`PYTHONPATH` or a proxy.
