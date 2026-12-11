from typing import Final

import pytest
from staticduo_litellm.compatibility.routes import (
    contribute_lazy_features,
    contributed_openai_routes,
    include_discoverable_router,
)

from litellm.proxy._lazy_features import LAZY_FEATURES, LazyFeature

UPSTREAM: Final = (
    LazyFeature(name="tools", module_path="m.tools", path_prefixes=("/v1/tool", "/tool")),
    LazyFeature(
        name="mcp_discoverable",
        module_path="m.discoverable",
        path_prefixes=("/.well-known/oauth-",),
        path_suffixes=("/authorize",),
    ),
    LazyFeature(name="mcp_byok_oauth", module_path="m.byok", path_prefixes=("/v1/mcp/oauth", "/.well-known/oauth-")),
    LazyFeature(name="mcp_app", module_path="m.mcp", path_prefixes=("/mcp",)),
    LazyFeature(name="unrelated", module_path="m.unrelated", path_prefixes=("/unrelated",)),
    LazyFeature(name="realtime", module_path="m.realtime", path_prefixes=("/v1/realtime",)),
    LazyFeature(name="live_sessions", module_path="m.live_sessions", path_prefixes=("/v1/live",)),
    LazyFeature(name="vantage", module_path="m.vantage", path_prefixes=("/vantage",)),
)


def _by_name(features: tuple[LazyFeature, ...]) -> dict[str, LazyFeature]:  # mutable-ok: local test lookup
    return {feature.name: feature for feature in features}


def test_fork_features_land_at_their_registry_positions() -> None:
    names: Final = [feature.name for feature in contribute_lazy_features(LazyFeature, UPSTREAM)]

    assert names == [
        "tools",
        "mcp_discoverable",
        "mcp_byok_oauth",
        "mcp_app",
        "lazymcp_routes",
        "unrelated",
        "live",
        "realtime",
        "live_sessions",
        "vantage",
        "usage_ai",
    ]


def test_untouched_upstream_features_pass_through_unchanged() -> None:
    contributed: Final = _by_name(contribute_lazy_features(LazyFeature, UPSTREAM))

    assert contributed["unrelated"] is UPSTREAM[4]
    assert contributed["mcp_app"] is UPSTREAM[3]


@pytest.mark.parametrize(
    ("feature", "path", "expected"),
    [
        ("tools", "/tool/list", True),
        ("tools", "/toolset/team/lazymcp", False),
        ("mcp_byok_oauth", "/.well-known/oauth-authorization-server", True),
        ("mcp_byok_oauth", "/.well-known/oauth-protected-resource/lazymcp", False),
        ("mcp_discoverable", "/lazymcp/srv/.well-known/oauth-protected-resource", True),
        ("mcp_discoverable", "/toolset/team/lazymcp/.well-known/oauth-protected-resource", True),
        ("mcp_discoverable", "/srv/authorize", True),
        ("mcp_discoverable", "/lazymcp/srv", False),
        ("lazymcp_routes", "/lazymcp", True),
        ("lazymcp_routes", "/lazymcp/srv/", True),
        ("lazymcp_routes", "/toolset/team/lazymcp", True),
        ("lazymcp_routes", "/lazymcp/srv/.well-known/oauth-protected-resource", False),
        ("lazymcp_routes", "/lazymcp/a/b", False),
        ("realtime", "/v1/live/call-1", True),
        ("realtime", "/v1/realtime", True),
        ("live", "/v1/live/sessions/abc", True),
        ("live_sessions", "/v1/live/sessions/webrtc", True),
        ("live_sessions", "/v1/live/sessions/abc", False),
        ("usage_ai", "/usage/ai/chat", True),
    ],
)
def test_contributed_matching(feature: str, path: str, expected: bool) -> None:
    assert _by_name(contribute_lazy_features(LazyFeature, UPSTREAM))[feature].matches(path) is expected


def test_discoverable_router_keeps_protected_resource_routes_first() -> None:
    assert _by_name(contribute_lazy_features(LazyFeature, UPSTREAM))["mcp_discoverable"].register_fn is (
        include_discoverable_router
    )


@pytest.mark.parametrize("missing", ["tools", "mcp_app", "realtime", "live_sessions", "vantage"])
def test_missing_upstream_anchor_fails_loudly(missing: str) -> None:
    with pytest.raises(LookupError, match=missing):
        contribute_lazy_features(LazyFeature, tuple(feature for feature in UPSTREAM if feature.name != missing))


def test_proxy_registry_includes_contributions() -> None:
    names: Final = [feature.name for feature in LAZY_FEATURES]

    assert names.index("lazymcp_routes") == names.index("mcp_app") + 1
    assert names.index("live") == names.index("realtime") - 1
    assert names.index("usage_ai") == names.index("vantage") + 1


@pytest.mark.parametrize(
    ("route", "expected"),
    [
        ("/v1/live/sessions/webrtc", True),
        ("/openai/v1/live/sessions/webrtc/sess_1/attach", True),
        ("/live", True),
        ("/v1/live/call_1", True),
        ("/openai/v1/live/call_1", True),
        ("/live/sessions/sess_1/fork", True),
        ("/v1/live/sessions/sess_1/content", True),
        ("/openai/v1/live/sessions/sess_1/hangup", True),
        ("/v1/live/sessions/sess_1/attach", True),
        ("/v1/live/sessions/sess_1/unknown", False),
        ("/v1/live/call_1/extra", False),
    ],
)
def test_contributed_live_routes_are_llm_api_routes(route: str, expected: bool) -> None:
    from litellm.proxy.auth.route_checks import RouteChecks

    assert RouteChecks.is_llm_api_route(route=route) is expected


def test_openai_route_group_contains_each_contributed_route_once() -> None:
    from litellm.proxy._types import LiteLLMRoutes

    contributed: Final = contributed_openai_routes()
    openai_routes: Final = LiteLLMRoutes.openai_routes.value

    assert len(contributed) == 30
    assert all(openai_routes.count(route) == 1 for route in contributed)
    assert all(LiteLLMRoutes.llm_api_routes.value.count(route) == 1 for route in contributed)
