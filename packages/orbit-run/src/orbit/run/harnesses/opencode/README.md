# OpenCode

Runs OpenCode 2 (the older `opencode-ai` package carries only OpenCode 1) from the platform
build of its `@opencode/cli-<platform>` package, the `-baseline` one on an x86-64 CPU
without AVX2. Each invocation is `opencode run --standalone --format json --auto` with the
prompt on stdin. `--standalone` gives it a loopback server of its own that ends with it,
and `--auto` approves every permission. A question the model asks is cancelled with a note
to carry on; any other request for input is cancelled and fails the invocation.

Orbit's configuration reaches OpenCode as `OPENCODE_CONFIG_CONTENT`, which outranks a
workspace's own `opencode.json` and `.opencode`. It defines one provider, `orbit`, the
episode Gateway, and a policy that makes every other provider unusable, OpenCode's keyless
hosted models included. The catalog refresh, the updater, session sharing and the
discovery of local Ollama, LM Studio and vLLM servers are off. Orbit installs the ripgrep
build OpenCode would download on its first search before the network is sealed.

Settings: `reasoning_effort`, `context_window`, `auto_compact_threshold`,
`max_output_tokens`, `input`, `max_steps` and `web_search` (default `off`).

- A `reasoning_effort` declares that one level as the model's reasoning capability and
  selects the variant OpenCode builds from it; a level OpenCode builds no variant of for
  the model fails the invocation.
- `context_window`, `max_output_tokens` and `input` are the model's `limit.context`,
  `limit.output` and `capabilities.input`; unset, OpenCode assumes 200,000, asks for
  32,000 and sends images. It asks for 256,000 output tokens at most, and less when the
  window has less room. `max_steps` is the `build` agent's `steps`, after which OpenCode
  asks for a final answer without tools.
- OpenCode takes the threshold as `compaction.buffer`, the room it leaves below the window,
  so Orbit writes `context_window` less `auto_compact_threshold` there and takes a threshold
  only with a `context_window`. Unset, it compacts 15% or at least 16,000 below the window.
  It may write the summary in the background up to 60,000 tokens before the threshold.
- A model whose name contains `#`, OpenCode's variant separator, fails before launch.
- MCP tools are on the model's tool list (`codemode: false`); under OpenCode's default Code
  Mode a script would call them and the session would keep no results. Two servers whose
  names OpenCode spells alike, such as `a.b` and `a_b`, are refused, and so is a server
  value containing `{env:` or `{file:`, which OpenCode would substitute.
- OpenCode has no provider-side search. Its `websearch` tool calls a search service from
  the Sandbox, under the Task's network policy, and asks the user to pick one on first use,
  which fails headless, so `web_search = "off"` removes the tool. `exa`, `firecrawl`,
  `parallel`, `tavily` or `tinyfish` selects that service, with its key in the Task
  variable `EXA_API_KEY`, `FIRECRAWL_API_KEY`, `PARALLEL_API_KEY`, `TAVILY_API_KEY` or
  `TINYFISH_API_KEY` (TinyFish works without one); `random` keeps to one it can use until
  that one is rate limited.
- OpenCode titles a new session with a call of its own, which makes no step. When an
  invocation ends before it completes, the Gateway records a failed call and the next
  invocation makes it again.
- The export records no response ID, so no step links to a Gateway call.
