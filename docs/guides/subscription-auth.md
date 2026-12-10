# Subscription authentication

Claude Code, Codex CLI, Grok Build and Antigravity CLI can run Tasks on an existing consumer
subscription instead of an API key. Orbit uses a login of its own, kept in
`.orbit/auth/<harness>/` beside the `.env` it reads (the checkout's, or the one
`ORBIT_ENV_FILE` names), and never reads or changes your ordinary `~/.claude`, `~/.codex`
or `~/.grok` profile, or Antigravity's ordinary `~/.gemini` login. `.orbit/` and `.env` are
gitignored.

## Log in once

From the checkout's root:

```bash
mkdir -p .orbit/auth/claude-code .orbit/auth/codex-cli .orbit/auth/grok-build
```

Claude Code: make a setup token, then put it in `.env` under the `ORBIT_` name, so that it
never collides with a `CLAUDE_CODE_OAUTH_TOKEN` your own Claude Code reads.

```bash
CLAUDE_CONFIG_DIR="$PWD/.orbit/auth/claude-code" claude setup-token
```

```dotenv
ORBIT_CLAUDE_CODE_OAUTH_TOKEN=...
```

Codex CLI, with a ChatGPT login, and Grok Build:

```bash
CODEX_HOME="$PWD/.orbit/auth/codex-cli" codex login
GROK_HOME="$PWD/.orbit/auth/grok-build" grok login
chmod 0600 .orbit/auth/codex-cli/auth.json .orbit/auth/grok-build/auth.json
```

Antigravity CLI, with a personal Google login:

```bash
mkdir -p .orbit/auth/antigravity-cli
HOME="$PWD/.orbit/auth/antigravity-cli" agy login
chmod 0600 .orbit/auth/antigravity-cli/.gemini/antigravity-cli/antigravity-oauth-token
```

Keep the official `agy` executable on the Host's `PATH`. To renew this login, Orbit runs
its read-only `usage --json` command in a temporary Host home containing only the isolated
profile. This does not run a Task, execute agent tools, or generate model responses.

Orbit refuses a credential file that is a symbolic link, belongs to another user, or gives
the group or others any access. It refreshes Codex, Grok and Antigravity tokens when they
near expiry or are rejected, so concurrent episodes and Runs can share one login. A Claude
Code setup token is not refreshed: make a new one when it is revoked or expires.

## Run Tasks

```bash
uv run orbit run TASK --agent claude-code --auth subscription
uv run orbit run TASK --agent codex-cli --auth subscription -n 4 --concurrency 4
uv run orbit run TASK --agent antigravity-cli --auth subscription --model gemini-4-neon
```

`--auth` sets `agent.authentication`, which is `auto` by default: the subscription when its
login is present, otherwise the preset provider's `ORBIT_<PROVIDER>_API_KEY`. `api-key`
always bills the API key. Under `subscription`, a missing or unusable login refuses the Run
before it starts, and a login the provider rejects or a model the subscription does not
include ends the episode `env_error`; Orbit never falls back to an API key or another model.
Each episode's `lock.json` records the mode used as `agent.authentication.effective`.

The CLI in the Sandbox still talks only to the episode's Gateway, and the subscription's
credential stays on the Host
([Security](../specs/security.md#3-provider-credentials-stay-on-the-host)). A subscription
always goes to the provider's own subscription endpoint, never to an
`ORBIT_<PROVIDER>_BASE_URL`.

## Agent Judges

To use the checkout login for an Agent Judge, add `authentication = "subscription"` to its
`[verification.agent]` section. Use `adapter = "codex-cli"` with `provider = "openai"`, or
`adapter = "claude-code"` with `provider = "anthropic"`. Set `version` to the exact pin in
the [Harness index](../../packages/orbit-run/src/orbit/run/harnesses/README.md) and choose
a model your plan includes. The default is `"api-key"`, even when a login exists or the
solver uses a subscription. The setting also applies to validation, calibration and
`orbit reverify`.

Codex preflight makes one small streaming model call against the selected subscription
when a selected verifier calls the Agent Judge. Claude preflight checks the pin and the
presence of the setup token. The official Claude Code program first checks token validity
and model access when it runs in the verifier. A rejection fails verification and the Run
never substitutes an API key or another model. Judge model calls consume the Judge's plan
quota and appear as `purpose: judge` in the episode transport trace. Each observed Judge's
`authentication` is recorded in `lock.json`.

On a cluster, the Codex login directory must be visible to the trusted Gateway job at the
same path as on the dispatcher. The profile and refresh lock stay in that directory.

## Limits

- Quota, billing and account concurrency are the provider's. A usage limit is not tried
  again, and an agent whose CLI stops on one ends `env_error`, unscored
  ([Gateway](../../packages/orbit-run/src/orbit/run/gateway/README.md#provider-failures)).
- Codex's subscription endpoint takes no `max_output_tokens`: a token ceiling refuses the
  next call but cannot cut the current response short.
- The Codex, Grok and Antigravity subscription endpoints are matched to the CLI version
  Orbit pins; another `agent.version` may fail with a compatibility error.
- Orbit reads only the files above, never a login a CLI keeps in the macOS Keychain or the
  Windows Credential Manager.
