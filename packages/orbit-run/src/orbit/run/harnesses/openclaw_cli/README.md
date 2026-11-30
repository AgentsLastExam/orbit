# OpenClaw CLI

Runs `openclaw agent --local --agent main` with `--message-file`. Orbit always uses agent
`main`, whose store, `.openclaw-orbit/agents/main/agent/openclaw-agent.sqlite`, holds every
session it has. Orbit collects that directory, and the parser reads, through a private copy
of the store and its write-ahead log, the session's rows of `transcript_events` in `seq`
order; OpenClaw writes a large event compressed with zstd. Without the session, each turn
keeps only the reply text the CLI printed, with no time, usage or response ID. OpenClaw
resumes a `--session-id` from the store by itself, and would start a missing one anew, so
before resuming Orbit asks the store, with the framework's Python, whether it holds that
exact session.

Each transcript entry records, as `timestamp`, when OpenClaw wrote it, and its step takes
that time. An assistant message is one model call's output, with the call's `usage` and
the provider's `responseId`. Its step carries the usage as metrics: `input` plus
`cacheRead` and `cacheWrite` as `prompt_tokens`, and `output`, which includes reasoning,
as `completion_tokens`. It lists the response ID in `extra.orbit.native_event_ids`: the
root session's steps link to their Gateway calls. Usage that reports no tokens is left out,
and usage that cannot be read is reported as `invalid_token_usage`.

OpenClaw 2026.11.11 offers most tools, MCP tools included, through its Tool Search: the
model finds one with `tool_search` or `tool_describe` and runs it with `dispatch_action`,
naming it by catalog ID, `mcp:<server>:<server>__<tool>` for an MCP tool. The parser
attributes such a call to the MCP tool it ran.

A `sessions_spawn` result names the session key of the child it started, and the store's
`session_nodes` maps that key to the child's session ID and to the key of the session that
spawned it. A child's first user message is the task as OpenClaw delegated it. Any other
session in the store is named in `parse_issues`. In a `--local` run, though, 2026.11.11
starts no child: `sessions_spawn` needs OpenClaw's own gateway runtime and returns
`published reply runtime missing for main`, which the model receives as the call's result.

The model's `input` is the `input` setting. Unset, OpenClaw takes the model to be
text-only, even one its catalog lists as taking images, and drops every image, an MCP
screenshot included.

The CLI starts in `[agent].workdir` when a Task sets one, but its tools, its shell
included, resolve paths against its own workspace, `.openclaw-orbit/workspace`, where its
Skills live.

OpenClaw 2026.11.11 grows to 1.4–1.7 GB as it works, and its workers hold about 0.3 GB more.
The Linux base image's desktop already uses about 650 MB, so a short Task's Sandbox peaked
at about 3.3 GB. In a 2 GiB Sandbox the kernel OOM-kills the CLI part-way through a turn;
run it in at least 4 GiB. Orbit sets `OPENCLAW_NO_RESPAWN=1` because OpenClaw's launcher
otherwise runs the CLI as a second, detached Node process and exits 1 without a message when
that child dies from a signal; with it an OOM kill reports exit code 137. It also sets
`OPENCLAW_PATH_BOOTSTRAPPED=1`: OpenClaw's PATH bootstrap would put the directory of the
Node.js it runs on, and `/usr/bin` and `/bin`, ahead of the PATH its tools inherit, so the
agent's commands would find Orbit's Node.js rather than the image's.

OpenClaw 2026.11.11 needs Node.js 24.16 or later, so the Harness carries Node.js 24.22.3.
Orbit writes `tools.exec.mode = "full"`, under which commands run without approval prompts,
and `models.catalogRefresh.enabled = false`, so OpenClaw fetches no hosted model catalog or
prices.

OpenClaw 2026.11.11 puts OpenAI's hosted `web_search` in a request only when the model's
base URL is OpenAI's own, so behind the Gateway it never does. Its managed `web_search`
needs a search provider's key, which a Sandbox never holds, so it is not offered at all, in
`open` Tasks too. `x_search` would run xAI's search with an xAI key and is not offered
without one; `web_fetch` fetches from inside the Sandbox. All of them stay under the
Sandbox's network policy.
