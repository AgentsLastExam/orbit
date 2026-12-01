# Droid

Runs Factory's `droid exec --output-format stream-json` with `--file` reading the prompt,
from the platform binary of the npm package `droid` (the `-baseline` build on an x86-64
CPU without AVX2). `FACTORY_HOME_OVERRIDE` keeps Droid's state in `.droid-orbit/.factory`,
whose `settings.json` holds one BYOK custom model: the episode Gateway, through Droid's
`anthropic`, `openai` (Responses) or `generic-chat-completion-api` provider.

Settings: `max_output_tokens`, `disabled_tools` and `no_image_support`.

- No Factory account is involved. Droid still contacts Factory's API and telemetry hosts,
  which a sealed Sandbox refuses and an `open` one lets through.
- Task subagents need a signed-in Factory user, so Orbit always removes the `Task` tool.
- Unset, `no_image_support` lets Droid send an `anthropic` or `openai` model images
  whatever its name, and replace every image for a Chat Completions model, an MCP
  screenshot included, with a note that the model takes none.
- A stdio MCP server that declares a working directory is refused: Droid cannot set one.
- On Windows, Droid's `Execute` tool runs PowerShell.
- Droid has no provider-side network tool under this configuration.
- Droid records no per-call usage or response ID, so steps carry no metrics and none links
  to a Gateway call; the trajectory's final metrics add up each invocation's usage.
