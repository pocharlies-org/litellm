import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Final, Literal
from unittest.mock import Mock

import httpx
import pytest
from pydantic import JsonValue

import litellm
from litellm.exceptions import MidStreamFallbackError, RateLimitError, ServiceUnavailableError
from litellm.llms.chatgpt.capacity_retry import CodexCapacityError
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from litellm.responses.streaming_iterator import BaseResponsesAPIStreamingIterator
from litellm.responses.utils import ResponsesAPIRequestUtils
from litellm.types.llms.openai import OutputTextDeltaEvent, ResponseCreatedEvent, ResponsesAPIResponse

_ENV: Final = "LITELLM_CODEX_CAPACITY_RETRY_"
_MODEL: Final = "gpt-6.2-sol"
_CAPACITY_MESSAGE: Final = "Our servers are currently overloaded. Please try again later."
_PUBLIC_CAPACITY_MESSAGE: Final = "Selected model is at capacity"
_CAPACITY_ERROR: Final[Mapping[str, JsonValue]] = {
    "code": "server_is_overloaded",
    "type": "service_unavailable_error",
    "message": _CAPACITY_MESSAGE,
}
_TEXT_DELTA: Final[Mapping[str, JsonValue]] = {
    "type": "response.output_text.delta",
    "item_id": "msg_answer",
    "output_index": 0,
    "content_index": 0,
    "delta": "Partial answer",
}
_TOOL_DELTA: Final[Mapping[str, JsonValue]] = {
    "type": "response.function_call_arguments.delta",
    "item_id": "fc_lookup",
    "output_index": 0,
    "delta": '{"city":',
}


@pytest.fixture(autouse=True)
def capacity_retry_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "auth.json").write_text(
        json.dumps({"access_token": "test-token", "account_id": "test-account", "expires_at": 4102444800})
    )
    monkeypatch.setenv("CHATGPT_TOKEN_DIR", str(tmp_path))
    monkeypatch.delenv("CHATGPT_AUTH_FILE", raising=False)
    monkeypatch.setenv(f"{_ENV}ENABLED", "true")
    monkeypatch.setenv(f"{_ENV}INITIAL_SECONDS", "0.001")
    monkeypatch.setenv(f"{_ENV}MAX_DELAY_SECONDS", "0.001")
    monkeypatch.setenv(f"{_ENV}BUDGET_SECONDS", "2")
    monkeypatch.setenv(f"{_ENV}MAX_CONCURRENT", "4")
    monkeypatch.delenv(f"{_ENV}MAX_ATTEMPTS", raising=False)


def _response(identity: str, status: str, *, output: JsonValue = None, error: JsonValue = None) -> JsonValue:
    return {
        "id": identity,
        "object": "response",
        "created_at": 1,
        "model": _MODEL,
        "status": status,
        "output": [] if output is None else output,
        **({"error": error} if error is not None else {}),
    }


def _created(identity: str) -> Mapping[str, JsonValue]:
    return {"type": "response.created", "response": _response(identity, "in_progress")}


def _sse(*events: Mapping[str, JsonValue]) -> httpx.Response:
    body: Final = "".join(
        f"event: {event['type']}\ndata: {json.dumps({'sequence_number': number, **event})}\n\n"
        for number, event in enumerate(events)
    )
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)


def _overloaded(
    form: Literal["error", "response.failed"] = "error", *output: Mapping[str, JsonValue]
) -> httpx.Response:
    error: Final = (
        {"type": "error", "error": dict(_CAPACITY_ERROR)}
        if form == "error"
        else {"type": "response.failed", "response": _response("resp_busy", "failed", error=dict(_CAPACITY_ERROR))}
    )
    return _sse(_created("resp_busy"), *output, error)


def _completed() -> httpx.Response:
    return _sse(
        _created("resp_ok"),
        {**_TEXT_DELTA, "delta": "Recovered"},
        {
            "type": "response.completed",
            "response": _response(
                "resp_ok",
                "completed",
                output=[
                    {
                        "type": "message",
                        "id": "msg_answer",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": "Recovered", "annotations": []}],
                    }
                ],
            ),
        },
    )


@asynccontextmanager
async def _client(
    handle: Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]],
) -> AsyncIterator[AsyncHTTPHandler]:
    client: Final = AsyncHTTPHandler(transport=httpx.MockTransport(handle))
    try:
        yield client
    finally:
        await client.close()


async def _request(
    client: AsyncHTTPHandler,
    *,
    stream: bool,
    session: str | None = "test-session",
    prompt_cache_key: str | None = None,
    previous_response_id: str | None = None,
    num_retries: int = 0,
) -> ResponsesAPIResponse | BaseResponsesAPIStreamingIterator:
    return await litellm.aresponses(
        model=f"chatgpt/{_MODEL}",
        input="Say hello",
        stream=stream,
        client=client,
        instructions="Keep replies short",
        litellm_session_id=session,
        prompt_cache_key=prompt_cache_key,
        extra_headers={"originator": "codex_cli_rs", "x-test-replay": "same-request"},
        previous_response_id=previous_response_id,
        num_retries=num_retries,
    )


async def _events(stream: BaseResponsesAPIStreamingIterator) -> tuple[object, ...]:
    return tuple([event async for event in stream])


@pytest.mark.asyncio
async def test_sdk_retry_walk_stops_when_a_later_attempt_reports_capacity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(f"{_ENV}MAX_ATTEMPTS", "1")
    upstream: Final = Mock(
        side_effect=[httpx.Response(503, json={"error": {"message": "maintenance"}}), _overloaded(), _completed()]
    )
    async with _client(upstream) as client:
        with pytest.raises(CodexCapacityError):
            await _request(client, stream=True, num_retries=3)
    assert upstream.call_count == 2


@pytest.mark.asyncio
async def test_message_only_capacity_retry_keeps_the_session_derived_from_prompt_cache_key() -> None:
    overloaded: Final = httpx.Response(
        503, json={"error": {"type": "service_unavailable_error", "message": "Model is at capacity"}}
    )
    upstream: Final = Mock(side_effect=[overloaded, _completed()])
    async with _client(upstream) as client:
        result: Final = await _request(client, stream=False, session=None, prompt_cache_key="codex-cache-key")
    assert isinstance(result, ResponsesAPIResponse)
    first, retry = (call.args[0] for call in upstream.call_args_list)
    assert first.headers["session_id"] == retry.headers["session_id"] == "codex-cache-key"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False], ids=["stream", "aggregate"])
@pytest.mark.parametrize("form", ["error", "response.failed"])
async def test_capacity_sse_replays_identical_request_and_returns_only_recovered_output(
    form: Literal["error", "response.failed"], stream: bool
) -> None:
    upstream: Final = Mock(side_effect=[_overloaded(form), _completed()])
    async with _client(upstream) as client:
        result: Final = await _request(client, stream=stream)
        if isinstance(result, ResponsesAPIResponse):
            assert not stream
            assert result.output_text == "Recovered"
        else:
            assert stream
            events: Final = await _events(result)
            assert [getattr(event, "type") for event in events] == [
                "response.created",
                "response.output_text.delta",
                "response.completed",
            ]
            assert isinstance(events[0], ResponseCreatedEvent)
            assert ResponsesAPIRequestUtils.decode_responses_api_response_id(events[0].response.id)["response_id"] == (
                "resp_ok"
            )
            assert isinstance(events[1], OutputTextDeltaEvent)
            assert events[1].delta == "Recovered"

    first, replay = (call.args[0] for call in upstream.call_args_list)
    assert first.method == replay.method == "POST"
    assert first.url == replay.url
    assert first.url.path.endswith("/codex/responses")
    assert first.content == replay.content
    assert first.headers == replay.headers
    assert first.headers["authorization"] == "Bearer test-token"
    assert first.headers["chatgpt-account-id"] == "test-account"
    assert first.headers["session_id"] == "test-session"
    assert first.headers["originator"] == "codex_cli_rs"
    assert first.headers["x-test-replay"] == "same-request"
    assert json.loads(first.content)["stream"] is True
    assert json.loads(first.content)["input"] == [
        {"role": "user", "content": [{"type": "input_text", "text": "Say hello"}]}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False], ids=["stream", "aggregate"])
async def test_capacity_after_response_metadata_still_replays(stream: bool) -> None:
    # ChatGPT's live order: created -> in_progress -> metadata -> failed (BerriAI/litellm#56657).
    metadata: Final[Mapping[str, JsonValue]] = {"type": "response.metadata", "response_id": "resp_busy", "metadata": {}}
    in_progress: Final[Mapping[str, JsonValue]] = {
        "type": "response.in_progress",
        "response": _response("resp_busy", "in_progress"),
    }
    upstream: Final = Mock(side_effect=[_overloaded("response.failed", in_progress, metadata), _completed()])
    async with _client(upstream) as client:
        result: Final = await _request(client, stream=stream)
        if isinstance(result, ResponsesAPIResponse):
            assert result.output_text == "Recovered"
        else:
            events: Final = await _events(result)
            assert [getattr(event, "type") for event in events][-1] == "response.completed"
            assert "Recovered" in [getattr(event, "delta", None) for event in events]
    assert upstream.call_count == 2


_USAGE: Final[Mapping[str, JsonValue]] = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False], ids=["stream", "aggregate"])
@pytest.mark.parametrize(
    "busy",
    [
        lambda: _sse(
            _created("resp_busy"),
            {"type": "keepalive"},
            {"type": "codex.rate_limits", "rate_limits": {}},
            {"type": "response.failed", "response": _response("resp_busy", "failed", error=dict(_CAPACITY_ERROR))},
        ),
        lambda: _sse(
            _created("resp_busy"),
            {
                "type": "response.failed",
                "response": {**_response("resp_busy", "failed", error=dict(_CAPACITY_ERROR)), "usage": _USAGE},
            },
        ),
        lambda: _sse(
            {
                "type": "response.created",
                "response": {**_response("resp_busy", "in_progress"), "instructions": "x" * 65536},
            },
            {"type": "response.failed", "response": _response("resp_busy", "failed", error=dict(_CAPACITY_ERROR))},
        ),
    ],
    ids=["vendor-events", "failed-with-usage", "large-created"],
)
async def test_capacity_before_any_output_replays(busy: Callable[[], httpx.Response], stream: bool) -> None:
    upstream: Final = Mock(side_effect=[busy(), _completed()])
    async with _client(upstream) as client:
        result: Final = await _request(client, stream=stream)
        if isinstance(result, ResponsesAPIResponse):
            assert result.output_text == "Recovered"
        else:
            assert getattr((await _events(result))[-1], "type") == "response.completed"
    assert upstream.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("stream", [True, False], ids=["stream", "aggregate"])
async def test_capacity_http_status_is_retried_with_structured_capacity_code(status: int, stream: bool) -> None:
    upstream: Final = Mock(side_effect=[httpx.Response(status, json={"error": _CAPACITY_ERROR}), _completed()])
    async with _client(upstream) as client:
        result: Final = await _request(client, stream=stream)
        if isinstance(result, ResponsesAPIResponse):
            assert result.output_text == "Recovered"
        else:
            assert getattr((await _events(result))[-1], "type") == "response.completed"
    assert upstream.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code", "message", "error_type"),
    [
        (429, "insufficient_quota", "The account has exceeded its usage limit", RateLimitError),
        (429, "rate_limit_exceeded", "Request rate limit exceeded", RateLimitError),
        (503, "service_unavailable", "Service temporarily unavailable", ServiceUnavailableError),
    ],
)
async def test_quota_and_generic_http_failure_keep_existing_error_without_replay(
    status: int, code: str, message: str, error_type: type[Exception]
) -> None:
    upstream: Final = Mock(return_value=httpx.Response(status, json={"error": {"code": code, "message": message}}))
    async with _client(upstream) as client:
        with pytest.raises(error_type, match=message) as failure:
            await _request(client, stream=True)
    assert not isinstance(failure.value, CodexCapacityError)
    assert upstream.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("first_output", [_TEXT_DELTA, _TOOL_DELTA], ids=["text", "tool-arguments"])
@pytest.mark.parametrize("stream", [True, False], ids=["stream", "aggregate"])
async def test_capacity_failure_after_output_does_not_replay(
    first_output: Mapping[str, JsonValue], stream: bool
) -> None:
    upstream: Final = Mock(side_effect=[_overloaded("error", first_output), _completed()])
    async with _client(upstream) as client:
        if stream:
            result: Final = await _request(client, stream=True)
            assert isinstance(result, BaseResponsesAPIStreamingIterator)
            first: Final = await anext(result)
            assert first.type == "response.created"
            output: Final = await anext(result)
            assert output.type == first_output["type"]
            assert getattr(output, "delta") == first_output["delta"]
            with pytest.raises(CodexCapacityError, match=_PUBLIC_CAPACITY_MESSAGE) as cut:
                await anext(result)
            # The client already holds partial output, so Codex is told to resubmit the whole turn.
            assert cut.value.error_fields["headers"] == {"retry-after": "1"}
            frame: Final = json.loads(cut.value.responses_sse_frame().split("data: ", 1)[1])
            assert frame["error"]["code"] == "server_is_overloaded"
            assert frame["error"]["headers"] == {"retry-after": "1"}
        else:
            with pytest.raises(CodexCapacityError, match=_PUBLIC_CAPACITY_MESSAGE) as failure:
                await _request(client, stream=False)
            assert failure.value.error_fields["headers"] == {"retry-after": "1"}
    assert upstream.call_count == 1


def test_client_retry_keeps_longer_upstream_advice_and_honors_no_more_retry() -> None:
    assert CodexCapacityError(_MODEL, "90").for_client_retry(5).error_fields["headers"] == {"retry-after": "90"}
    assert CodexCapacityError(_MODEL, "2").for_client_retry(5).error_fields["headers"] == {"retry-after": "5"}
    forbidden: Final = CodexCapacityError(_MODEL, retry_forbidden=True)
    assert "headers" not in forbidden.for_client_retry(5).error_fields


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False], ids=["stream", "aggregate"])
async def test_previous_response_id_disables_replay(stream: bool) -> None:
    upstream: Final = Mock(side_effect=[_overloaded(), _completed()])
    async with _client(upstream) as client:

        async def request_and_consume() -> None:
            result: Final = await _request(client, stream=stream, previous_response_id="resp_prior")
            assert isinstance(result, BaseResponsesAPIStreamingIterator)
            _ = await _events(result)

        with pytest.raises(CodexCapacityError, match=_PUBLIC_CAPACITY_MESSAGE) as failure:
            await request_and_consume()
    assert upstream.call_count == 1
    assert json.loads(upstream.call_args.args[0].content)["previous_response_id"] == "resp_prior"
    # The proxy did not retry, so Codex is told to resubmit.
    assert failure.value.error_fields["headers"] == {"retry-after": "1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", [None, "false"], ids=["unset", "false"])
async def test_retry_is_opt_in_and_legacy_stream_error_remains(
    monkeypatch: pytest.MonkeyPatch, flag: str | None
) -> None:
    if flag is None:
        monkeypatch.delenv(f"{_ENV}ENABLED")
    else:
        monkeypatch.setenv(f"{_ENV}ENABLED", flag)
    upstream: Final = Mock(side_effect=[_overloaded(), _completed()])
    async with _client(upstream) as client:
        result: Final = await _request(client, stream=True)
        assert isinstance(result, BaseResponsesAPIStreamingIterator)
        first: Final = await anext(result)
        assert first.type == "response.created"
        with pytest.raises(MidStreamFallbackError, match=_CAPACITY_MESSAGE) as failure:
            await anext(result)
    assert not isinstance(failure.value, CodexCapacityError)
    assert not isinstance(failure.value.original_exception, CodexCapacityError)
    assert upstream.call_count == 1


@pytest.mark.asyncio
async def test_exhausted_budget_returns_capacity_marker_without_exceeding_allowed_delay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(f"{_ENV}BUDGET_SECONDS", "0.01")
    upstream: Final = Mock(
        side_effect=[httpx.Response(429, headers={"Retry-After": "90"}, json={"error": _CAPACITY_ERROR}), _completed()]
    )
    async with _client(upstream) as client:
        with pytest.raises(CodexCapacityError, match=_PUBLIC_CAPACITY_MESSAGE) as failure:
            await asyncio.wait_for(_request(client, stream=False), timeout=2)
    assert upstream.call_count == 1
    assert failure.value.status_code == 503
    assert failure.value.code == "server_is_overloaded"
    assert failure.value.response.headers["retry-after"] == "90"


@pytest.mark.asyncio
async def test_attempt_limit_does_not_synthesize_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(f"{_ENV}MAX_ATTEMPTS", "2")
    upstream: Final = Mock(side_effect=[_overloaded(), _overloaded("response.failed"), _completed()])
    async with _client(upstream) as client:
        with pytest.raises(CodexCapacityError, match=_PUBLIC_CAPACITY_MESSAGE) as failure:
            await _request(client, stream=False, num_retries=2)
    assert upstream.call_count == 2
    assert failure.value.status_code == 503
    assert "retry-after" not in failure.value.response.headers
    assert "headers" not in failure.value.error_fields


@pytest.mark.asyncio
async def test_quota_error_on_replay_propagates_without_another_attempt() -> None:
    upstream: Final = Mock(
        side_effect=[
            _overloaded(),
            httpx.Response(429, json={"error": {"code": "insufficient_quota", "message": "Account quota exceeded"}}),
            _completed(),
        ]
    )
    async with _client(upstream) as client:
        with pytest.raises(RateLimitError, match="Account quota exceeded"):
            await _request(client, stream=False)
    assert upstream.call_count == 2


@pytest.mark.asyncio
async def test_concurrency_limit_rejects_extra_waiter_and_cancellation_releases_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(f"{_ENV}MAX_CONCURRENT", "1")
    replay_started: Final = asyncio.Event()
    held: Final = asyncio.Event()
    failing_sessions: Final[Mapping[str, Iterator[httpx.Response]]] = {
        "holder": iter((_overloaded(),)),
        "contender": iter((_overloaded(), _completed())),
        "after-cancel": iter((_overloaded(), _completed())),
    }

    async def respond(request: httpx.Request) -> httpx.Response:
        session: Final = request.headers["session_id"]
        response: Final = next(failing_sessions[session], None)
        if session == "holder" and response is None:
            replay_started.set()
            await held.wait()
            return _completed()
        assert response is not None, session
        return response

    async with _client(respond) as client:
        task: Final = asyncio.create_task(_request(client, stream=False, session="holder"))
        try:
            await asyncio.wait_for(replay_started.wait(), timeout=2)
            with pytest.raises(CodexCapacityError, match=_PUBLIC_CAPACITY_MESSAGE):
                await _request(client, stream=False, session="contender")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()
        result: Final = await _request(client, stream=False, session="after-cancel")
    assert isinstance(result, ResponsesAPIResponse)
    assert result.output_text == "Recovered"


@pytest.mark.asyncio
async def test_a_non_capacity_stream_error_still_falls_back_when_retry_is_enabled() -> None:
    server_error: Final = {
        "type": "error",
        "error": {"type": "server_error", "code": "server_error", "message": "boom"},
    }
    upstream: Final = Mock(side_effect=[_sse(_created("resp_busy"), server_error)])
    async with _client(upstream) as client:
        result: Final = await _request(client, stream=True)
        assert isinstance(result, BaseResponsesAPIStreamingIterator)
        first: Final = await anext(result)
        assert first.type == "response.created"
        with pytest.raises(MidStreamFallbackError, match="boom") as failure:
            await anext(result)
    assert not isinstance(failure.value.original_exception, CodexCapacityError)
    assert upstream.call_count == 1


def _sse_data(frame: str) -> Mapping[str, JsonValue]:
    return json.loads(next(line for line in frame.splitlines() if line.startswith("data: ")).removeprefix("data: "))


def test_client_retry_advice_reaches_every_codex_frame() -> None:
    from litellm.proxy.common_utils.responses_stream_errors import ResponsesStreamErrorState

    advised: Final = CodexCapacityError(_MODEL).for_client_retry(5)
    failed: Final = _sse_data(ResponsesStreamErrorState().format_failure(advised) or "")
    assert failed["type"] == "response.failed"
    assert failed["response"]["error"]["code"] == "server_is_overloaded"  # type: ignore[index]
    assert failed["response"]["error"]["headers"] == {"retry-after": "5"}  # type: ignore[index]
    door: Final = _sse_data(advised.to_proxy_exception("busy", {}).responses_sse_frame())  # type: ignore[attr-defined]
    assert door["error"]["headers"] == {"retry-after": "5"}  # type: ignore[index]
    unadvised: Final = CodexCapacityError(_MODEL)
    assert "headers" not in _sse_data(ResponsesStreamErrorState().format_failure(unadvised) or "")["response"]["error"]  # type: ignore[index]
    assert "headers" not in _sse_data(unadvised.to_proxy_exception("busy", {}).responses_sse_frame())["error"]  # type: ignore[attr-defined,index]
