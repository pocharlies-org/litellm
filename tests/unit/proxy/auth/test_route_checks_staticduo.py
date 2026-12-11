from typing import Final

import pytest
from fastapi import Request

from litellm.proxy._types import (
    LitellmUserRoles,
    UserAPIKeyAuth,
)
from litellm.proxy.auth.route_checks import RouteChecks


@pytest.mark.parametrize("route", ["/live", "/v1/live", "/v1/live/rtc_litellm_test"])
def test_codex_live_routes_allow_inference_keys(route: str) -> None:
    request: Final = Request({"type": "http", "method": "GET", "path": route, "query_string": b"", "headers": []})
    assert RouteChecks.is_llm_api_route(route)
    for group in ("openai_routes", "llm_api_routes"):
        token: Final = UserAPIKeyAuth(user_role=LitellmUserRoles.INTERNAL_USER, allowed_routes=[group])
        assert RouteChecks.is_virtual_key_allowed_to_call_route(route=route, valid_token=token, request=request)
        RouteChecks.non_proxy_admin_allowed_routes_check(
            user_obj=None,
            _user_role=LitellmUserRoles.INTERNAL_USER,
            route=route,
            request=request,
            valid_token=token,
            request_data={},
        )
