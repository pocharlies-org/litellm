import json
from base64 import urlsafe_b64encode
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Final
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from litellm.constants import LITELLM_PROXY_MASTER_KEY_ALIAS
from litellm.llms.chatgpt.common_utils import OPENAI_AUTH_CLAIM_KEY
from litellm.proxy import proxy_server
from litellm.proxy._types import LitellmUserRoles, UserAPIKeyAuth
from litellm.proxy.auth import user_api_key_auth
from litellm.proxy.common_utils.user_api_key_cache import UserApiKeyCache
from litellm.proxy.realtime_endpoints import codex_existing_call
from litellm.realtime_api import existing_call_transport
from litellm.redis.stores.auth_cache import AuthObject
from tests.unit.proxy._prisma import prisma_with_empty_config

_KEY: Final = "sk-synthetic-codex-voice"
_KEY_DIGEST: Final = sha256(_KEY.encode()).hexdigest()
_PATH: Final = "/v1/live/rtc_test_x-Y2"
_MODEL: Final = "chatgpt-staticduo/gpt-live-1.1-codex"
_ACCOUNT: Final = "test-account"
_USER: Final = "test-user"
_FEDORA_OWNER_ID: Final = "f006a36d-25f7-4bc5-a980-c32787b1a251"
_EXPIRES_AT: Final = 1_800_000_000
_PROVIDER_EVENT: Final = '{"type":"session.created"}'


def _identity_digest(account: str, user: str) -> str:
    return sha256(json.dumps((account, user), separators=(",", ":")).encode()).hexdigest()


def _write_profile(path: Path, account: str, user: str) -> str:
    claims: Final = json.dumps(
        {
            "exp": _EXPIRES_AT,
            OPENAI_AUTH_CLAIM_KEY: {"chatgpt_account_id": account, "chatgpt_user_id": user},
        }
    )
    payload: Final = urlsafe_b64encode(claims.encode()).decode().rstrip("=")
    token: Final = f"synthetic.{payload}.signature"
    _ = path.write_text(json.dumps({"access_token": token, "account_id": account}))
    return token


class _Provider:
    async def __aiter__(self) -> AsyncGenerator[str]:
        yield _PROVIDER_EVENT


@asynccontextmanager
async def _provider_connection(*_args: object, **_kwargs: object) -> AsyncGenerator[_Provider]:
    yield _Provider()


@pytest.fixture
def provider_connect(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Mock:
    monkeypatch.setenv("CHATGPT_TOKEN_DIR", str(tmp_path))
    monkeypatch.setenv("LITELLM_CODEX_VOICE_KEY_SHA256", _KEY_DIGEST)
    monkeypatch.setenv("LITELLM_CODEX_VOICE_IDENTITY_SHA256", _identity_digest(_ACCOUNT, _USER))
    monkeypatch.setenv("LITELLM_CODEX_VOICE_PROFILE", "fedora-staticduo")
    monkeypatch.delenv("LITELLM_CODEX_VOICE_OWNER_ID", raising=False)
    monkeypatch.setattr(proxy_server, "general_settings", {})
    monkeypatch.setattr(proxy_server, "llm_router", None)
    monkeypatch.setattr(proxy_server, "llm_model_list", None)
    monkeypatch.setattr(existing_call_transport, "time", SimpleNamespace(time=lambda: _EXPIRES_AT - 3600))
    connect: Final = Mock(side_effect=_provider_connection)
    monkeypatch.setattr(existing_call_transport, "_DirectConnect", connect)
    return connect


def _set_auth(
    monkeypatch: pytest.MonkeyPatch,
    *,
    owner: str = "staticduo",
    virtual_key: bool = True,
    validated_digest: str = _KEY_DIGEST,
    role: LitellmUserRoles | None = None,
    revoked: bool = False,
    session_token: bool = False,
    jwt_authenticated: bool = False,
) -> AsyncMock:
    async def authenticate(request: Request, api_key: str) -> UserAPIKeyAuth:
        assert api_key == f"Bearer {_KEY}"
        assert await request.json() == {"model": _MODEL}
        if revoked:
            raise HTTPException(401, "Test key revoked")
        return UserAPIKeyAuth(
            api_key=validated_digest,
            user_id=owner,
            user_role=role,
            models=[_MODEL],
            is_session_token=session_token,
            jwt_claims={"sub": owner} if jwt_authenticated else None,
        ).model_copy(update={"via_virtual_key": virtual_key})

    auth: Final = AsyncMock(side_effect=authenticate)
    monkeypatch.setattr(user_api_key_auth, "user_api_key_auth", auth)
    return auth


def _assert_denied(path: str, key: str, close_code: int) -> None:
    client: Final = TestClient(proxy_server.app)
    with (
        pytest.raises(WebSocketDisconnect) as rejected,
        client.websocket_connect(path, headers={"Authorization": f"Bearer {key}"}),
    ):
        pytest.fail("The existing call was accepted")
    assert rejected.value.code == close_code


def _seed_virtual_key(monkeypatch: pytest.MonkeyPatch, owner: str) -> None:
    cache: Final = UserApiKeyCache()
    key: Final = UserAPIKeyAuth(
        token=_KEY_DIGEST, api_key=_KEY_DIGEST, user_id=owner, user_role=LitellmUserRoles.PROXY_ADMIN, models=[_MODEL]
    )
    cache.set_cache(AuthObject.virtual_key(_KEY_DIGEST), key, model_type=UserAPIKeyAuth)
    monkeypatch.setattr(proxy_server, "user_api_key_cache", cache)
    monkeypatch.setattr(proxy_server, "prisma_client", prisma_with_empty_config())
    monkeypatch.setattr(proxy_server, "master_key", "sk-synthetic-master")
    monkeypatch.setattr(proxy_server, "user_custom_auth", None)


@pytest.mark.parametrize(
    ("profile", "filename", "other_filename"),
    (("fedora-staticduo", "staticduo.json", "auth.json"), ("nas-default", "auth.json", "staticduo.json")),
)
@pytest.mark.parametrize("role", (None, LitellmUserRoles.PROXY_ADMIN), ids=("default-role", "proxy-admin-owner"))
def test_existing_call_uses_the_pinned_profile_and_unmodified_call_id(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    provider_connect: Mock,
    profile: str,
    filename: str,
    other_filename: str,
    role: LitellmUserRoles | None,
) -> None:
    auth: Final = _set_auth(monkeypatch, role=role)
    monkeypatch.setenv("LITELLM_CODEX_VOICE_PROFILE", profile)
    token: Final = _write_profile(tmp_path / filename, _ACCOUNT, _USER)
    _ = _write_profile(tmp_path / other_filename, _ACCOUNT, "other-user")

    client: Final = TestClient(proxy_server.app)
    with client.websocket_connect(_PATH, headers={"Authorization": f"Bearer {_KEY}"}) as websocket:
        assert websocket.receive_text() == _PROVIDER_EVENT

    auth.assert_awaited_once()
    assert auth.call_args.kwargs["api_key"] == f"Bearer {_KEY}"
    provider_connect.assert_called_once()
    assert provider_connect.call_args.args == (f"wss://api.openai.com{_PATH}",)
    assert provider_connect.call_args.kwargs["additional_headers"] == (
        ("Authorization", f"Bearer {token}"),
        ("ChatGPT-Account-Id", _ACCOUNT),
        ("OpenAI-Alpha", "quicksilver=v2"),
    )


@pytest.mark.parametrize(
    ("configured_owner", "key_owner"),
    (
        pytest.param(None, "staticduo", id="default-owner"),
        pytest.param(_FEDORA_OWNER_ID, _FEDORA_OWNER_ID, id="configured-internal-owner"),
    ),
)
def test_existing_call_accepts_the_expected_virtual_key_owner(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    provider_connect: Mock,
    configured_owner: str | None,
    key_owner: str,
) -> None:
    if configured_owner is not None:
        monkeypatch.setenv("LITELLM_CODEX_VOICE_OWNER_ID", configured_owner)
    _seed_virtual_key(monkeypatch, key_owner)
    _ = _write_profile(tmp_path / "staticduo.json", _ACCOUNT, _USER)

    client: Final = TestClient(proxy_server.app)
    with client.websocket_connect(_PATH, headers={"Authorization": f"Bearer {_KEY}"}) as websocket:
        assert websocket.receive_text() == _PROVIDER_EVENT

    provider_connect.assert_called_once()


@pytest.mark.parametrize(
    "configured_owner",
    (
        pytest.param(_FEDORA_OWNER_ID, id="default-owner-does-not-match-explicit-id"),
        pytest.param(" staticduo ", id="owner-id-is-not-normalized"),
        pytest.param("", id="empty-value-does-not-fall-back-to-default"),
    ),
)
def test_existing_call_rejects_the_default_owner_when_an_owner_setting_does_not_match(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, provider_connect: Mock, configured_owner: str
) -> None:
    monkeypatch.setenv("LITELLM_CODEX_VOICE_OWNER_ID", configured_owner)
    _seed_virtual_key(monkeypatch, "staticduo")
    _ = _write_profile(tmp_path / "staticduo.json", _ACCOUNT, _USER)

    _assert_denied(_PATH, _KEY, 1008)
    provider_connect.assert_not_called()


@pytest.mark.parametrize(
    ("key", "owner", "virtual_key", "validated_digest", "role", "revoked", "session_token", "jwt_authenticated"),
    (
        pytest.param("sk-other", "staticduo", True, _KEY_DIGEST, None, False, False, False, id="unlisted-key"),
        pytest.param(
            "synthetic.session.signature",
            "staticduo",
            False,
            _KEY_DIGEST,
            None,
            False,
            True,
            False,
            id="session-bearer",
        ),
        pytest.param(_KEY, "other-owner", True, _KEY_DIGEST, None, False, False, False, id="wrong-owner"),
        pytest.param(_KEY, "staticduo", False, _KEY_DIGEST, None, False, False, False, id="non-virtual-key"),
        pytest.param(_KEY, "staticduo", True, "0" * 64, None, False, False, False, id="wrong-validated-digest"),
        pytest.param(
            _KEY,
            "staticduo",
            True,
            LITELLM_PROXY_MASTER_KEY_ALIAS,
            LitellmUserRoles.PROXY_ADMIN,
            False,
            False,
            False,
            id="master-key-auth",
        ),
        pytest.param(_KEY, "staticduo", True, _KEY_DIGEST, None, False, True, False, id="session-token-auth"),
        pytest.param(_KEY, "staticduo", True, _KEY_DIGEST, None, False, False, True, id="jwt-auth"),
        pytest.param(_KEY, "staticduo", True, _KEY_DIGEST, None, True, False, False, id="revoked-key"),
    ),
)
def test_existing_call_rejects_credentials_without_exact_virtual_key_ownership(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    provider_connect: Mock,
    key: str,
    owner: str,
    virtual_key: bool,
    validated_digest: str,
    role: LitellmUserRoles | None,
    revoked: bool,
    session_token: bool,
    jwt_authenticated: bool,
) -> None:
    auth: Final = _set_auth(
        monkeypatch,
        owner=owner,
        virtual_key=virtual_key,
        validated_digest=validated_digest,
        role=role,
        revoked=revoked,
        session_token=session_token,
        jwt_authenticated=jwt_authenticated,
    )
    _ = _write_profile(tmp_path / "staticduo.json", _ACCOUNT, _USER)

    _assert_denied(_PATH, key, 1008)
    assert auth.await_count == int(key == _KEY)
    provider_connect.assert_not_called()


@pytest.mark.parametrize("user", (None, "other-user"), ids=("missing-profile", "wrong-profile-user"))
def test_existing_call_rejects_unavailable_pinned_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, provider_connect: Mock, user: str | None
) -> None:
    _ = _set_auth(monkeypatch)
    _ = _write_profile(tmp_path / "auth.json", _ACCOUNT, _USER)
    if user is not None:
        _ = _write_profile(tmp_path / "staticduo.json", _ACCOUNT, user)

    _assert_denied(_PATH, _KEY, 1011)
    provider_connect.assert_not_called()


def test_existing_call_retains_model_policy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, provider_connect: Mock
) -> None:
    _ = _set_auth(monkeypatch)
    _ = _write_profile(tmp_path / "staticduo.json", _ACCOUNT, _USER)
    pre_call: Final = AsyncMock(return_value=({"model": _MODEL, "metadata": {"guardrails": ["voice-filter"]}}, None))
    monkeypatch.setattr(codex_existing_call, "process_codex_request", pre_call)

    _assert_denied(_PATH, _KEY, 1008)

    pre_call.assert_awaited_once()
    provider_connect.assert_not_called()
