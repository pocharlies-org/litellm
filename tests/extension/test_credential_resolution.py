import json
import time
from pathlib import Path
from typing import Final

import pytest

from litellm.llms.anthropic.chat.transformation import AnthropicConfig
from litellm.llms.anthropic.common_utils import AnthropicError
from litellm.llms.chatgpt.chat.transformation import ChatGPTConfig
from litellm.llms.chatgpt.common_utils import CHATGPT_ACCOUNT_ID_HEADER
from litellm.llms.chatgpt.responses.transformation import ChatGPTResponsesAPIConfig
from litellm.types.router import GenericLiteLLMParams

_FAR_FUTURE: Final = int(time.time()) + 86_400


def _chatgpt_profile(directory: Path, name: str, token: str, account: str) -> None:
    (directory / f"{name}.json").write_text(
        json.dumps({"access_token": token, "account_id": account, "expires_at": _FAR_FUTURE})
    )


def _anthropic_profile(directory: Path, name: str, token: str) -> None:
    (directory / f"{name}.json").write_text(
        json.dumps({"access_token": token, "expires_at": _FAR_FUTURE, "scope": "user:inference user:profile"})
    )


@pytest.fixture
def chatgpt_tokens(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("CHATGPT_TOKEN_DIR", str(tmp_path))
    monkeypatch.delenv("CHATGPT_AUTH_FILE", raising=False)
    _chatgpt_profile(tmp_path, "auth", "chatgpt-default-token", "acct-default")
    _chatgpt_profile(tmp_path, "account2", "chatgpt-account2-token", "acct-2")
    return tmp_path


def test_each_chatgpt_responses_deployment_uses_its_own_subscription_profile(chatgpt_tokens: Path) -> None:
    config: Final = ChatGPTResponsesAPIConfig()

    profiled: Final = config.validate_environment(
        headers={}, model="gpt-5.5", litellm_params=GenericLiteLLMParams(chatgpt_auth_profile="account2")
    )
    shared: Final = config.validate_environment(headers={}, model="gpt-5.5", litellm_params=GenericLiteLLMParams())

    assert (profiled["Authorization"], profiled[CHATGPT_ACCOUNT_ID_HEADER]) == (
        "Bearer chatgpt-account2-token",
        "acct-2",
    )
    assert (shared["Authorization"], shared[CHATGPT_ACCOUNT_ID_HEADER]) == (
        "Bearer chatgpt-default-token",
        "acct-default",
    )


def test_chatgpt_chat_deployment_resolves_the_same_profile_file(chatgpt_tokens: Path) -> None:
    headers: Final = ChatGPTConfig().validate_environment(
        headers={},
        model="gpt-5.5",
        messages=[],
        optional_params={},
        litellm_params={"chatgpt_auth_profile": "account2"},
    )

    assert headers["Authorization"] == "Bearer chatgpt-account2-token"


def test_anthropic_subscription_deployment_sends_its_profile_token_as_bearer(tmp_path: Path) -> None:
    _anthropic_profile(tmp_path, "auth", "sk-ant-oat01-default")
    _anthropic_profile(tmp_path, "work", "sk-ant-oat01-work")

    headers: Final = AnthropicConfig().validate_environment(
        headers={},
        model="claude-sonnet-5-5",
        messages=[{"role": "user", "content": "hi"}],
        optional_params={},
        litellm_params={
            "use_anthropic_oauth": True,
            "anthropic_auth_profile": "work",
            "anthropic_token_dir": str(tmp_path),
        },
    )
    lowered: Final = {name.lower(): value for name, value in headers.items()}

    assert lowered["authorization"] == "Bearer sk-ant-oat01-work"
    assert "x-api-key" not in lowered
    assert lowered["user-agent"] == "litellm-anthropic-subscription/1.0"


def test_anthropic_subscription_deployment_rejects_a_client_credential(tmp_path: Path) -> None:
    _anthropic_profile(tmp_path, "auth", "sk-ant-oat01-default")

    with pytest.raises(AnthropicError, match="Client credentials cannot override central Anthropic OAuth"):
        AnthropicConfig().validate_environment(
            headers={"x-api-key": "sk-ant-api03-client"},
            model="claude-sonnet-5-5",
            messages=[{"role": "user", "content": "hi"}],
            optional_params={},
            litellm_params={"use_anthropic_oauth": True, "anthropic_token_dir": str(tmp_path)},
        )
