# Antigravity CLI

Orbit runs Google's Antigravity CLI, `agy`, inside the Task Sandbox. API-key mode uses
stream-json input and output; subscription mode uses its native ACP interface and
`--cloud_code_endpoint` to route requests through the Host Gateway. Both use only the
episode token inside Work. The personal Google login and its refresh token remain on the
Host, where the Gateway applies the same call and token limits as for API keys.

Subscription mode uses the native model catalog, with the configured effort in its model
ID: `gemini-4-neon` with `high` selects `gemini-4-neon-high`. With `effort = "default"`,
name the full native catalog ID; a bare model requires an explicit effort. An unavailable
model or effort fails visibly. The native conversation,
Work-local tools, Skills and MCP configuration are preserved; continuation loads the exact
ACP session ID from the existing native files. The Work-side OAuth-shaped file contains
only an expiring episode credential, and Orbit removes it before retaining a Sandbox.

In API-key mode any Gemini model runs: the Gateway sends the run's model upstream whatever
model agy names.
agy names only an entry of its catalog (`agy models`) or a custom `gemini-api://<model>`, so
its `--model` is the run's model's catalog entry, such as `gemini-3.1-pro` for
`gemini-3.1-pro-preview`, and otherwise `gemini-api://<model>`. The name sets the request
parameters agy sends, such as its thinking configuration and output limit; agy's prompts
and tools are the same for every model. Where the name is not the run's model, the RunLock
records it as `agent.native_model`.

Settings: `effort` (default `high`) is agy's `--effort` in API-key mode; `default` omits it.
Subscription mode selects the corresponding native model ID as described above. agy refuses an
effort the model's entry lacks, such as `medium` for `gemini-3.1-pro`, and the run fails
with agy's message, as it does with the API's own error. `auto_compact_threshold` and
`max_output_tokens` set `AGY_CLI_AUTO_COMPACT_OVERRIDE` and
`AGY_CLI_MODEL_MAX_OUTPUT_TOKENS`.

- agy compacts past 512,000 tokens unless the model's window is smaller. It applies an
  output ceiling only to a model outside its catalog, which otherwise asks for 65,536, so
  Orbit refuses `max_output_tokens` for a catalog model and in subscription mode. agy takes
  a window only from a
  custom-model entry, which Orbit does not write, so there is no `context_window`.

- `search_web` has Google Search run on Google's side, and no agy setting removes it.
  Unless the Task's network is `open`, a `PreToolUse` hook denies every call to it,
  subagents' included: the model still sees the tool, and a call returns the refusal.
  agy's other web tools, such as `read_url_content`, fetch from inside the Sandbox.
- agy inlines only a small MCP image. A larger one, such as a full desktop screenshot,
  is saved to a file whose path the model receives, and reaches the model only when it
  opens that file with `read_file`.
