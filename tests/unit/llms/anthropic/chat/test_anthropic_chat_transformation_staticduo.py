import json
from collections.abc import Mapping
from typing import Final
from unittest.mock import MagicMock

import httpx
import pytest

from litellm.constants import (
    RESPONSE_FORMAT_TOOL_NAME,
)
from litellm.llms.anthropic.chat import ModelResponseIterator
from litellm.llms.anthropic.chat.transformation import AnthropicConfig
from litellm.llms.anthropic.messages.native.transformation import (
    AnthropicMessagesConfig,
)
from litellm.llms.base_llm.base_utils import ResponseFormatSchema, response_format_schema
from litellm.types.utils import ModelResponse

_RISK_SCHEMA: Final = {
    "$defs": {"Owner": {"title": "Owner", "type": "object", "properties": {"team": {"type": "string"}}}},
    "title": "RiskAssessment",
    "type": "object",
    "properties": {
        "tier": {"title": "Tier", "type": "integer"},
        "summary": {"title": "Summary", "type": "string"},
        "owner": {"$ref": "#/$defs/Owner"},
    },
    "required": ["tier", "summary"],
}


_RISK_OBJECT: Final = {"tier": 3, "summary": "Two-hour read-only window on the loyalty APIs"}


def _schema(document: Mapping[str, object]) -> ResponseFormatSchema:
    schema: Final = response_format_schema(document)
    assert schema is not None
    return schema


@pytest.mark.parametrize("native", (False, True))
@pytest.mark.parametrize("inline", (False, True))
def test_native_chat_preserves_signed_empty_thinking(native: bool, inline: bool) -> None:
    thinking: Final = {"type": "thinking", "thinking": "", "signature": "opaque-native-signature"}
    text: Final = {"type": "text", "text": "previous answer"}
    assistant: Final = (
        {"role": "assistant", "content": [thinking, text]}
        if inline
        else {"role": "assistant", "content": text["text"], "thinking_blocks": [thinking]}
    )
    settings: Final = (
        {
            "use_anthropic_oauth": True,
            "anthropic_auth_profile": "fixed-profile",
            "anthropic_execution_mode": "native_sdk",
        }
        if native
        else {}
    )
    result: Final = AnthropicConfig().transform_request(
        model="claude-test-model",
        messages=[{"role": "user", "content": "hello"}, assistant, {"role": "user", "content": "continue"}],
        optional_params={},
        litellm_params=settings,
        headers={},
    )
    assert result["messages"][1]["content"] == [thinking, text]


def test_managed_subscription_metadata_preserves_cached_system_and_thinking() -> None:
    from litellm.llms.anthropic.oauth_policy import ANTHROPIC_OAUTH_BILLING_HEADER
    from litellm.types.router import GenericLiteLLMParams

    settings: Final = {
        "use_anthropic_oauth": True,
        "anthropic_auth_profile": "work",
        "anthropic_oauth_compatibility": "claude_code",
    }
    system: Final = [{"type": "text", "text": "Caller instructions", "cache_control": {"type": "ephemeral"}}]
    thinking: Final = {"type": "thinking", "thinking": "Retained reasoning", "signature": "test-signature"}
    messages: Final = [
        {"role": "system", "content": system},
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "Hello back", "thinking_blocks": [thinking]},
        {"role": "user", "content": "Continue"},
    ]
    result: Final = AnthropicConfig().transform_request(
        model="claude-subscription-test", messages=messages, optional_params={}, litellm_params=settings, headers={}
    )
    assert result["system"] == [{"type": "text", "text": ANTHROPIC_OAUTH_BILLING_HEADER}, *system]
    assert result["messages"][1]["content"][0] == thinking
    assert messages[0]["content"] == system
    assert not set(settings).intersection(result)

    native_tools: Final = [{"name": "get_weather", "input_schema": {"type": "object", "properties": {}}}]
    native_result: Final = AnthropicMessagesConfig().transform_anthropic_messages_request(
        model="claude-subscription-test",
        messages=[{"role": "user", "content": "Hello"}],
        anthropic_messages_optional_request_params={"max_tokens": 16, "system": system, "tools": native_tools},
        litellm_params=GenericLiteLLMParams(**settings),
        headers={},
    )
    assert native_result["system"] == result["system"]
    assert native_result["tools"] == native_tools
    assert not set(settings).intersection(native_result)


@pytest.mark.parametrize("native", (False, True))
def test_json_mode_response_preserves_native_tool_replay(native: bool) -> None:
    from litellm.llms.anthropic.native_transport import decode_native_tool_call_id

    caller: Final = {"type": "code_execution_20250825", "tool_id": "toolu_code"}
    completion: Final = {
        "id": "msg_native_json",
        "type": "message",
        "role": "assistant",
        "model": "claude-emulated-structured-output",
        "content": [
            {
                "type": "tool_use",
                "id": "toolu_json",
                "name": RESPONSE_FORMAT_TOOL_NAME,
                "input": {"input": _RISK_OBJECT},
            },
            {"type": "tool_use", "id": "toolu_user", "name": "lookup", "input": {}, "caller": caller},
            {
                "type": "server_tool_use",
                "id": "srvtoolu_code",
                "name": "bash_code_execution",
                "input": {"command": "printf native"},
            },
            {
                "type": "bash_code_execution_tool_result",
                "tool_use_id": "srvtoolu_code",
                "content": {"type": "bash_code_execution_result", "stdout": "native", "return_code": 0},
            },
        ],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 12, "output_tokens": 30},
    }
    settings: Final = (
        {"use_anthropic_oauth": True, "anthropic_auth_profile": "fixed", "anthropic_execution_mode": "native_sdk"}
        if native
        else {}
    )
    response: Final = AnthropicConfig().transform_response(
        model=completion["model"],
        raw_response=httpx.Response(200, json=completion),
        model_response=ModelResponse(),
        logging_obj=MagicMock(),
        request_data={},
        messages=[{"role": "user", "content": "Assess this change"}],
        optional_params={"tools": [{"name": RESPONSE_FORMAT_TOOL_NAME, "input_schema": _RISK_SCHEMA}]},
        litellm_params=settings,
        encoding=None,
        json_mode=True,
    )
    message: Final = response.choices[0].message
    assert json.loads(message.content) == _RISK_OBJECT
    assert len(message.tool_calls) == 1
    assert message.tool_calls[0].function.name == "lookup"
    provider_fields: Final = message.provider_specific_fields
    assert provider_fields is not None
    server_tool_calls: Final = provider_fields["server_tool_calls"]
    assert len(server_tool_calls) == 1
    assert server_tool_calls[0]["id"] == "srvtoolu_code"
    assert server_tool_calls[0]["function"]["name"] == "bash_code_execution"
    assert provider_fields["tool_results"][0]["tool_use_id"] == "srvtoolu_code"
    replay: Final = decode_native_tool_call_id(message.tool_calls[0].id)
    if native:
        assert replay is not None
        assert replay.identifier == "toolu_user"
        assert replay.caller == caller
    else:
        assert replay is None
        assert message.tool_calls[0].id == "toolu_user"


@pytest.mark.parametrize("native", (False, True))
def test_json_mode_stream_preserves_native_tool_replay(native: bool) -> None:
    from litellm.llms.anthropic.native_transport import decode_native_tool_call_id

    iterator: Final = ModelResponseIterator(
        iter(()), sync_stream=True, json_mode=True, native_sdk=native, response_format_schema=_schema(_RISK_SCHEMA)
    )
    chunks: Final = (
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "tool_use", "id": "toolu_json", "name": RESPONSE_FORMAT_TOOL_NAME, "input": {}},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "input_json_delta", "partial_json": json.dumps({"input": _RISK_OBJECT})},
        },
        {"type": "content_block_stop", "index": 0},
    )
    parsed: Final = tuple(iterator.chunk_parser(chunk=chunk) for chunk in chunks)
    assert json.loads("".join(chunk.choices[0].delta.content or "" for chunk in parsed)) == _RISK_OBJECT
    assert all(not chunk.choices[0].delta.tool_calls for chunk in parsed)
    caller: Final = {"type": "code_execution_20250825", "tool_id": "toolu_code"}
    user_chunk: Final = iterator.chunk_parser(
        chunk={
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "tool_use", "id": "toolu_user", "name": "lookup", "input": {}, "caller": caller},
        }
    )
    tool_call: Final = user_chunk.choices[0].delta.tool_calls[0]
    assert tool_call["function"]["name"] == "lookup"
    replay: Final = decode_native_tool_call_id(tool_call["id"])
    if native:
        assert replay is not None
        assert replay.identifier == "toolu_user"
        assert replay.caller == caller
    else:
        assert replay is None
        assert tool_call["id"] == "toolu_user"
