# OpenHands CLI

Runs `openhands --headless --json --override-with-envs --resume <id> --file <prompt>`. The
pinned version is the CLI's final release: upstream has marked it unmaintained in favor of a
browser application. It ships as PyInstaller binaries for Linux and macOS, and upstream
supports Windows only through WSL, so this Harness runs on Linux and macOS. The image must
provide Git.

The model comes from `LLM_MODEL`, `LLM_BASE_URL` and `LLM_API_KEY`, which make the CLI
build its default agent around the episode Gateway.

Settings: `auto_compact_threshold` and `max_output_tokens`, which set the condenser's
`max_tokens` and the `max_output_tokens` of the agent's model and the condenser's. Either
one makes Orbit write the CLI's default agent with it to `agent_settings.json`, which the
CLI then loads instead of building it; it still sets the model and the tools.

- The condenser also condenses past 80 events, and unset it has no token threshold. The
  model's input window, `max_input_tokens`, is unused by the pinned SDK, so there is no
  `context_window`. Unset, the SDK asks for no output ceiling over OpenAI's APIs and
  LiteLLM for 4,096 tokens over Anthropic Messages for a model it does not know.

- The SDK chooses the wire API from the model name: one containing `gpt-5` or
  `codex-mini-latest` goes over OpenAI Responses, any other OpenAI-routed model over Chat
  Completions. A Gateway dialect that disagrees, other than `anthropic`, fails before
  launch.
- Over Chat Completions a tool's image, such as a `cua-desktop` screenshot, goes in the
  tool message, which OpenAI's API refuses: it takes images in user messages only.
- Whether the model takes images comes from LiteLLM 1.83.14's bundled model map, which
  lists neither `claude-sonnet-5` nor `claude-opus-4-8`: for a model it does not list, the
  SDK drops every image without a note.
- The SDK would clone OpenHands' public skills from a moving branch at every start; Orbit
  puts an empty repository in its cache, so none load.
- The CLI has no provider-side network tool under this configuration.
- Over the `anthropic` dialect LiteLLM makes up the response ID, so those steps do not link
  to their Gateway calls.
