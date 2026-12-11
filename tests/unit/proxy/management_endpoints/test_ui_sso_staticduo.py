import os
from collections.abc import Mapping
from http.cookies import SimpleCookie
from types import SimpleNamespace
from typing import Final
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import Request, Response

from litellm.caching.dual_cache import DualCache
from litellm.proxy._types import (
    UserAPIKeyAuth,
)
from litellm.proxy.management_endpoints.ui_sso import (
    CliSsoTeamDetail,
    google_login,
    read_return_to_cookie,
)
from tests._master_key import MASTER_KEY
from tests.unit.proxy.auth._user_table import UserTable, prisma_over

_SSO_PROVIDER_ENV_VARS: Final = (
    "DISABLE_ADMIN_UI",
    "MICROSOFT_CLIENT_ID",
    "GOOGLE_CLIENT_ID",
    "GENERIC_CLIENT_ID",
    "SAML_IDP_METADATA_URL",
    "SAML_IDP_METADATA_XML",
)


def _make_https_request() -> Request:
    request: Final = MagicMock(spec=Request)
    request.url.scheme = "https"
    request.headers = {}
    request.client = MagicMock()
    request.client.host = "203.0.113.5"
    return request


def _make_http_request() -> Request:
    request: Final = MagicMock(spec=Request)
    request.url.scheme = "http"
    request.headers = {}
    request.client = MagicMock()
    request.client.host = "203.0.113.5"
    return request


_CLI_LOGIN_ID: Final = "cli-password-login-session-01"


def _cli_flow_cache() -> DualCache:
    from litellm.proxy.management_endpoints.ui_sso import _set_cli_sso_flow

    cache: Final = DualCache()
    _set_cli_sso_flow(
        login_id=_CLI_LOGIN_ID,
        cache=cache,
        flow={
            "poll_secret_hash": "poll-secret-hash",
            "user_code_hash": "user-code-hash",
            "sso_complete": False,
            "user_code_verified": False,
            "session_data": None,
        },
    )
    return cache


def _dashboard_session_cookie(cookie_user_id: str) -> str:
    import jwt

    return jwt.encode(
        {"user_id": cookie_user_id, "key": "sk-ui-session-key", "login_method": "username_password", "exp": 4102444800},
        MASTER_KEY,
        algorithm="HS256",
    )


def _team_details_for(
    **kwargs: object,  # kwargs-ok: stands in for fetch_cli_sso_team_details
) -> tuple[CliSsoTeamDetail, ...]:
    teams: Final = kwargs["teams"]
    assert isinstance(teams, list)
    return tuple(CliSsoTeamDetail(team_id=team, team_alias=team, team_models=()) for team in teams)


async def _cli_sign_in_on_a_proxy_without_sso(
    *,
    cli_cache: DualCache,
    cookies: Mapping[str, str],
    session_key: UserAPIKeyAuth | None = None,
    users: UserTable | None = None,
    general_settings: Mapping[str, object] | None = None,
    custom_ui_sso_handler: object | None = None,
    premium_user: bool = True,
    user_code: str | None = None,
) -> Response:
    from litellm.proxy.management_endpoints.ui_sso import google_login

    async def stored_session_key(
        *args: object,
        **kwargs: object,  # kwargs-ok: stands in for get_key_object
    ) -> UserAPIKeyAuth:
        if session_key is None:
            raise ValueError("key not found")
        return session_key

    env_without_sso_providers: Final = {
        name: value for name, value in os.environ.items() if name not in _SSO_PROVIDER_ENV_VARS
    }
    mock_request: Final = MagicMock(spec=Request)
    mock_request.base_url = "http://localhost:4000/"
    mock_request.url.scheme = "http"
    mock_request.headers = {}
    mock_request.scope = {}
    mock_request.client = SimpleNamespace(host="127.0.0.1", port=52000)
    mock_request.cookies = dict(cookies)

    with (
        patch.dict(os.environ, env_without_sso_providers, clear=True),
        patch("litellm.proxy.proxy_server.premium_user", premium_user),
        patch("litellm.proxy.proxy_server.prisma_client", prisma_over(users or UserTable())),
        patch("litellm.proxy.proxy_server.master_key", MASTER_KEY),
        patch("litellm.proxy.proxy_server.general_settings", dict(general_settings or {})),
        patch("litellm.proxy.proxy_server.user_api_key_cache", MagicMock()),
        patch("litellm.proxy.proxy_server.cli_sso_session_cache", cli_cache),
        patch("litellm.proxy.proxy_server.user_custom_ui_sso_sign_in_handler", custom_ui_sso_handler),
        patch("litellm.proxy.management_endpoints.ui_sso.show_missing_vars_in_env", return_value=None),
        patch("litellm.proxy.auth.auth_checks.get_key_object", stored_session_key),
        patch(
            "litellm.proxy.management_endpoints.ui_sso.fetch_cli_sso_team_details",
            AsyncMock(side_effect=_team_details_for),
        ),
    ):
        return await google_login(request=mock_request, source="litellm-cli", key=_CLI_LOGIN_ID, user_code=user_code)


def _stored_cli_flow(cli_cache: DualCache) -> Mapping[str, object]:
    from litellm.proxy.management_endpoints.ui_sso import _get_cli_sso_flow_or_raise

    return _get_cli_sso_flow_or_raise(login_id=_CLI_LOGIN_ID, cache=cli_cache)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("public_ui_url", "expected_login_url"),
    (
        ("https://ui.example.com/", "https://ui.example.com/ui/login?resume=1"),
        (None, "https://backend.example.com/ui/login"),
    ),
    ids=("split_hosts", "monolith"),
)
async def test_no_sso_mcp_sign_in_preserves_the_backend_return_path(
    monkeypatch: pytest.MonkeyPatch, public_ui_url: str | None, expected_login_url: str
) -> None:
    from litellm.proxy import proxy_server

    for name in _SSO_PROVIDER_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PROXY_BASE_URL", "https://backend.example.com")
    if public_ui_url is None:
        monkeypatch.delenv("LITELLM_UI_PUBLIC_URL", raising=False)
    else:
        monkeypatch.setenv("LITELLM_UI_PUBLIC_URL", public_ui_url)
    monkeypatch.setattr(proxy_server, "master_key", MASTER_KEY)
    monkeypatch.setattr(proxy_server, "prisma_client", object())
    monkeypatch.setattr(proxy_server, "user_custom_ui_sso_sign_in_handler", None)
    return_to: Final = "/mcp/authorize?client_id=llm_dcrc_abc"
    request: Final = _make_https_request()
    request.base_url = "https://backend.example.com/"
    request.headers = {"origin": "https://untrusted.example", "x-forwarded-host": "untrusted.example"}
    request.cookies = {}

    response: Final = await google_login(request=request, return_to=return_to)

    assert (response.status_code, response.headers["location"]) == (303, expected_login_url)
    cookies: Final = SimpleCookie()
    for cookie in response.headers.getlist("set-cookie"):
        cookies.load(cookie)
    return_cookie: Final = cookies["litellm_cp_return_to"]
    assert return_cookie["httponly"] and not return_cookie["domain"]
    request.cookies = {"litellm_cp_return_to": return_cookie.value}
    assert read_return_to_cookie(request) == return_to


@pytest.mark.asyncio
@pytest.mark.parametrize("needs_reset", [False, True])
async def test_cli_password_login_keeps_the_return_on_the_backend_for_split_hosts(
    monkeypatch: pytest.MonkeyPatch, needs_reset: bool
) -> None:
    monkeypatch.setenv("LITELLM_UI_PUBLIC_URL", "http://dashboard.local:4001/")
    cli_cache: Final = _cli_flow_cache()
    session_key: Final = (
        UserAPIKeyAuth(
            user_id="u-invited",
            expires="2099-01-01T00:00:00+00:00",
            metadata={"password_reset_required": True},
        )
        if needs_reset
        else None
    )
    response: Final = await _cli_sign_in_on_a_proxy_without_sso(
        cli_cache=cli_cache,
        cookies={"token": _dashboard_session_cookie("u-invited")} if needs_reset else {},
        session_key=session_key,
    )

    assert response.status_code == 303
    expected_page: Final = "/ui/change-password/" if needs_reset else "/ui/login?resume=1"
    assert response.headers["location"] == f"http://dashboard.local:4001{expected_page}"
    cookies: Final = SimpleCookie()
    for cookie in response.headers.getlist("set-cookie"):
        cookies.load(cookie)
    return_cookie: Final = cookies["litellm_cp_return_to"]
    assert return_cookie["httponly"] and not return_cookie["domain"]
    request: Final = _make_http_request()
    request.cookies = {"litellm_cp_return_to": return_cookie.value}
    with patch("litellm.proxy.proxy_server.master_key", MASTER_KEY):
        assert read_return_to_cookie(request) == f"/sso/key/generate?source=litellm-cli&key={_CLI_LOGIN_ID}"
    assert _stored_cli_flow(cli_cache)["sso_complete"] is False
