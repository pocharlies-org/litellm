"""Operator-granted trust for Codex voice calls created outside the proxy."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final, cast

_CALL_ID: Final = re.compile(r"^rtc_[A-Za-z0-9_-]+$")
_PROFILE: Final = re.compile(r"^[A-Za-z0-9_-]+$")
_PROVIDER_PREFIX: Final = "chatgpt/"
USERS_ENV: Final = "STATICDUO_TRUSTED_VOICE_CALL_USERS"
ALIAS_ENV: Final = "STATICDUO_TRUSTED_VOICE_CALL_ALIAS"


@dataclass(frozen=True, slots=True)
class TrustedVoiceCall:
    """Routing pinned by the deployment, never by the caller-supplied call ID."""

    alias: str
    model: str
    profile: str | None
    api_base: str | None


def trusted_voice_users() -> frozenset[str]:
    """Callers allowed to attach a call the proxy did not create."""
    return frozenset(name.strip() for name in os.getenv(USERS_ENV, "").split(",") if name.strip())


def trusted_voice_alias() -> str:
    """Deployment alias that owns the voice account, empty when unset."""
    return os.getenv(ALIAS_ENV, "").strip()


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _deployment_params(model_list: Sequence[object] | None, alias: str) -> Mapping[str, object] | None:
    """Read the deployment row without assuming the router inventory is well shaped."""
    for entry in model_list or ():
        if not isinstance(entry, dict):
            continue
        row: dict[str, object] = cast(dict[str, object], entry)
        if row.get("model_name") != alias:
            continue
        params: object = row.get("litellm_params")
        if not isinstance(params, dict):
            return None
        return cast(dict[str, object], params)
    return None


def resolve_trusted_voice_call(
    user_id: str | None, token: str, model_list: Sequence[object] | None
) -> TrustedVoiceCall | None:
    """Return the pinned voice routing, or None when the attach is not trusted."""
    users: frozenset[str] = trusted_voice_users()
    alias: str = trusted_voice_alias()
    if not users or not alias or user_id not in users or not _CALL_ID.fullmatch(token):
        return None
    params: Mapping[str, object] | None = _deployment_params(model_list, alias)
    if params is None:
        return None
    model: str | None = _text(params.get("model"))
    if model is None or not model.startswith(_PROVIDER_PREFIX):
        return None
    resolved_model: str = model.removeprefix(_PROVIDER_PREFIX).strip()
    if not resolved_model:
        return None
    profile: str | None = _text(params.get("chatgpt_auth_profile"))
    if profile is not None and not _PROFILE.fullmatch(profile):
        return None
    return TrustedVoiceCall(
        alias=alias,
        model=resolved_model,
        profile=profile,
        api_base=_text(params.get("api_base")),
    )
