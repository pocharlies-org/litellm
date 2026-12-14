from typing import Final

from fastapi import APIRouter, HTTPException, Request
from starlette.responses import Response
from staticduo_litellm.lazy.context import active_lazymcp_scope_name, active_toolset_name

from litellm._logging import verbose_proxy_logger
from litellm.proxy.route_metadata import RouteCategory, route_category

router: Final = APIRouter()
_METHODS: Final = ["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"]  # mutable-ok: FastAPI requires a list


async def _forward_lazymcp(request: Request, internal_path: str) -> Response:
    from litellm.proxy import proxy_server
    from litellm.proxy.mcp_server.server import lazymcp_gateway

    scope: Final = {  # mutable-ok: ASGI handlers require a mutable scope mapping
        **request.scope,
        "_original_path": request.scope.get("path", ""),
        "path": internal_path,
    }
    return await proxy_server._stream_mcp_asgi_response(lazymcp_gateway.handle_streamable_http, scope, request.receive)


@router.api_route("/lazymcp/", methods=_METHODS, openapi_extra=route_category(RouteCategory.INFERENCE))
@router.api_route("/lazymcp", methods=_METHODS, openapi_extra=route_category(RouteCategory.INFERENCE))
async def root_lazymcp_route(request: Request) -> Response:
    try:
        return await _forward_lazymcp(request, "/lazymcp")
    except HTTPException:
        raise
    except Exception as exc:
        verbose_proxy_logger.exception("Error handling root LazyMCP route: %s", exc)
        raise HTTPException(status_code=500, detail="Internal server error") from exc


@router.api_route("/lazymcp/{scope_name}/", methods=_METHODS, openapi_extra=route_category(RouteCategory.INFERENCE))
@router.api_route("/lazymcp/{scope_name}", methods=_METHODS, openapi_extra=route_category(RouteCategory.INFERENCE))
async def scoped_lazymcp_route(scope_name: str, request: Request) -> Response:
    token: Final = active_lazymcp_scope_name.set(scope_name)
    try:
        return await _forward_lazymcp(request, f"/lazymcp/{scope_name}")
    except HTTPException:
        raise
    except Exception as exc:
        verbose_proxy_logger.exception("Error handling scoped LazyMCP route for %s: %s", scope_name, exc)
        raise HTTPException(status_code=500, detail="Internal server error") from exc
    finally:
        active_lazymcp_scope_name.reset(token)


@router.api_route(
    "/toolset/{toolset_name}/lazymcp/", methods=_METHODS, openapi_extra=route_category(RouteCategory.INFERENCE)
)
@router.api_route(
    "/toolset/{toolset_name}/lazymcp", methods=_METHODS, openapi_extra=route_category(RouteCategory.INFERENCE)
)
async def toolset_lazymcp_route(toolset_name: str, request: Request) -> Response:
    token: Final = active_toolset_name.set(toolset_name)
    try:
        return await _forward_lazymcp(request, "/lazymcp")
    except HTTPException:
        raise
    except Exception as exc:
        verbose_proxy_logger.exception("Error handling toolset LazyMCP route for %s: %s", toolset_name, exc)
        raise HTTPException(status_code=500, detail="Internal server error") from exc
    finally:
        active_toolset_name.reset(token)
