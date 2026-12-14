# Antigravity CLI

Runs Google's Antigravity CLI, `agy`, headless. With an API key it runs with stream-json
input and output in its documented Gemini API-key mode, aimed at the Gateway, and any Gemini
model runs: the Gateway sends the run's model upstream whatever model agy names.
agy names only an entry of its catalog (`agy models`) or a custom `gemini-api://<model>`, so
its `--model` is the run's model's catalog entry, such as `gemini-3.1-pro` for
`gemini-3.1-pro-preview`, and otherwise `gemini-api://<model>`. The name sets the request
parameters agy sends, such as its thinking configuration and output limit; agy's prompts
and tools are the same for every model. Where the name is not the run's model, the RunLock
records it as `agent.native_model`.

A personal Google login (`agent.authentication = "subscription"`) serves only agy's native
protocol, and agy's print mode cannot be pointed away from Google's backend. Orbit therefore
drives each turn through `agy acp --cloud_code_endpoint`, aimed at the Gateway's
[`antigravity` dialect](../../gateway/README.md#antigravity), with a standard-library client
(`_acp_client.py`) that writes agy's login file holding the episode token, opens or, on
continuation, loads the native session, and sends the prompt. agy offers only the models of
its own list that the account's catalog also holds, each named at an effort, such as
`gemini-4-neon-high` or `claude-sonnet-5-5-low`; a turn on another model fails, naming those
agy offers. agy is told `<model>-<effort>`, which the RunLock records as
`agent.native_model`; with `effort = "default"` it is told the run's model as it is.

Settings: `effort` (default `high`) is agy's `--effort`, or with a personal login the
effort its model entry names; `default` omits it. agy refuses an effort the model's entry
lacks, such as `medium` for `gemini-3.1-pro`, and the run fails with agy's message, as it
does with the API's own error. `auto_compact_threshold` and `max_output_tokens` set
`AGY_CLI_AUTO_COMPACT_OVERRIDE` and `AGY_CLI_MODEL_MAX_OUTPUT_TOKENS`.

- agy compacts past 512,000 tokens unless the model's window is smaller. It applies an
  output ceiling only to a model outside its catalog, which otherwise asks for 65,536, so
  Orbit refuses `max_output_tokens` for a catalog model and with a personal login. agy
  takes a window only from a custom-model entry, which Orbit does not write, so there is no
  `context_window`.

- `search_web` has Google Search run on Google's side, and no agy setting removes it.
  Unless the Task's network is `open`, a `PreToolUse` hook denies every call to it,
  subagents' included: the model still sees the tool, and a call returns the refusal.
  agy's other web tools, such as `read_url_content`, fetch from inside the Sandbox.
- agy inlines only a small MCP image. A larger one, such as a full desktop screenshot,
  is saved to a file whose path the model receives, and reaches the model only when it
  opens that file with `read_file`.
