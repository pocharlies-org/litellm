from copy import deepcopy
from typing import Final

import pytest

from litellm.litellm_core_utils.prompt_templates.factory import (
    anthropic_messages_pt,
    resolve_structured_messages,
)


@pytest.mark.parametrize("encrypted", (False, True))
def test_resolve_structured_messages_preserves_delegated_user_task_without_ciphertext(encrypted: bool) -> None:
    content: Final[list[dict[str, object]]] = [{"type": "input_text", "text": "Review the patch"}]
    if encrypted:
        content.append({"type": "encrypted_content", "encrypted_content": "opaque-provider-task"})
    request: Final = {
        "instructions": "Be concise",
        "input": [
            {"role": "assistant", "content": "Previous answer"},
            {"type": "agent_message", "author": "/root", "recipient": "/root/child", "content": content},
            {"role": "user", "content": "<system-reminder>Environment</system-reminder>"},
        ],
    }
    original: Final = deepcopy(request)

    resolved: Final = resolve_structured_messages(messages=None, request_kwargs=request)

    assert resolved is not None
    assert [(message["role"], message["content"]) for message in resolved] == [
        ("system", "Be concise"),
        ("assistant", "Previous answer"),
        ("user", "Review the patch"),
        ("user", "<system-reminder>Environment</system-reminder>"),
    ]
    assert request == original


def test_anthropic_messages_pt_rejects_non_object_tool_input():
    messages = [
        {"role": "user", "content": "List files"},
        {
            "role": "assistant",
            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "ls", "arguments": "[]"}}],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "a.txt"},
    ]

    with pytest.raises(TypeError, match="arguments must be a JSON object"):
        anthropic_messages_pt(messages, model="claude-sonnet-4-5", llm_provider="anthropic")


def test_native_anthropic_replays_caller_and_avoids_collisions_when_splitting_arguments():
    from litellm.llms.anthropic.native_transport import encode_native_tool_call_id

    caller = {"type": "direct"}
    encoded_id = encode_native_tool_call_id({"id": "toolu_replay", "caller": caller})
    messages = [
        {"role": "user", "content": "List the files"},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": encoded_id,
                    "type": "function",
                    "function": {"name": "ls", "arguments": '{"path":"/a"}{"path":"/b"}'},
                },
                {
                    "id": "toolu_replay__concat_1",
                    "type": "function",
                    "function": {"name": "ls", "arguments": "{}"},
                },
            ],
        },
        {"role": "tool", "tool_call_id": encoded_id, "content": "replayed"},
        {"role": "tool", "tool_call_id": "toolu_replay__concat_1", "content": "sibling"},
    ]

    _, assistant, results = anthropic_messages_pt(
        messages, model="claude-sonnet-4-5", llm_provider="anthropic", native_sdk=True
    )

    assert [(block["id"], block.get("caller")) for block in assistant["content"]] == [
        ("toolu_replay", caller),
        ("toolu_replay__concat_2", caller),
        ("toolu_replay__concat_1", None),
    ]
    assert {block["tool_use_id"]: block["content"] for block in results["content"]} == {
        "toolu_replay": "replayed",
        "toolu_replay__concat_2": "replayed",
        "toolu_replay__concat_1": "sibling",
    }
