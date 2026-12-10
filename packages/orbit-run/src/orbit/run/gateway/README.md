# Gateway

The Gateway is the only model-traffic entry point a Task Sandbox reaches. Each episode
gets a short-lived bearer token and a URL; the Host Gateway selects the upstream,
authenticates to it, enforces limits, records usage and writes the Transport Trace. API-key
and subscription modes share the Sandbox-side protocol; only the upstream authentication
differs, which `orbit.run.subscription` loads and refreshes
([Subscription authentication](../../../../../../docs/guides/subscription-auth.md)). The
rules the Gateway follows are in [Security](../../../../../../docs/specs/security.md) and
[Trace](../../../../../../docs/specs/trace.md#transport-trace); this file records how each
dialect meets them.

## Dialects

| Dialect | Sandbox-side route | Episode token in | Model imposed in | Stream complete at | Body ceiling |
|---|---|---|---|---|---|
| `anthropic` | `POST /v1/messages` | `Authorization: Bearer` or `x-api-key` | body `model` | `message_stop` | 128 MiB |
| `openai-chat-completions` | `POST /v1/chat/completions` | `Authorization: Bearer` or `x-api-key` | body `model` | `[DONE]` | 512 MiB |
| `openai-responses` | `POST /v1/responses` | `Authorization: Bearer` or `x-api-key` | body `model` | `response.completed` or `response.incomplete` | 512 MiB |
| `gemini` | `POST {prefix}/v1beta/models/{model}:{method}` ([Gemini](#gemini)) | `x-goog-api-key` or `?key=` | the `{model}` path segment | a candidate's `finishReason` or the prompt's `blockReason` | 100 MiB |

- A `GET` at any path ending in `/models`, such as `/v1/models` or `/muse-code/models`,
  lists only the imposed model, so a CLI that fetches a catalog first sees what its calls
  will receive. `GET /healthz` answers without a token.
- An unknown token gets 401, a suspended session's 403, and another dialect's route 404.
- A dialect's body ceiling is the largest request its provider documents, so the Gateway,
  which holds each body whole, is never the tighter limit.
- A stream that ends without its terminal event, or with an in-band error, is recorded
  `failed` and not kept for replay, so the client's retry is forwarded.
- After 15 s of upstream silence the Gateway writes an SSE comment line to a streaming
  client, which event-stream parsers ignore; the recorded body, the usage and any replay
  stay the provider's bytes. A `gemini` stream gets none: Antigravity CLI rejects a
  comment line as an invalid chunk and fails the turn.

Beyond imposing the model, the Gateway changes a request only where its dialect needs it.
It replaces the authentication and hop-by-hop headers and forwards the client's others.

- A streaming Chat Completions request gets `stream_options.include_usage = true`, the only
  way it reports usage on a stream, and a legacy `max_tokens` becomes
  `max_completion_tokens`.
- The ChatGPT Codex subscription backend rejects `max_output_tokens`, so the field is
  dropped there; the Gateway accounts the completed response and refuses the next call
  once an output ceiling is reached.
- A request without an output ceiling is forwarded without one.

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
| `server_error` | another 5xx, or another error inside a 2xx stream |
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

Unless the Task's network is `open` or the session is a Judge's, a request that asks the
provider to reach the network on the agent's behalf is refused as `web_tools` before it
reaches the provider; the error names what was refused. Otherwise it is forwarded
unchanged. What each dialect refuses, as the providers Orbit ships document it:

| Dialect | Refused |
|---|---|
| `anthropic` | a tool whose `type` starts with `web_search` or `web_fetch`; `mcp_toolset` and a non-empty `mcp_servers`; DeepSeek's `deepseek_web_search` and `deepseek_read_url`; an image or document whose `source` is a `url`, in a message or a `tool_result` |
| `openai-responses` | a tool whose `type` starts with `web_search` (OpenAI's, Meta's, xAI's and Qwen's, `external_web_access: false` included); `mcp`; xAI's `x_search`; Qwen's `web_extractor` and `image_search`; DeepSeek's `deepseek_web_search` and `deepseek_read_url`; a hosted `shell` or `code_interpreter` whose `network_policy` names a type other than `disabled`; any of these in an input item's `tools`; an `input_image` with an `http(s)` URL and an `input_file` with a `file_url` |
| `openai-chat-completions` | `web_search_options` (OpenAI); `enable_search` when true (DashScope); `search_parameters` unless its `mode` is `off` (xAI); a `web_search` tool (Z.ai) and a `builtin_function` such as `$web_search` (Moonshot); DeepSeek's `deepseek_web_search` and `deepseek_read_url`; an `image_url` or `video_url` part with an `http(s)` URL |
| `gemini` | `googleSearch`, `googleSearchRetrieval`, `urlContext`, `googleMaps` and `mcpServers`, in either JSON spelling; a `fileData` whose URI is `http(s)` |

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

## Native Antigravity model egress

A trusted process that already controls the model traffic can use the Host Gateway's
existing episode limits. Open `gateway.antigravity_egress(session, directory)` as an
async context manager with a registered Gemini agent session and a host-controlled
directory. It yields a private Unix socket for that episode. The forwarder needs
exclusive control of the native client's model path, including background calls.
It must enforce the episode model and request policy, and coalesce or replay
duplicates before requesting a new upstream call. Socket access grants the right
to spend the episode budget and report usage. Keep it outside the Sandbox.

Use one connection per logical call and send one JSON object per line.

1. Send `model` and `request_digest` (lowercase hexadecimal SHA-256). Forward only
   after receiving `{"status":"allowed","call_id":"…"}`. A refusal includes the
   existing limit name. Requests compete for the same budget as the episode's
   ordinary Gateway requests.
2. On that connection, return the terminal `http_status` and `status` (`answered`
   or `failed`). Report provider-measured `usage` with `input_tokens` and
   `output_tokens`, including thinking tokens in output. Optional cache counts
   are included in input. A 2xx response, including a failed stream, requires
   usage. A recognized provider failure can carry `upstream_error`, and a
   provider refusal of the request itself counts as answered. The peer may also
   provide a `response_digest` and `provider_response_id`.
3. Wait for `recorded` with the matching call ID before releasing the response
   to the client. If the peer cannot determine the outcome after admission,
   close the connection. The Gateway revokes that session and refuses to export
   an incomplete accounting snapshot. Start a new episode to recover.

The socket carries digests and accounting metadata only. Raw-payload and exact-token
evidence modes require the ordinary model transport. The stock CLI's personal-login
mode does not implement this exchange. Using a local Google login with the public
`orbit run` command still requires a supported native model transport.
