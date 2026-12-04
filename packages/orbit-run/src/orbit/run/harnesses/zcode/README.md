# ZCode

Z.ai publishes no CLI package; its only official distribution is the desktop release,
whose installers carry the CLI as one JavaScript bundle, byte-identical on every platform.
Orbit takes that bundle and its built-in provider file from the release's Linux `.deb`,
each accepted only by its pinned digest, and runs it on its own Node.js on every system,
as `zcode --mode yolo --output-format stream-json`.

Settings: `disallowed_tools`, `workflow_mode`, `toolsearch_mode`, and `input_format`,
`context_window` and `max_output_tokens`, laid over the catalog's `inputFormat`,
`contextWindow` and `maxOutputTokens.max` for the run's model.

- A model the catalog does not list has a window of 1,000,000 and an output ceiling of
  128,000. ZCode compacts once the context reaches the window less 13,000 and less the
  output ceiling, counted as 21,000 at most; no setting moves that, so it has no
  `auto_compact_threshold`.

- The model route is a personal provider file named by
  `ZCODE_PERSONAL_PROVIDER_CONFIG_FILE`. ZCode reads only a literal API key there, so the
  file holds the episode token, readable by the agent account alone and never mirrored.
  The preset speaks `anthropic` to the `zai` model provider, Z.ai's own endpoint.
- ZCode looks up in its own model catalog whether a model takes images and sends none to
  a model the catalog does not list as taking them, `claude-sonnet-4-5` among them.
  `input_format`, such as `{ supports_image = true }`, is laid over the catalog's entry
  for the run's model.
- ZCode inlines an MCP tool's image only up to 200 KiB of base64. A larger one, such as a
  full-size `cua-desktop` screenshot, is saved under `.zcode/cli/artifacts`, and the model
  receives its path, which its `Read` tool then shows as an image.
- Headless ZCode takes the prompt only as an argument, so the OS's argument limits bound
  it (128 KiB on Linux, about 32,000 characters for a Windows command line); a longer
  prompt fails at launch instead of being truncated.
- `WebSearch` is a request of its own carrying the provider's `web_search` server tool,
  which ZCode encodes only for Anthropic Messages and offers only to a model whose
  `supportsNativeWebSearch` is true. The provider file sets it true when the Task's network
  is `open` and the dialect is `anthropic`, false otherwise. `WebFetch` fetches from
  inside the Sandbox.
- ZCode sends telemetry only when OTLP variables are set, and the command unsets them.
- The store records no response ID, so no step links to a Gateway call.
