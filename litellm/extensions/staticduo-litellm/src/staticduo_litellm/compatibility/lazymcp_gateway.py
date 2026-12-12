"""The LazyMCP gateway: an MCP server with three discovery tools, mounted under ``/lazymcp`` on the core MCP app."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, cast  # noqa: TID251  # typed core ABI adapter boundary

from fastapi import HTTPException
from mcp.server import Server
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.context import ServerRequestContext
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.types import CallToolRequestParams, CallToolResult, ListToolsResult, PaginatedRequestParams, TextContent
from starlette.requests import Request as StarletteRequest
from starlette.responses import JSONResponse, Response
from starlette.status import HTTP_500_INTERNAL_SERVER_ERROR
from starlette.types import Receive, Scope, Send

from litellm._logging import verbose_logger
from litellm.proxy._types import ProxyException
from litellm.proxy.auth.ip_address_utils import IPAddressUtils
from litellm.proxy.mcp_server import operations
from litellm.proxy.mcp_server.auth.litellm_auth_handler import MCPAuthenticatedUser
from litellm.proxy.mcp_server.auth.user_api_key_auth_mcp import MCPRequestHandler
from litellm.proxy.mcp_server.catalog import catalog_operation
from litellm.proxy.mcp_server.utils import LITELLM_MCP_SERVER_NAME, LITELLM_MCP_SERVER_VERSION
from staticduo_litellm.lazy import schema as lazy_schema
from staticduo_litellm.lazy import transport as lazy_transport
from staticduo_litellm.lazy.context import active_lazymcp_scope_name, active_toolset_name
from staticduo_litellm.lazy.engine import LazyMCPService

from .mcp import CoreMCPAdapter, GatewayPorts
from .mcp_bindings import GatewayCoreBindings
from .mcp_types import UserAPIKeyAuth

_UNKNOWN_TOOL: Final = json.dumps({"error": "Unknown LazyMCP tool."})


def _lazymcp_path(path: str) -> str:
    if path.startswith("/lazymcp/"):
        return "/mcp/" + path.removeprefix("/lazymcp/")
    if path.startswith("/lazymcp"):
        return "/mcp" + path.removeprefix("/lazymcp")
    return path


@dataclass(frozen=True, slots=True)
class _ToolsetId:
    value: str
    from_scope: bool


class LazyMCPGateway:
    def __init__(self, core_module: str) -> None:
        core: Final = sys.modules[core_module]
        self.core: Final = cast(GatewayCoreBindings, core)  # cast-ok: canonical core ABI adapter
        self.adapter: Final = CoreMCPAdapter(core)
        self.service: Final = LazyMCPService(GatewayPorts(core, self.adapter, lambda: self.service))
        self.server: Final = Server(name=f"{LITELLM_MCP_SERVER_NAME}-lazymcp", version=LITELLM_MCP_SERVER_VERSION)
        self.session_manager: Final = StreamableHTTPSessionManager(
            app=self.server, event_store=None, json_response=False, stateless=True
        )
        self._lifecycle: Final = contextlib.AsyncExitStack()
        self.server.add_request_handler("tools/list", PaginatedRequestParams, self._list_tools)
        self.server.add_request_handler(
            "tools/call",
            CallToolRequestParams,
            catalog_operation(lambda: operations.global_mcp_server_manager)(self._call_tool),
        )

    async def start(self) -> None:
        await self._lifecycle.enter_async_context(self.session_manager.run())

    async def stop(self) -> None:
        await self._lifecycle.aclose()

    @staticmethod
    async def _list_tools(ctx: ServerRequestContext, params: PaginatedRequestParams) -> ListToolsResult:
        return ListToolsResult(tools=lazy_schema.gateway_tools())

    async def _call_tool(self, ctx: ServerRequestContext, params: CallToolRequestParams) -> CallToolResult:
        arguments: Final = params.arguments or {}
        async with self.core._legacy_operation_context(ctx, trace=True) as context:  # pyright: ignore[reportPrivateUsage]  # versioned adapter delegates canonical core operations
            with contextlib.ExitStack() as cleanup:
                cleanup.callback(
                    operations._mcp_server_admission_memo.reset,  # pyright: ignore[reportPrivateUsage]  # per-call admission memo owned by core operations
                    operations._mcp_server_admission_memo.set({}),  # pyright: ignore[reportPrivateUsage]  # per-call admission memo owned by core operations
                )
                fresh_auth: Final = await MCPRequestHandler.refresh_catalog_authority(context.user_api_key_auth)
                legacy_auth: Final = context.legacy_auth()
                cleanup.callback(
                    auth_context_var.reset,
                    auth_context_var.set(
                        MCPAuthenticatedUser(
                            user_api_key_auth=fresh_auth,
                            mcp_auth_header=legacy_auth[1],
                            mcp_servers=legacy_auth[2],
                            mcp_server_auth_headers=legacy_auth[3],
                            oauth2_headers=legacy_auth[4],
                            raw_headers=legacy_auth[5],
                            client_ip=legacy_auth[6],
                        )
                    ),
                )
                try:
                    return await self._dispatch(params.name, arguments)
                except Exception as e:  # noqa: BLE001  # boundary failure is converted to a safe MCP outcome
                    verbose_logger.exception("LazyMCP tool call failed: %s", e)
                    return CallToolResult(
                        content=[  # mutable-ok: MCP result content is a list
                            TextContent(
                                text=json.dumps({"error": "Upstream MCP tool call failed.", "details": str(e)}),
                                type="text",
                            )
                        ],
                        is_error=True,
                    )

    async def _dispatch(self, name: str, arguments: Mapping[str, object]) -> CallToolResult:
        if name == "mcp_describe":
            return lazy_schema.text_result(await self.service.describe(dict(arguments)))
        if name == "mcp_status":
            return lazy_schema.text_result(await self.service.status())
        if name == "mcp_call":
            return await self.service.call(dict(arguments))
        return CallToolResult(
            content=[TextContent(text=_UNKNOWN_TOOL, type="text")], is_error=True
        )  # mutable-ok: MCP result content is a list

    async def prepare_request_context(self, scope: Scope, path: str) -> None:
        (
            user_api_key_auth,
            mcp_auth_header,
            mcp_servers,
            mcp_server_auth_headers,
            oauth2_headers,
            raw_headers,
        ) = await self.core.extract_mcp_auth_context(scope, path)
        client_ip: Final = IPAddressUtils.get_mcp_client_ip(StarletteRequest(scope))
        scope["headers"] = [  # rebind-ok: ASGI scope headers are replaced in place for the downstream app
            (k, v) for k, v in scope.get("headers", []) if k.lower() != b"x-mcp-toolset-id"
        ]
        toolset_id: Final = await self._active_toolset_id(client_ip, user_api_key_auth)
        scoped_servers: Final = None if toolset_id is not None and toolset_id.from_scope else mcp_servers
        scoped_auth: Final = (
            await self.core._apply_toolset_scope(user_api_key_auth, toolset_id.value)  # pyright: ignore[reportPrivateUsage]  # versioned adapter delegates canonical core operations
            if toolset_id is not None and user_api_key_auth is not None
            else user_api_key_auth
        )
        _ = self.core.set_auth_context(
            user_api_key_auth=scoped_auth,
            mcp_auth_header=mcp_auth_header,
            mcp_servers=scoped_servers,
            mcp_server_auth_headers=mcp_server_auth_headers,
            oauth2_headers=oauth2_headers,
            raw_headers=raw_headers,
            client_ip=client_ip,
        )

    async def _active_toolset_id(self, client_ip: str | None, auth: UserAPIKeyAuth | None) -> _ToolsetId | None:
        toolset_id: Final = self.core._mcp_active_toolset_id.get()  # pyright: ignore[reportPrivateUsage]  # versioned adapter delegates canonical core operations
        toolset_name: Final = active_toolset_name.get()
        scope_name: Final = active_lazymcp_scope_name.get()
        if scope_name and (toolset_name or toolset_id):
            raise RuntimeError("LazyMCP request cannot bind both scoped and toolset contexts")
        if toolset_name and toolset_id:
            raise RuntimeError("Explicit toolset request cannot bind both name and ID contexts")
        from litellm.proxy import proxy_server

        manager: Final = self.core.global_mcp_server_manager
        if scope_name and manager.get_mcp_server_by_name(scope_name, client_ip=client_ip) is None:
            scoped_toolset: Final = (
                await manager.get_toolset_by_name_cached(proxy_server.prisma_client, scope_name)
                if proxy_server.prisma_client is not None
                else None
            )
            if scoped_toolset is not None:
                return _ToolsetId(scoped_toolset.toolset_id, from_scope=True)
            if not await proxy_server._is_mcp_access_group_cached(scope_name):  # pyright: ignore[reportPrivateUsage]  # proxy-owned access group cache
                raise HTTPException(
                    status_code=404, detail=f"MCP server, toolset, or access group '{scope_name}' not found"
                )
        if toolset_name:
            if proxy_server.prisma_client is None:
                raise HTTPException(status_code=503, detail="Database not available")
            toolset: Final = await manager.get_toolset_by_name_cached(proxy_server.prisma_client, toolset_name)
            if toolset is None:
                raise HTTPException(status_code=404, detail=f"Toolset '{toolset_name}' not found")
            if auth is None:
                raise HTTPException(status_code=403, detail="Toolset access requires an authenticated principal")
            return _ToolsetId(toolset.toolset_id, from_scope=False)
        return _ToolsetId(toolset_id, from_scope=False) if toolset_id else None

    async def handle_streamable_http(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            rewritten_path: Final = _lazymcp_path(scope.get("path", ""))
            scope["path"] = rewritten_path  # rebind-ok: ASGI scope path is rewritten for the MCP session manager
            await self.prepare_request_context(scope, rewritten_path)
            if lazy_transport.is_compatibility_request(scope):
                await Response(status_code=204)(scope, receive, send)
                return
            lazy_transport.combine_accept_headers(scope)
            if not self.core._SESSION_MANAGERS_INITIALIZED:  # pyright: ignore[reportPrivateUsage]  # core lifecycle flag
                await self.core.initialize_session_managers()
                await asyncio.sleep(0.1)
            if await self.core._handle_stale_mcp_session(scope, receive, send, self.session_manager):  # pyright: ignore[reportPrivateUsage]  # versioned adapter delegates canonical core operations
                return
            await self.session_manager.handle_request(scope, receive, send)
        except HTTPException:
            raise
        except ProxyException as e:
            raise self.core._proxy_exception_to_http_exception(e)  # pyright: ignore[reportPrivateUsage]  # versioned adapter delegates canonical core operations
        except Exception as e:  # noqa: BLE001  # boundary failure is converted to a safe MCP outcome
            verbose_logger.exception("Error handling LazyMCP request: %s", e)
            try:
                await JSONResponse(
                    status_code=HTTP_500_INTERNAL_SERVER_ERROR,
                    content={"error": "LazyMCP request failed", "details": "Internal server error"},
                )(scope, receive, send)
            except Exception as response_error:  # noqa: BLE001  # boundary failure is converted to a safe MCP outcome
                verbose_logger.exception("Failed to send LazyMCP error response: %s", response_error)
                raise e from response_error
