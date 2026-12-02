# Antigravity CLI

Runs Google's Antigravity CLI, `agy`, headless with stream-json input and output, in its
documented Gemini API-key mode aimed at the Gateway. Google-account mode, and with it the
Claude and GPT-OSS models agy serves through Google, is not available: its backend cannot
be redirected to the Gateway.

Any Gemini model runs: the Gateway sends the run's model upstream whatever model agy names.
agy names only an entry of its catalog (`agy models`) or a custom `gemini-api://<model>`, so
its `--model` is the run's model's catalog entry, such as `gemini-3.1-pro` for
`gemini-3.1-pro-preview`, and otherwise `gemini-api://<model>`. The name sets the request
parameters agy sends, such as its thinking configuration and output limit; agy's prompts
and tools are the same for every model. Where the name is not the run's model, the RunLock
records it as `agent.native_model`.

Setting: `effort` (default `high`) is agy's `--effort`; `default` omits it. agy refuses an
effort the model's entry lacks, such as `medium` for `gemini-3.1-pro`, and the run fails
with agy's message, as it does with the API's own error.

- `search_web` has Google Search run on Google's side, and no agy setting removes it.
  Unless the Task's network is `open`, a `PreToolUse` hook denies every call to it,
  subagents' included: the model still sees the tool, and a call returns the refusal.
  agy's other web tools, such as `read_url_content`, fetch from inside the Sandbox.
- agy inlines only a small MCP image. A larger one, such as a full desktop screenshot,
  is saved to a file whose path the model receives, and reaches the model only when it
  opens that file with `read_file`.
- agy asks `gemini-3.1-flash-lite-preview` to title a conversation; the Gateway answers
  with the run's model, and the call makes no step.
