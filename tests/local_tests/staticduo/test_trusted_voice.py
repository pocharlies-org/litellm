from collections.abc import Mapping, Sequence
from typing import Final

import pytest

from staticduo_litellm.codex.trusted_voice import (
    ALIAS_ENV,
    USERS_ENV,
    TrustedVoiceCall,
    resolve_trusted_voice_call,
)

DEPLOYMENTS: Final = (
    {
        "model_name": "voice-alias",
        "litellm_params": {
            "model": "chatgpt/gpt-live-1.1-codex",
            "chatgpt_auth_profile": "staticduo",
            "api_base": "https://voice.example/backend-api/codex",
        },
    },
)


def _enable(monkeypatch: pytest.MonkeyPatch, users: str = "staticduo", alias: str = "voice-alias") -> None:
    monkeypatch.setenv(USERS_ENV, users)
    monkeypatch.setenv(ALIAS_ENV, alias)


@pytest.mark.parametrize(
    ("users", "alias", "user_id", "token"),
    [
        ("", "voice-alias", "staticduo", "rtc_ext"),  # policy disabled
        ("staticduo", "", "staticduo", "rtc_ext"),  # alias not configured
        ("someone-else", "voice-alias", "staticduo", "rtc_ext"),  # caller not trusted
        ("staticduo", "voice-alias", None, "rtc_ext"),  # anonymous caller
        ("staticduo", "voice-alias", "staticduo", "call_ext"),  # not a realtime call ID
        ("staticduo", "voice-alias", "staticduo", "rtc_ext/bad"),  # path separator in ID
        ("staticduo", "missing-alias", "staticduo", "rtc_ext"),  # alias not deployed
    ],
)
def test_rejected_attaches(
    monkeypatch: pytest.MonkeyPatch, users: str, alias: str, user_id: str | None, token: str
) -> None:
    _enable(monkeypatch, users, alias)
    assert resolve_trusted_voice_call(user_id, token, DEPLOYMENTS) is None


def test_rejects_non_chatgpt_deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable(monkeypatch)
    deployments: Sequence[Mapping[str, object]] = (
        {"model_name": "voice-alias", "litellm_params": {"model": "gpt-live-1.1-codex"}},
    )
    assert resolve_trusted_voice_call("staticduo", "rtc_ext", deployments) is None


def test_rejects_malformed_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable(monkeypatch)
    deployments: Sequence[Mapping[str, object]] = (
        {"model_name": "voice-alias", "litellm_params": {"model": "chatgpt/gpt-live", "chatgpt_auth_profile": "a b"}},
    )
    assert resolve_trusted_voice_call("staticduo", "rtc_ext", deployments) is None


def test_pins_routing_from_the_deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable(monkeypatch)
    resolved: Final = resolve_trusted_voice_call("staticduo", "rtc_ext", DEPLOYMENTS)
    assert resolved == TrustedVoiceCall(
        alias="voice-alias",
        model="gpt-live-1.1-codex",
        profile="staticduo",
        api_base="https://voice.example/backend-api/codex",
    )


def test_ignores_non_mapping_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable(monkeypatch)
    assert resolve_trusted_voice_call("staticduo", "rtc_ext", ("unexpected", None, DEPLOYMENTS[0])) == (
        TrustedVoiceCall(
            alias="voice-alias",
            model="gpt-live-1.1-codex",
            profile="staticduo",
            api_base="https://voice.example/backend-api/codex",
        )
    )
