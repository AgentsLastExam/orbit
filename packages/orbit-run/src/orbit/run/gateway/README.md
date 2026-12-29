# Gateway

The Gateway is the only model-traffic entry point a Task Sandbox reaches. Each episode
gets a short-lived bearer token and a URL; the Host Gateway selects the upstream,
authenticates to it, enforces limits, records usage and writes the Transport Trace. API-key
and subscription modes share the Sandbox-side protocol; only the upstream authentication
differs, which `orbit.run.subscription` loads and refreshes
([Subscription authentication](../../../../../../docs/guides/subscription-auth.md)). A
personal Antigravity login is the exception: it serves only agy's native protocol, the
`antigravity` dialect. The
rules the Gateway follows are in [Security](../../../../../../docs/specs/security.md) and
[Trace](../../../../../../docs/specs/trace.md#transport-trace); this file records how each
dialect meets them.

## Web search

The [Run's optional server](../../../../README.md#web-search) accepts stateless
Streamable HTTP MCP requests at `POST /mcp/web-search` with the active agent's bearer
token. It rejects browser origins, batches and request bodies over 64 KiB. Only the
Host adds the service key. It calls Serper Search and Scrape or Tavily Search and
Extract at fixed HTTPS endpoints, with no upstream redirect or automatic retry.
The search service retrieves the page remotely. The Gateway never opens the supplied URL.

Each tool accepts one string up to 4,096 characters. Requests time out after 30 seconds.
The Gateway rejects upstream bodies over 4 MiB and marks page text truncated after
50,000 characters. A failure returns a tool error without the provider's response body.
Discovery, invalid arguments and calls refused at the episode cap cost no allowance.
A valid call spends one unit before dispatch, so concurrent calls cannot exceed the cap.

## Dialects

| Dialect | Sandbox-side route | Episode token in | Model imposed in | Stream complete at | Body ceiling |
|---|---|---|---|---|---|
| `anthropic` | `POST /v1/messages` | `Authorization: Bearer` or `x-api-key` | body `model` | `message_stop` | 128 MiB |
| `openai-chat-completions` | `POST /v1/chat/completions` | `Authorization: Bearer` or `x-api-key` | body `model` | `[DONE]` | 512 MiB |
| `openai-responses` | `POST /v1/responses` | `Authorization: Bearer` or `x-api-key` | body `model` | `response.completed` or `response.incomplete` | 512 MiB |
| `gemini` | `POST {prefix}/v1beta/models/{model}:{method}` ([Gemini](#gemini)) | `x-goog-api-key` or `?key=` | the `{model}` path segment | a candidate's `finishReason` or the prompt's `blockReason` | 100 MiB |
| `antigravity` | `POST /v1internal:{method}` ([Antigravity](#antigravity)) | `Authorization: Bearer` | body `model` | as `gemini`, inside the envelope's `response` | 100 MiB |

- A `GET` at any path ending in `/models`, such as `/v1/models` or `/muse-code/models`,
  lists only the imposed model, so a CLI that fetches a catalog first sees what its calls
  will receive. `GET /healthz` answers without a token.
- An unknown token gets 401, a suspended session's 403, and another dialect's route 404.
- A dialect's body ceiling is the largest request its provider documents, so the Gateway,
  which holds each body whole, is never the tighter limit.
- A reply with an in-band error, including a JSON error under HTTP 200, or a stream that
  ends without its terminal event is recorded `failed` and not kept for replay, so the
  client's retry is forwarded.
- A retry that arrives while its call is in flight waits for that call's answer. If the
  provider has not answered the call and its client has gone, as when a client's idle
  timer gave up on a provider that stalled, the retry is forwarded in its place and the
  stalled call is cancelled and recorded `failed`.
- After 15 s of upstream silence between events, the Gateway writes an SSE comment line
  that event-stream parsers ignore. A pause inside an event gets no comment, so a partial
  JSON line stays intact. Recording, accounting and replay use only the provider's bytes.
  A `gemini` stream gets none:
  Antigravity CLI rejects a comment line as an invalid chunk and fails the turn.

Beyond imposing the model, the Gateway changes a request only where its dialect needs it.
It replaces the authentication and hop-by-hop headers and forwards the client's others.

- A streaming Chat Completions request gets `stream_options.include_usage = true`, the only
  way it reports usage on a stream, and a legacy `max_tokens` becomes
  `max_completion_tokens`.
- The ChatGPT Codex subscription backend rejects `max_output_tokens`, so the field is
  dropped there; the Gateway accounts the completed response and refuses the next call
  once an output ceiling is reached.
- A request without an output ceiling is forwarded without one.

Anthropic reports server-side compaction separately in `usage.iterations`. Orbit
adds those iterations to the ordinary totals for the call, including cache usage,
so the Run's limits cover both the summary and the decision.

## Refusals

Each refusal is a `refused` call in the Transport Trace naming its `refusal_limit`, and
its error body takes the dialect's own format, a Google error with an `ErrorInfo` detail
for Gemini, so a client reports it as it would the provider's.

| `refusal_limit` | Refused when | Status | `gemini` status |
|---|---|---|---|
| the limit's name | a Gateway limit was reached | 429 | 400 `FAILED_PRECONDITION` |
| `request_bytes` | the body exceeds the dialect's ceiling; it is still read to its end | 413 | 400 `FAILED_PRECONDITION` |
| `web_tools` | the request asks for a [provider-side network tool](#provider-side-network-tools) | 400 | 400 `FAILED_PRECONDITION` |
| `unsupported_method` | a [Gemini](#gemini) method the Gateway does not forward | — | 404 `NOT_FOUND`, or 400 `INVALID_ARGUMENT` for a stream without `alt=sse` |
| `session_suspended` | the session is closed for now, as the agent's is between its turns | 403 | 403 `PERMISSION_DENIED` |

The first three carry `x-should-retry: false`, since they do not lift by waiting, so SDKs
stop retrying them. Gemini gets 400 rather than 429 because Antigravity CLI retries a 429
for minutes but fails a 400 at once.

## Provider failures

A call the model provider failed is recorded with its `upstream_error`, from its status, its
error and, for Anthropic, its headers:

| `upstream_error` | Failure |
|---|---|
| `quota` | the account's own limit, as below |
| `overloaded` | 529, or a 429, 5xx or in-stream error that names overload or capacity |
| `rate_limited` | another 429, or a 5xx or in-stream error containing `rate_limit` |
| `server_error` | another 5xx, or another error inside a 2xx reply |
| `unreachable` | the provider not reached, or its stream cut off before its end |

Any other 3xx or 4xx is the provider's refusal of the request itself: it has no
`upstream_error`, and the call counts as answered. A quota is:

- `anthropic`: a `billing_error`, a credit balance too low, or a subscription's usage limit
  (`anthropic-ratelimit-unified-status: rejected` with no overage allowed);
- `openai-responses` and `openai-chat-completions`: the code or type `insufficient_quota`,
  or ChatGPT's `usage_limit_reached` or `usage_not_included`;
- `gemini`: a `QuotaFailure` for a per-day quota; a per-minute one is a rate limit.

From the first call the provider fails until it answers one, the Gateway sends an agent's
failed call again before any byte of it reached the client: after 1, 2, 4, 8, 16 and 32 s,
or the longer wait `retry-after-ms` (milliseconds) or `retry-after` (seconds) names, each
cut to what is left of one minute from that first failure (`OUTAGE_RETRY_SEC`). Each try is
a failed call of its own in the trace. It does not retry a quota, a named wait past the
minute, a call whose client went away or whose session was suspended, or a Judge's call,
which its Judge retries under its own deadline. Past the minute the failure reaches the
client as the provider sent it, and the CLI's own retries decide; they differ widely, which
is why the Gateway's minute is the same for every CLI (see the
[Claude Code](../harnesses/claude_code/README.md) and
[Codex CLI](../harnesses/codex_cli/README.md) READMEs). A stream the provider began is not
sent again: it is recorded `failed` and its client retries it. A 401 on a Codex or Grok
subscription refreshes the token once and sends the call again.

The session holds the failure until the provider answers a call, and the episode protocol
reads it when the agent's program stops.

## Provider-side network tools

The Gateway allows provider-side network tools for Judges and for agents whose Task
network is `open` and whose Run has not selected the built-in search server. Otherwise
it refuses the request as `web_tools` before forwarding and names the tools it refused.
Each dialect checks the following fields.

| Dialect | Refused |
|---|---|
| `anthropic` | a tool whose `type` starts with `web_search` or `web_fetch`; `mcp_toolset` and a non-empty `mcp_servers`; DeepSeek's `deepseek_web_search` and `deepseek_read_url`; an image or document whose `source` is a `url`, in a message or a `tool_result` |
| `openai-responses` | a tool whose `type` starts with `web_search` (OpenAI's, Meta's, xAI's and Qwen's, `external_web_access: false` included); `mcp`; xAI's `x_search`; Qwen's `web_extractor` and `image_search`; DeepSeek's `deepseek_web_search` and `deepseek_read_url`; a hosted `shell` or `code_interpreter` whose `network_policy` names a type other than `disabled`; any of these in an input item's `tools`; an `input_image` with an `http(s)` URL and an `input_file` with a `file_url` |
| `openai-chat-completions` | `web_search_options` (OpenAI); `enable_search` when true (DashScope); `search_parameters` unless its `mode` is `off` (xAI); a `web_search` tool (Z.ai) and a `builtin_function` such as `$web_search` (Moonshot); DeepSeek's `deepseek_web_search` and `deepseek_read_url`; an `image_url` or `video_url` part with an `http(s)` URL |
| `gemini` | `googleSearch`, `googleSearchRetrieval`, `urlContext`, `googleMaps` and `mcpServers`, in either JSON spelling; a `fileData` whose URI is `http(s)` |
| `antigravity` | as `gemini`, in the envelope's `request` |

Client tools pass whatever their name, as do provider tools documented to have no network,
such as code execution, `file_search`, tool search and image generation, and data given
inline, such as a base64 image. A model that searches by itself, such as
`gpt-5-search-api`, is the operator's choice of model, which the Gateway does not judge.

## Gemini

- The route matches at the Gateway root or below any path prefix the client keeps in its
  base URL; the prefix is not forwarded. Every `v1beta` path is Gemini's, so
  `GET /v1beta/models` is refused rather than answered as a `/models` catalog.
- `generateContent`, `streamGenerateContent` and `countTokens` are forwarded, each on the
  run's model; a stream must ask for `alt=sse`, the only form whose usage the Gateway
  reads. `countTokens` is recorded as a call with zero tokens and counts toward
  `max_model_calls`. Every other method is refused as `unsupported_method`: `cachedContents`
  and files would store state with Google, `embedContent` would run another model, and the
  `models` listing would name models the run cannot use.
- The body's `model` field is dropped, since the path names the model.

## Antigravity

agy's native RPCs, which a personal Google login serves through its ACP mode.

- `generateContent`, `streamGenerateContent` and `countTokens` are forwarded as for
  `gemini`. The Gateway rebuilds each envelope with the account's project and the run's
  model. The native catalog names a model at an effort `<model>-<effort>`; the effort the
  client names is kept, as other dialects keep a request's reasoning effort.
- Six read-only startup calls run no model and are relayed without being recorded or
  counted: `loadCodeAssist`, which names the account's project, `fetchAvailableModels`,
  answered with only the run's model's entries, `fetchAdminControls`, `fetchUserInfo`,
  `retrieveUserQuotaSummary` and `listExperiments`. A call before `loadCodeAssist` is
  refused. Every other method is refused as `unsupported_method`.
- Upstream gets only the CLI's `user-agent`, `content-type` and `accept` beside the Host's
  authorization, and a redirect is not followed.
