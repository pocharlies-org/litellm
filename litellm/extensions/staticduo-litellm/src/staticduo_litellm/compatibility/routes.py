"""StaticDuo routes contributed to LiteLLM's lazy feature registry and route groups."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import replace
from functools import reduce
from itertools import product
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from fastapi import FastAPI

    from litellm.proxy._lazy_features import LazyFeature

LIVE_PREFIXES: Final = ("/openai/v1/live", "/v1/live", "/live")
LIVE_SESSION_PREFIXES: Final = ("/openai/v1/live/sessions", "/v1/live/sessions", "/live/sessions")
WEBRTC_PREFIXES: Final = tuple(f"{prefix}/webrtc" for prefix in LIVE_SESSION_PREFIXES)
LIVE_SESSION_ACTIONS: Final = ("fork", "content", "accept", "reject", "refer", "hangup")
PROTECTED_RESOURCE: Final = "/.well-known/oauth-protected-resource"
LAZYMCP_PROTECTED_RESOURCE: Final = (
    re.compile(r"/lazymcp(?:/[^/]+)?/\.well-known/oauth-protected-resource"),
    re.compile(r"/toolset/[^/]+/lazymcp/\.well-known/oauth-protected-resource"),
)
LAZYMCP_TRANSPORT: Final = re.compile(r"(?:/lazymcp(?:/[^/]+)?|/toolset/[^/]+/lazymcp)/?")


def _joined(prefixes: tuple[str, ...], suffixes: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(prefix + suffix for prefix, suffix in product(prefixes, suffixes))


def contributed_openai_routes() -> tuple[str, ...]:
    return (
        *_joined(WEBRTC_PREFIXES, ("", "/{session_id}/attach")),
        *_joined(LIVE_PREFIXES, ("", "/{call_id}")),
        *_joined(LIVE_SESSION_PREFIXES, tuple(f"/{{session_id}}/{action}" for action in LIVE_SESSION_ACTIONS)),
    )


def matches_lazymcp_transport(path: str) -> bool:
    return "/.well-known/" not in path and LAZYMCP_TRANSPORT.fullmatch(path) is not None


def include_discoverable_router(app: FastAPI, module: object) -> None:
    from fastapi import APIRouter

    router: Final[object] = getattr(module, "router", None)
    if not isinstance(router, APIRouter):
        raise TypeError(f"{module!r} does not expose an APIRouter named router")
    ordered_routes: Final = sorted(
        router.routes,
        key=lambda route: "oauth-protected-resource" not in getattr(route, "path", ""),
    )
    app.include_router(APIRouter(routes=ordered_routes))


def _excluding(feature: LazyFeature, prefix: str) -> Callable[[str], bool]:
    return lambda path: not path.startswith(prefix) and feature.matches(path)


def _or_lazymcp_protected_resource(feature: LazyFeature) -> Callable[[str], bool]:
    return lambda path: any(p.fullmatch(path) for p in LAZYMCP_PROTECTED_RESOURCE) or feature.matches(path)


def _index(features: tuple[LazyFeature, ...], name: str) -> int:
    index: Final = next((i for i, feature in enumerate(features) if feature.name == name), None)
    if index is None:
        raise LookupError(f"LiteLLM lazy feature {name!r} is missing; review the StaticDuo route contributions")
    return index


def _changed(
    features: tuple[LazyFeature, ...], name: str, change: Callable[[LazyFeature], LazyFeature]
) -> tuple[LazyFeature, ...]:
    index: Final = _index(features, name)
    return (*features[:index], change(features[index]), *features[index + 1 :])


def _inserted(
    features: tuple[LazyFeature, ...], anchor: str, feature: LazyFeature, *, after: bool
) -> tuple[LazyFeature, ...]:
    index: Final = _index(features, anchor) + (1 if after else 0)
    return (*features[:index], feature, *features[index:])


def contribute_lazy_features(
    feature_type: type[LazyFeature], upstream: tuple[LazyFeature, ...]
) -> tuple[LazyFeature, ...]:
    edits: Final[tuple[Callable[[tuple[LazyFeature, ...]], tuple[LazyFeature, ...]], ...]] = (
        lambda fs: _changed(fs, "tools", lambda f: replace(f, matcher=_excluding(f, "/toolset/"))),
        lambda fs: _changed(
            fs,
            "mcp_discoverable",
            lambda f: replace(f, matcher=_or_lazymcp_protected_resource(f), register_fn=include_discoverable_router),
        ),
        lambda fs: _changed(fs, "mcp_byok_oauth", lambda f: replace(f, matcher=_excluding(f, PROTECTED_RESOURCE))),
        lambda fs: _inserted(
            fs,
            "mcp_app",
            feature_type(
                name="lazymcp_routes",
                module_path="litellm.proxy.lazymcp_routes",
                path_prefixes=("/lazymcp",),
                matcher=matches_lazymcp_transport,
            ),
            after=True,
        ),
        lambda fs: _inserted(
            fs,
            "realtime",
            feature_type(
                name="live",
                module_path="litellm.proxy.realtime_endpoints.live",
                path_prefixes=LIVE_SESSION_PREFIXES,
            ),
            after=False,
        ),
        lambda fs: _changed(fs, "realtime", lambda f: replace(f, path_prefixes=(*f.path_prefixes, *LIVE_PREFIXES))),
        lambda fs: _changed(fs, "live_sessions", lambda f: replace(f, path_prefixes=WEBRTC_PREFIXES)),
        lambda fs: _inserted(
            fs,
            "vantage",
            feature_type(
                name="usage_ai",
                module_path="litellm.proxy.management_endpoints.usage_endpoints",
                path_prefixes=("/usage/ai",),
            ),
            after=True,
        ),
    )
    return reduce(lambda features, edit: edit(features), edits, upstream)
