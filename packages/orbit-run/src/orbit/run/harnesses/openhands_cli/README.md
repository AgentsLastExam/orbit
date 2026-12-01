# OpenHands CLI

Runs `openhands --headless --json --override-with-envs --resume <id> --file <prompt>`. The
pinned version is the CLI's final release: upstream has marked it unmaintained in favor of a
browser application. It ships as PyInstaller binaries for Linux and macOS, and upstream
supports Windows only through WSL, so this Harness runs on Linux and macOS. The image must
provide Git.

The model comes from `LLM_MODEL`, `LLM_BASE_URL` and `LLM_API_KEY`, which make the CLI
build its default agent around the episode Gateway; nothing else about that agent is
configurable without replacing its definition, so the Harness has no settings.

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
