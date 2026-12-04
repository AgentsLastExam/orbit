# Hermes Agent

Runs one `hermes chat --query-file <prompt> --format stream-json --yolo` per invocation,
with `HERMES_HOME` at `.hermes-orbit`. Hermes ships only through its installer, so Orbit
runs the official `install.sh` (`install.ps1` from Git Bash on Windows) at the pinned
commit, whose Python dependencies install hash-verified from its `uv.lock`. The installer
runs in the Sandbox with `curl` and downloads its own uv, CPython, ffmpeg, Node.js and
ripgrep, which takes minutes in a fresh Sandbox; on macOS the image must provide Git.
Windows is declared, as upstream supports it, but has not run on a Windows guest.

Settings: `max_turns`, `reasoning_effort`, `supports_vision`, and `context_window` and
`auto_compact_threshold`, which set `model.context_length` and
`compression.threshold_tokens`.

- Hermes compacts at the lower of `compression.threshold_tokens` and a fraction of the
  window, which Orbit sets to 1; at the whole window Hermes takes 85% of it instead, so the
  threshold holds up to 85% of the window. Unset, Hermes assumes a window of 256,000 for a
  model it does not know and compacts at half the window, at least 75% of one below
  512,000 and at least 64,000 tokens. It refuses a window below 64,000.
- Hermes has no output ceiling: this release removed its settings for one. It asks for no
  ceiling over Chat Completions or Responses and for 128,000 tokens over Anthropic Messages.

- `config.yaml` makes the episode Gateway Hermes' one custom provider and turns off update
  checks, the model catalog, shared telemetry, logins adopted from other agents and
  installs during the run.
- Unset, `supports_vision` leaves Hermes taking the model to be text-only, so a tool's
  image, such as an MCP screenshot, reaches the model only as a `MEDIA:` file path. Over
  Chat Completions Hermes sends a tool's image in the tool message, which OpenAI's API
  refuses; Hermes then retries with a text summary.
- Hermes has no provider-side network tool under this configuration.
- Hermes titles a session with a call of its own after the first turn, which makes no
  step.
- Hermes keeps neither a call's usage nor its response ID, so steps carry no metrics and
  none links to a Gateway call; the final metrics are the last `result` event's totals.
- A `delegate_task` child becomes a subagent trajectory only when its first message is
  the goal of exactly one task its parent's calls name; any other stays raw evidence with
  an `unlinked_subagent` issue.
