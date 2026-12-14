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

Antigravity CLI, with a personal Google login: start `agy` with a home of its own, choose
Google OAuth, paste the code the browser shows, and quit once it is signed in.

```bash
mkdir -p .orbit/auth/antigravity-cli
HOME="$PWD/.orbit/auth/antigravity-cli" agy
```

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

To use the checkout login with each [Task's Agent Judge](../specs/verification.md#judge-tools),
put this in the Run configuration or pass `--set verification.agent.authentication=subscription`.

```toml
[verification.agent]
authentication = "subscription"
```

To supply the Judge yourself, include its full declaration in the same table. Use
`adapter = "codex-cli"` with `provider = "openai"`, or `adapter = "claude-code"` with
`provider = "anthropic"`, and choose a model your plan includes. The default is `"api-key"`,
even when a login exists or the solver uses a subscription. The setting also applies to
validation, calibration and `orbit reverify`.

A missing or unusable login refuses the Run before it starts, whether or not a verifier is
seen to call the Judge. Where a selected verifier calls it, preflight also makes one small
streaming call to check that a Codex subscription serves the Judge's model. A Claude Code
setup token serves only Claude Code itself, which checks the token and the model when it
runs in the verifier. A rejection fails verification, and the Run never substitutes an API
key or another model. Judge model calls appear as `purpose: judge` in the episode transport
trace, and each observed Judge's `authentication` is recorded in `lock.json`.

On a cluster, each episode's job uses and refreshes the dispatcher's `.orbit/auth` in place,
so that directory must be on the shared file system.

## Limits

- Quota, billing and account concurrency are the provider's. A usage limit is not tried
  again, and an agent whose CLI stops on one ends `env_error`, unscored
  ([Gateway](../../packages/orbit-run/src/orbit/run/gateway/README.md#provider-failures)).
- Codex's subscription endpoint takes no `max_output_tokens`: a token ceiling refuses the
  next call but cannot cut the current response short.
- A Judge and a solver of the same Harness share its one login, and with it the plan's
  quota and concurrency.
- Concurrent refreshes of one login take a `flock` on a file beside it. On a cluster whose
  shared file system does not honor `flock` across nodes, two jobs can spend the same
  refresh token at once, and one of them may be refused.
- The Codex, Grok and Antigravity subscription endpoints are private and matched to the CLI
  version Orbit pins; another version, for a solver or a Judge, may fail with a
  compatibility error.
- Orbit reads only the files above, never a login a CLI keeps in the macOS Keychain or the
  Windows Credential Manager.
