import asyncio
import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Final
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import respx

import litellm
from litellm.completion_extras.litellm_responses_transformation.handler import (
    ResponsesToCompletionBridgeHandler,
)
from litellm.integrations.custom_logger import CustomLogger
from litellm.litellm_core_utils.hidden_params import set_hidden_param
from litellm.litellm_core_utils.litellm_logging import Logging as LiteLLMLogging
from litellm.litellm_core_utils.streaming_handler import CustomStreamWrapper
from litellm.proxy._types import SpendLogsPayload
from litellm.proxy.spend_tracking.spend_tracking_utils import get_logging_payload
from litellm.types.llms.openai import ResponsesAPIResponse
from litellm.types.router import GenericLiteLLMParams
from litellm.types.utils import ModelResponse


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("rate", [0.0, 0.002])
@pytest.mark.parametrize("client", ["chat", "messages"])
@patch("litellm.llms.chatgpt.responses.transformation.Authenticator")
@patch("litellm.llms.chatgpt.chat.transformation.Authenticator")
async def test_chatgpt_bridge_persists_terminal_cost_once(
    mock_chat_authenticator: MagicMock,
    mock_responses_authenticator: MagicMock,
    stream: bool,
    rate: float,
    client: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    respx_mock: respx.MockRouter,
) -> None:
    authenticator: Final = MagicMock()
    authenticator.get_access_token.return_value = "transport-only"
    authenticator.get_account_id.return_value = "transport-only"
    authenticator.get_api_base.return_value = "https://transport.invalid/v1"
    mock_chat_authenticator.return_value = authenticator
    mock_responses_authenticator.return_value = authenticator
    (tmp_path / "auth.json").write_text(
        json.dumps({"access_token": "transport-only", "account_id": "transport-only", "expires_at": 4102444800})
    )
    completed: Final = {
        "id": "resp_bridge_spend",
        "object": "response",
        "created_at": 1,
        "status": "completed",
        "model": "gpt-6-luna",
        "output": [
            {"type": "reasoning", "id": "rs_bridge_spend", "summary": [], "encrypted_content": "gAAAA_bridge_spend"},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]},
        ],
        "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
    }
    events: Final = (
        {"type": "response.output_item.done", "sequence_number": 0, "output_index": 0, "item": completed["output"][0]},
        {
            "type": "response.output_text.delta",
            "delta": "ok",
            "item_id": "msg_1",
            "output_index": 1,
            "content_index": 0,
            "sequence_number": 1,
        },
        {"type": "response.completed", "response": completed, "sequence_number": 2},
    )
    sent: Final[list[bytes]] = []
    rows: Final[asyncio.Queue[SpendLogsPayload]] = asyncio.Queue()

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content="".join(f"data: {json.dumps(event)}\n\n" for event in events),
        )

    async def capture(kwargs: dict, response_obj: object, start_time: datetime, end_time: datetime) -> None:
        rows.put_nowait(get_logging_payload(kwargs, response_obj, start_time, end_time))

    monkeypatch.setattr(litellm, "disable_aiohttp_transport", True)
    respx_mock.post("https://transport.invalid/v1/responses").mock(side_effect=respond)
    request: Final = {
        "model": "chatgpt/gpt-6-luna",
        "messages": [{"role": "user", "content": "hello"}],
        "api_base": "https://transport.invalid/v1",
        "chatgpt_token_dir": str(tmp_path),
        "stream": stream,
        "input_cost_per_token": rate,
        "output_cost_per_token": rate * 2,
        "success_callback": [capture],
        "num_retries": 0,
    }
    result: Final = (
        await litellm.acompletion(**request)
        if client == "chat"
        else await litellm.anthropic.messages.acreate(max_tokens=64, **request)
    )
    if client == "messages":
        from litellm.litellm_core_utils.prompt_templates.reasoning_utils import encrypted_reasoning_signature

        served_events: Final = (
            tuple(
                json.loads(line.removeprefix("data: "))
                for chunk in [chunk async for chunk in result]
                for line in chunk.decode().splitlines()
                if line.startswith("data: ")
            )
            if stream
            else ()
        )
        blocks: Final = (
            tuple(event["content_block"] for event in served_events if event.get("type") == "content_block_start")
            if stream
            else result["content"]
        )
        assert blocks[0]["type"] == "redacted_thinking"
        assert blocks[0]["data"] == encrypted_reasoning_signature("gAAAA_bridge_spend")
        if stream:
            assert (
                "".join(
                    event["delta"]["text"]
                    for event in served_events
                    if event.get("type") == "content_block_delta" and event["delta"].get("type") == "text_delta"
                )
                == "ok"
            )
        else:
            assert blocks[1]["text"] == "ok"
    elif stream:
        chunks: Final = [chunk async for chunk in result]
        assert "".join(chunk.choices[0].delta.content or "" for chunk in chunks) == "ok"
    else:
        assert result.choices[0].message.content == "ok"
    row: Final = await asyncio.wait_for(rows.get(), timeout=5)
    assert row["call_type"] == ("acompletion" if client == "chat" else "anthropic_messages")
    assert row["spend"] == pytest.approx(100 * rate + 20 * rate * 2)
    assert row["prompt_tokens"] == 100
    assert row["completion_tokens"] == 20
    assert len(sent) == 1
    assert json.loads(sent[0])["stream"] is True
    assert rows.empty()


def test_is_preformatted_cached_chat_stream_true():
    stream = MagicMock(spec=CustomStreamWrapper)
    stream.custom_llm_provider = "cached_response"
    assert ResponsesToCompletionBridgeHandler._is_preformatted_cached_chat_stream(stream) is True


def test_is_preformatted_cached_chat_stream_false_wrong_provider():
    stream = MagicMock(spec=CustomStreamWrapper)
    stream.custom_llm_provider = "openai"
    assert ResponsesToCompletionBridgeHandler._is_preformatted_cached_chat_stream(stream) is False


def test_is_preformatted_cached_chat_stream_false_wrong_type():
    assert (
        ResponsesToCompletionBridgeHandler._is_preformatted_cached_chat_stream({"object": "chat.completion.chunk"})
        is False
    )


def _bridge_kwargs(stream: bool):
    logging_obj = LiteLLMLogging(
        litellm_call_id="test-call",
        call_type="completion",
        model="gpt-5.4",
        messages=[{"role": "user", "content": "hi"}],
        function_id="fn-id",
        stream=stream,
        start_time=datetime.now(),
    )
    return {
        "model": "gpt-5.4",
        "custom_llm_provider": "openai",
        "messages": [{"role": "user", "content": "hi"}],
        "optional_params": {"stream": stream},
        "litellm_params": {},
        "headers": {},
        "model_response": ModelResponse(),
        "logging_obj": logging_obj,
    }


def test_completion_returns_cached_model_response_directly():
    """Non-streaming bridge cache hit: responses() returns a ModelResponse -> bridge returns it as-is."""
    cached = ModelResponse(id="chatcmpl-cached-nonstream", model="gpt-5.4")
    bridge = ResponsesToCompletionBridgeHandler()

    with (
        patch.object(
            bridge.transformation_handler,
            "transform_request",
            return_value={"model": "gpt-5.4", "input": "hi"},
        ),
        patch("litellm.responses", return_value=cached),
    ):
        result = bridge.completion(**_bridge_kwargs(stream=False))

    assert result is cached


@pytest.mark.asyncio
async def test_acompletion_returns_cached_model_response_directly():
    cached = ModelResponse(id="chatcmpl-cached-nonstream-async", model="gpt-5.4")
    bridge = ResponsesToCompletionBridgeHandler()

    with (
        patch.object(
            bridge.transformation_handler,
            "transform_request",
            return_value={"model": "gpt-5.4", "input": "hi"},
        ),
        patch("litellm.aresponses", new=AsyncMock(return_value=cached)),
    ):
        result = await bridge.acompletion(**_bridge_kwargs(stream=False))

    assert result is cached


def test_completion_skips_rewrapping_preformatted_cached_chat_stream():
    """Streaming bridge cache hit returning CustomStreamWrapper(cached_response) -> bridge skips re-wrapping."""
    stream = MagicMock(spec=CustomStreamWrapper)
    stream.custom_llm_provider = "cached_response"
    bridge = ResponsesToCompletionBridgeHandler()

    with (
        patch.object(
            bridge.transformation_handler,
            "transform_request",
            return_value={"model": "gpt-5.4", "input": "hi"},
        ),
        patch("litellm.responses", return_value=stream),
        patch.object(
            bridge,
            "_apply_post_stream_processing",
            side_effect=lambda s, *a, **kw: s,
        ) as post,
    ):
        result = bridge.completion(**_bridge_kwargs(stream=True))

    post.assert_called_once()
    assert result is stream


def test_completion_preserves_top_level_stream_flag_in_responses_request():
    stream = MagicMock(spec=CustomStreamWrapper)
    stream.custom_llm_provider = "cached_response"
    bridge = ResponsesToCompletionBridgeHandler()
    kwargs = _bridge_kwargs(stream=False)
    kwargs["stream"] = True
    kwargs["optional_params"].pop("stream")

    with (
        patch.object(
            bridge.transformation_handler,
            "transform_request",
            return_value={"model": "gpt-5.4", "input": "hi"},
        ) as transform_request,
        patch("litellm.responses", return_value=stream),
        patch.object(
            bridge,
            "_apply_post_stream_processing",
            side_effect=lambda s, *a, **kw: s,
        ),
    ):
        result = bridge.completion(**kwargs)

    assert result is stream
    assert transform_request.call_args.kwargs["optional_params"]["stream"] is True


@pytest.mark.asyncio
async def test_acompletion_skips_rewrapping_preformatted_cached_chat_stream():
    stream = MagicMock(spec=CustomStreamWrapper)
    stream.custom_llm_provider = "cached_response"
    bridge = ResponsesToCompletionBridgeHandler()

    with (
        patch.object(
            bridge.transformation_handler,
            "transform_request",
            return_value={"model": "gpt-5.4", "input": "hi"},
        ),
        patch("litellm.aresponses", new=AsyncMock(return_value=stream)),
        patch.object(
            bridge,
            "_apply_post_stream_processing",
            side_effect=lambda s, *a, **kw: s,
        ) as post,
    ):
        result = await bridge.acompletion(**_bridge_kwargs(stream=True))

    post.assert_called_once()
    assert result is stream


@pytest.mark.asyncio
async def test_acompletion_preserves_top_level_stream_flag_in_responses_request():
    stream = MagicMock(spec=CustomStreamWrapper)
    stream.custom_llm_provider = "cached_response"
    bridge = ResponsesToCompletionBridgeHandler()
    kwargs = _bridge_kwargs(stream=False)
    kwargs["stream"] = True
    kwargs["optional_params"].pop("stream")

    with (
        patch.object(
            bridge.transformation_handler,
            "transform_request",
            return_value={"model": "gpt-5.4", "input": "hi"},
        ) as transform_request,
        patch("litellm.aresponses", new=AsyncMock(return_value=stream)),
        patch.object(
            bridge,
            "_apply_post_stream_processing",
            side_effect=lambda s, *a, **kw: s,
        ),
    ):
        result = await bridge.acompletion(**kwargs)

    assert result is stream
    assert transform_request.call_args.kwargs["optional_params"]["stream"] is True


def _completed_chat_response() -> ModelResponse:
    return ModelResponse(
        id="chatcmpl-completed",
        model="gpt-5.4",
        choices=[
            {
                "index": 0,
                "message": {"role": "assistant", "content": "pong"},
                "finish_reason": "stop",
            }
        ],
    )


def _completed_responses_api_response() -> ResponsesAPIResponse:
    return ResponsesAPIResponse(
        id="resp_completed",
        created_at=0,
        model="gpt-5.4",
        object="response",
        status="completed",
        output=[
            {
                "type": "message",
                "id": "msg_completed",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "pong", "annotations": []}],
            }
        ],
    )


_COMPLETED_RESULTS = pytest.mark.parametrize(
    "completed_result",
    [_completed_chat_response, _completed_responses_api_response],
    ids=["chat_response", "responses_api_response"],
)


@pytest.mark.asyncio
@_COMPLETED_RESULTS
async def test_acompletion_streams_completed_model_response(
    completed_result: Callable[[], ModelResponse | ResponsesAPIResponse],
):
    """A streaming request whose bridge call comes back already completed must still be
    handed back as an async-iterable stream. Returning the bare ModelResponse crashed the
    proxy's SSE generator with "'async for' requires an object with __aiter__ method".
    Regression for #33154."""
    completed = completed_result()
    bridge = ResponsesToCompletionBridgeHandler()

    with (
        patch.object(
            bridge.transformation_handler,
            "transform_request",
            return_value={"model": "gpt-5.4", "input": "hi"},
        ),
        patch("litellm.aresponses", new=AsyncMock(return_value=completed)),
    ):
        result = await bridge.acompletion(**_bridge_kwargs(stream=True))

    assert isinstance(result, CustomStreamWrapper), f"streaming request got {type(result)}"
    chunks = [chunk async for chunk in result]
    assert "".join(chunk.choices[0].delta.content or "" for chunk in chunks) == "pong", (
        f"completed response did not stream its content: {chunks}"
    )
    assert [c for c in chunks if c.choices[0].finish_reason], "stream never emitted a finish_reason"


@_COMPLETED_RESULTS
def test_completion_streams_completed_model_response(
    completed_result: Callable[[], ModelResponse | ResponsesAPIResponse],
):
    completed = completed_result()
    bridge = ResponsesToCompletionBridgeHandler()

    with (
        patch.object(
            bridge.transformation_handler,
            "transform_request",
            return_value={"model": "gpt-5.4", "input": "hi"},
        ),
        patch("litellm.responses", return_value=completed),
    ):
        result = bridge.completion(**_bridge_kwargs(stream=True))

    assert isinstance(result, CustomStreamWrapper), f"streaming request got {type(result)}"
    chunks = list(result)
    assert "".join(chunk.choices[0].delta.content or "" for chunk in chunks) == "pong", (
        f"completed response did not stream its content: {chunks}"
    )


class _CostRecorder(CustomLogger):
    def __init__(self) -> None:
        super().__init__()
        self.logged = asyncio.Event()
        self.response_costs: list[object] = []

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        self.response_costs.append(kwargs.get("response_cost"))
        self.logged.set()


@pytest.mark.asyncio
@_COMPLETED_RESULTS
async def test_acompletion_streamed_completed_response_bills_the_cost_it_carries(
    completed_result: Callable[[], ModelResponse | ResponsesAPIResponse], monkeypatch: pytest.MonkeyPatch
):
    """Emulated file search sums the cost of both of its calls into the completed response, and
    streaming that response must bill the sum instead of re-pricing only the final message."""
    summed_cost: Final = 0.0123
    completed: Final = completed_result()
    set_hidden_param(completed, "response_cost", summed_cost)
    recorder: Final = _CostRecorder()
    monkeypatch.setattr(litellm, "_async_success_callback", [recorder])
    bridge: Final = ResponsesToCompletionBridgeHandler()

    with (
        patch.object(
            bridge.transformation_handler,
            "transform_request",
            return_value={"model": "gpt-5.4", "input": "hi"},
        ),
        patch("litellm.aresponses", new=AsyncMock(return_value=completed)),
    ):
        result = await bridge.acompletion(**_bridge_kwargs(stream=True))
        assert isinstance(result, CustomStreamWrapper)
        _ = [chunk async for chunk in result]
        await asyncio.wait_for(recorder.logged.wait(), timeout=30)

    assert recorder.response_costs == [pytest.approx(summed_cost)]


_PROVIDER_NATIVE_MODEL_CASES = [
    ("perplexity", "perplexity/kimi-k3", "perplexity/kimi-k3"),
    ("perplexity", "openai/gpt-5.2", "openai/gpt-5.2"),
    ("openai", "gpt-5.4", "gpt-5.4"),
]


def _upstream_model_for(handed_model: str, custom_llm_provider: str) -> str:
    upstream_model, _, _, _ = litellm.get_llm_provider(
        model=handed_model,
        litellm_params=GenericLiteLLMParams(custom_llm_provider=custom_llm_provider),
    )
    return upstream_model


@pytest.mark.parametrize(
    "custom_llm_provider, bridge_model, expected_upstream_model",
    _PROVIDER_NATIVE_MODEL_CASES,
)
def test_completion_keeps_provider_native_model_id_through_responses(
    custom_llm_provider, bridge_model, expected_upstream_model
):
    """responses() resolves the provider itself, so the bridge must not hand it an already-stripped model."""
    cached = ModelResponse(id="chatcmpl-cached", model=bridge_model)
    bridge = ResponsesToCompletionBridgeHandler()
    kwargs = _bridge_kwargs(stream=False)
    kwargs["model"] = bridge_model
    kwargs["custom_llm_provider"] = custom_llm_provider

    with (
        patch.object(
            bridge.transformation_handler,
            "transform_request",
            return_value={"model": bridge_model, "input": "hi"},
        ),
        patch("litellm.responses", return_value=cached) as responses_call,
    ):
        bridge.completion(**kwargs)

    handed_model = responses_call.call_args.kwargs["model"]
    assert _upstream_model_for(handed_model, custom_llm_provider) == expected_upstream_model


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "custom_llm_provider, bridge_model, expected_upstream_model",
    _PROVIDER_NATIVE_MODEL_CASES,
)
async def test_acompletion_keeps_provider_native_model_id_through_responses(
    custom_llm_provider, bridge_model, expected_upstream_model
):
    cached = ModelResponse(id="chatcmpl-cached-async", model=bridge_model)
    bridge = ResponsesToCompletionBridgeHandler()
    kwargs = _bridge_kwargs(stream=False)
    kwargs["model"] = bridge_model
    kwargs["custom_llm_provider"] = custom_llm_provider

    with (
        patch.object(
            bridge.transformation_handler,
            "transform_request",
            return_value={"model": bridge_model, "input": "hi"},
        ),
        patch("litellm.aresponses", new=AsyncMock(return_value=cached)) as responses_call,
    ):
        await bridge.acompletion(**kwargs)

    handed_model = responses_call.call_args.kwargs["model"]
    assert _upstream_model_for(handed_model, custom_llm_provider) == expected_upstream_model
