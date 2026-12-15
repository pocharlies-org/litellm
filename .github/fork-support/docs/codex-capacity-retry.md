# Retry Codex model capacity errors

Enable this option on the LiteLLM proxy to wait and retry when the ChatGPT Responses endpoint explicitly reports that the selected model is overloaded. The proxy repeats the request with the same model and account. Capacity can still be unavailable when the retry budget expires

## Configuration

Set the following environment variables on the proxy process. Recovery is disabled by default. Only the first line is required to enable it. The remaining lines show the default limits

```dotenv
LITELLM_CODEX_CAPACITY_RETRY_ENABLED=true
LITELLM_CODEX_CAPACITY_RETRY_INITIAL_SECONDS=5
LITELLM_CODEX_CAPACITY_RETRY_MAX_DELAY_SECONDS=60
LITELLM_CODEX_CAPACITY_RETRY_BUDGET_SECONDS=300
LITELLM_CODEX_CAPACITY_RETRY_MAX_ATTEMPTS=8
LITELLM_CODEX_CAPACITY_RETRY_MAX_CONCURRENT=4
```

`INITIAL_SECONDS` sets the starting backoff and `MAX_DELAY_SECONDS` caps the proxy's backoff. A valid upstream `Retry-After` sets the earliest time to try again. The proxy preserves upstream retry advice and adds none of its own. `BUDGET_SECONDS` bounds the retry window for one incoming request. `MAX_ATTEMPTS` includes the original call. `MAX_CONCURRENT` limits concurrent recoveries in each proxy process, so four worker processes can each recover up to four requests at the default setting

## Which requests qualify

Recovery applies when LiteLLM uses its asynchronous HTTP transport to call ChatGPT Responses. This includes a downstream WebSocket turn that LiteLLM serves over upstream HTTP. Synchronous calls and direct upstream WebSocket connections use their normal handling. Requests that depend on a `previous_response_id`, run in the background or request storage are excluded. For example, Codex can send a warmup followed by just the new input and a `previous_response_id`. The previous response can exist only in the original connection's cache. [Codex warmup and incremental input](https://github.com/openai/codex/blob/3f65e9f13165d85d1b1fbe20ce06c55758f927b9/codex-rs/core/src/client.rs#L2604-L2610) / [WebSocket continuation](https://developers.openai.com/api/docs/guides/websocket-mode#reconnect-and-recover)

The upstream can report `server_is_overloaded` in an HTTP error or inside a successful HTTP 200 event stream. Codex recognizes both `error.error.code` and `response.failed` with `response.error.code`. An HTTP status of 429 or 503 alone does not establish model overload. Rate limits, exhausted credits and policy-restricted capacity have separate meanings. [OpenAI error codes](https://developers.openai.com/api/docs/guides/error-codes) / [Codex event parser](https://github.com/openai/codex/blob/3f65e9f13165d85d1b1fbe20ce06c55758f927b9/codex-rs/codex-api/src/sse/responses_error.rs#L31-L85) / [Reported HTTP 200 overload](https://github.com/openai/codex/issues/56346)

The proxy may briefly hold events that carry no output before it forwards them: lifecycle events such as `response.created` and `response.metadata`, and vendor events outside `response.*` such as `keepalive` and `codex.rate_limits`, up to eight lifecycle events and 1 MiB in total. ChatGPT sends `response.metadata` before a pre-output `response.failed`, so it does not count as output ([BerriAI/litellm#56657](https://github.com/BerriAI/litellm/issues/56657)). A capacity error inside the held prefix is replayed even when its own `response` reports usage, because the client has seen nothing. Once the proxy forwards the prefix or receives output, it passes subsequent failures through without replay. Requests with provider-executed or unknown tools are also excluded. Client-executed tools remain eligible before any output. The proxy honors upstream `x-retry-metadata: NO_MORE_RETRY` when present. [Example provider frame](https://github.com/openai/codex/issues/53594)

On a streaming HTTP request or managed WebSocket turn, a capacity error the proxy already retried and gave up on uses the Codex `server_is_overloaded` event without retry advice in the event body, so Codex does not start another retry loop for it. A capacity error the proxy did not retry carries `error.headers.retry-after` set to the upstream advice or `INITIAL_SECONDS`, whichever is longer, so Codex resubmits the turn within its own `stream_max_retries`. That covers a cut after the proxy forwarded the first events, a request the proxy declined to replay and a recovery refused by `MAX_CONCURRENT`, and it reaches every frame Codex reads: the `error` event, the `response.failed` event and the pre-stream error. Upstream `x-retry-metadata: NO_MORE_RETRY` still suppresses that advice. [Codex event retry advice](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/codex-api/src/sse/responses_error.rs) On a non-streaming HTTP request, a terminal capacity error returns 503 and retains valid upstream `Retry-After`. Codex can resubmit after a 503 according to its own budget, so `MAX_ATTEMPTS` and `BUDGET_SECONDS` apply per incoming request. [Codex HTTP retry decision](https://github.com/openai/codex/blob/3f65e9f13165d85d1b1fbe20ce06c55758f927b9/codex-rs/codex-client/src/retry.rs#L22-L39) / [HTTP overload retry counts](https://github.com/openai/codex/blob/3f65e9f13165d85d1b1fbe20ce06c55758f927b9/codex-rs/core/tests/suite/retry_after.rs#L502-L529)

The Router does not retry, fall back, or cool down a deployment after this classified error. Existing rate limits and authentication handling still apply. Reusing the request preserves the account and session headers used for prompt caching. Only the provider can tell whether a replay used its cache or consumed quota. [LiteLLM routing](https://docs.litellm.ai/docs/routing)

The log and optional Prometheus counter `litellm_codex_capacity_recovery_total` report only the outcome. Outcomes include `retry`, `recovered`, `exhausted`, `concurrency_limited`, `replay_skipped` and `cancelled`.
