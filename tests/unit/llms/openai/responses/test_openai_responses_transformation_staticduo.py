from collections.abc import Mapping
from typing import Final
from unittest.mock import Mock

import pytest

from litellm.litellm_core_utils.litellm_logging import Logging as LiteLLMLoggingObj
from litellm.llms.openai.responses.transformation import OpenAIResponsesAPIConfig
from litellm.types.llms.openai import ResponsesAPIStreamEvents


@pytest.mark.parametrize(
    "usage",
    [
        pytest.param(
            {
                "prompt_tokens": 29732,
                "completion_tokens": 267,
                "total_tokens": 29999,
                "prompt_tokens_details": {"cached_tokens": 10},
                "completion_tokens_details": {"reasoning_tokens": 3},
            },
            id="chat-completions-usage",
        ),
        pytest.param(
            {
                "input_tokens": 29732,
                "output_tokens": 267,
                "total_tokens": 29999,
                "input_tokens_details": {"cached_tokens": 10},
                "output_tokens_details": {"reasoning_tokens": 3},
            },
            id="responses-usage",
        ),
    ],
)
def test_completed_stream_event_reports_responses_usage(usage: Mapping[str, object]) -> None:
    event: Final = OpenAIResponsesAPIConfig().transform_streaming_response(
        model="gpt-5.5",
        parsed_chunk={
            "type": "response.completed",
            "response": {"id": "resp_123", "created_at": 1710000000, "output": [], "usage": usage},
        },
        logging_obj=Mock(spec=LiteLLMLoggingObj),
    )

    assert event.type == ResponsesAPIStreamEvents.RESPONSE_COMPLETED
    assert event.response.usage.input_tokens == 29732
    assert event.response.usage.output_tokens == 267
    assert event.response.usage.total_tokens == 29999
    assert event.response.usage.input_tokens_details.cached_tokens == 10
    assert event.response.usage.output_tokens_details.reasoning_tokens == 3
