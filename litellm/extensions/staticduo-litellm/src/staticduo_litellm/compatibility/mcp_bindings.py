from __future__ import annotations

import contextlib
import contextvars
from collections.abc import Mapping, Sequence
from typing import Protocol, TypeAlias

from fastapi import HTTPException
from mcp.server.context import ServerRequestContext
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.types import CallToolResult
from mcp.types import Tool as MCPTool
from starlette.types import Receive, Scope, Send

from litellm.proxy._types import ProxyException
from litellm.proxy.common_utils.proxy_rate_limit_error import ProxyRateLimitError
from litellm.proxy.mcp_server.contracts import OperationContext
from litellm.proxy.mcp_server.db import OAuthCredentialPayload
from litellm.proxy.mcp_server.mcp_server_manager import MCPServerManager
from staticduo_litellm.lazy.ports import AuthContext

from .mcp_types import MCPServer, UserAPIKeyAuth

HeaderMap: TypeAlias = dict[str, str]
ServerHeaders: TypeAlias = dict[str, HeaderMap]
ServerList: TypeAlias = list[MCPServer]
ToolList: TypeAlias = list[MCPTool]
Arguments: TypeAlias = dict[str, object]


class MCPOperationBindings(Protocol):
    async def _mcp_server_rate_limit_rejection(
        self, server: MCPServer, user_api_key_auth: UserAPIKeyAuth | None
    ) -> ProxyRateLimitError | None: ...


class CoreMCPBindings(Protocol):
    global_mcp_server_manager: MCPServerManager
    operations: MCPOperationBindings
    _mcp_active_toolset_id: contextvars.ContextVar[str | None]

    def _prepare_mcp_server_headers(
        self,
        server: MCPServer,
        mcp_server_auth_headers: ServerHeaders | None,
        mcp_auth_header: str | None,
        oauth2_headers: HeaderMap | None,
        raw_headers: HeaderMap | None,
        user_api_key_auth: UserAPIKeyAuth | None = None,
        scope_servers: ServerList | None = None,
    ) -> tuple[HeaderMap | str | None, HeaderMap | None]: ...

    async def _get_user_oauth_extra_headers_from_db(
        self,
        server: MCPServer,
        user_api_key_auth: UserAPIKeyAuth | None,
        prefetched_creds: Mapping[str, OAuthCredentialPayload] | None = None,
    ) -> HeaderMap | None: ...

    def filter_tools_by_allowed_tools(self, tools: ToolList, mcp_server: MCPServer) -> ToolList: ...

    async def filter_tools_by_key_team_permissions(
        self, tools: ToolList, server_id: str, user_api_key_auth: UserAPIKeyAuth | None
    ) -> ToolList: ...

    def apply_display_name_overrides(self, tools: ToolList, mcp_server: MCPServer) -> ToolList: ...

    def get_auth_context(self) -> AuthContext: ...

    async def _get_allowed_mcp_servers(
        self, user_api_key_auth: UserAPIKeyAuth | None, mcp_servers: Sequence[str] | None, client_ip: str | None = None
    ) -> ServerList: ...

    async def call_mcp_tool(
        self,
        name: str,
        arguments: Arguments,
        user_api_key_auth: UserAPIKeyAuth | None,
        mcp_auth_header: str | None,
        mcp_servers: Sequence[str],
        mcp_server_auth_headers: ServerHeaders | None,
        oauth2_headers: HeaderMap | None,
        raw_headers: HeaderMap | None,
        client_ip: str | None,
        *,
        metadata: Mapping[str, object],
    ) -> CallToolResult: ...


RequestAuth: TypeAlias = tuple[
    UserAPIKeyAuth | None, str | None, list[str] | None, ServerHeaders | None, HeaderMap | None, HeaderMap | None
]


class GatewayCoreBindings(CoreMCPBindings, Protocol):
    _SESSION_MANAGERS_INITIALIZED: bool

    async def extract_mcp_auth_context(self, scope: Scope, path: str) -> RequestAuth: ...

    def set_auth_context(
        self,
        user_api_key_auth: UserAPIKeyAuth | None,
        mcp_auth_header: str | None = None,
        mcp_servers: list[str] | None = None,  # mutable-ok: mirrors upstream server.set_auth_context
        mcp_server_auth_headers: ServerHeaders | None = None,
        oauth2_headers: HeaderMap | None = None,
        raw_headers: HeaderMap | None = None,
        client_ip: str | None = None,
    ) -> object: ...

    async def _apply_toolset_scope(self, user_api_key_auth: UserAPIKeyAuth, toolset_id: str) -> UserAPIKeyAuth: ...

    def _legacy_operation_context(
        self, ctx: ServerRequestContext, *, trace: bool
    ) -> contextlib.AbstractAsyncContextManager[OperationContext]: ...

    async def _handle_stale_mcp_session(
        self, scope: Scope, receive: Receive, send: Send, mgr: StreamableHTTPSessionManager
    ) -> bool: ...

    async def initialize_session_managers(self) -> None: ...

    def _proxy_exception_to_http_exception(self, exc: ProxyException) -> HTTPException: ...
