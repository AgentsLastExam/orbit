# Harnesses

A Harness adapts one agent program to Orbit. Autonomous Harnesses launch the program
inside the Task Sandbox and convert its native evidence into ATIF, under the contract in
[Autonomous Harness Integration](../../../../../../docs/specs/autonomous-harness.md).
Policy Harnesses run an agent-owned rollout against Orbit's stepwise Sandbox environment.

| Harness | Pinned program | Preset's model provider | Gateway dialects, preset's first | Subscription |
|---|---|---|---|---|
| `claude-code` | `@anthropic-ai/claude-code@2.1.326` | `anthropic` | `anthropic` | yes |
| `codex-cli` | `@openai/codex@0.146.0` | `openai` | `openai-responses` | yes |
| `grok-build` | `@xai-official/grok@0.2.112` | `xai` | `openai-responses`, `anthropic`, `openai-chat-completions` | yes |
| `openclaw-cli` | `openclaw@2026.11.11`, Node.js 24.22.3 | `openai` | `openai-responses` | no |
| `kimi-code` | `@moonshot-ai/kimi-code@2.3.2`, Node.js 24.15.0 | `moonshot` | `openai-chat-completions`, `anthropic`, `openai-responses` | no |
| `qwen-code` | `@qwen-code/qwen-code@0.26.1`, Node.js 24.15.0 | `qwen` | `openai-chat-completions`, `anthropic`, `openai-responses` | no |
| `muse-code` | Muse Code 1.4.13-R6996.1 release binaries | `meta` | `openai-responses` (Meta's) | no |
| `zcode` | ZCode desktop release 3.16.3 (CLI 0.17.0), Node.js 24.15.0 | `zai` | `anthropic`, `openai-chat-completions`, `openai-responses` | no |
| `droid` | `droid@0.249.0` | `anthropic` | `anthropic`, `openai-chat-completions`, `openai-responses` | no |
| `pi-cli` | `@earendil-works/pi-coding-agent@1.4.0`, Node.js 24.15.0 | `openai` | `openai-chat-completions`, `anthropic`, `openai-responses` | no |
| `dsh` | `@deepseek-ai/dsh@0.2.2-rc.5`, Node.js 24.15.0 | `deepseek` | `openai-chat-completions`, `anthropic`, `openai-responses` | no |
| `forgecode` | ForgeCode v2.14.0 release binaries | `anthropic` | `anthropic`, `openai-chat-completions`, `openai-responses` | no |
| `openhands-cli` | OpenHands CLI 1.16.0 release binaries | `anthropic` | `anthropic`, `openai-chat-completions`, `openai-responses` | no |
| `hermes` | Hermes Agent v0.22.5, installer at commit `bf0203a7` | `openai` | `openai-chat-completions`, `anthropic`, `openai-responses` | no |
| `antigravity-cli` | Antigravity CLI 1.5.22 release binaries | `gemini` | `gemini` | no |
| `opencode` | `@opencode/cli@2.3.2` | `openai` | `openai-chat-completions`, `anthropic`, `openai-responses`, `gemini` | no |
| [`computer-use`](computer_use/README.md) | none (Policy Harness) | `anthropic` (the default) | `anthropic`, `openai-responses`, `gemini`, `openai-chat-completions` | no |
| `oracle`, `nop` | none (built in) | none | none | no |

A pin is its adapter's `DEFAULT_CLI_VERSION`; changing one updates this table. The preset's
model provider names the key the Run needs in `.env`, `ORBIT_<PROVIDER>_API_KEY`
(`ORBIT_ANTHROPIC_API_KEY` for `anthropic`), unless a subscription login serves it.
Subscription means the Harness accepts `agent.authentication = "subscription"`
([Subscription authentication](../../../../../../docs/guides/subscription-auth.md)). Every
CLI Harness resumes its native session; `computer-use`, `oracle` and `nop` do not. Every CLI
Harness declares Linux, Windows and macOS, except `openhands-cli`, Linux and macOS only
(`hermes` has not run on a Windows guest), on each architecture its adapter lists a build
for (`platform_packages`, `release_assets`, or Node.js's builds for a JavaScript program).

Each CLI Harness is a package beside `CliHarness` in `base.py` holding its native
configuration, command line and parser. Its README lists its public settings and only what
a user of that CLI must know: requirements on the image, what it cannot do, how its
provider-side network tools stay off when the Task's network is not `open`, and what its
trajectory lacks. A turn rebuilt from stdout, when the native session is missing, lacks
whatever stdout does not carry, usually times, usage and response IDs.

## MCP transports

Every CLI Harness writes stdio and Streamable HTTP MCP servers in its agent's own
configuration. An SSE server, Harbor's default transport, is written as Harbor's adapter for
the same agent writes it, so a Harbor Task behaves alike in both:

| Harness | SSE server written as |
|---|---|
| `claude-code` | `"type": "sse"` |
| `kimi-code` | `"url"` with `"transport": "sse"` |
| `openclaw-cli`, `openhands-cli` | `"transport": "sse"` |
| `qwen-code` | `"url"`, where Streamable HTTP is `"httpUrl"` |
| `codex-cli`, `grok-build`, `pi-cli`, `hermes`, `antigravity-cli`, `opencode` | its URL alone, which the CLI then speaks Streamable HTTP to |
| `muse-code`, `zcode`, `forgecode`, `droid`, `dsh` | refused: the CLI documents no SSE transport |

A refused server fails the Run before any Sandbox exists, with a message naming the server.
