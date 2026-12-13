import contextvars
import sys
import types
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Final
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from starlette.routing import Mount
from staticduo_litellm.compatibility.lazymcp_gateway import LazyMCPGateway
from staticduo_litellm.lazy.context import active_lazymcp_scope_name, active_toolset_name

from litellm.proxy import proxy_server
from litellm.proxy._types import UserAPIKeyAuth

CALLER: Final = UserAPIKeyAuth(api_key="sk-caller", user_id="caller")
PATH_SERVERS: Final = ["tickets"]  # mutable-ok: the core auth context carries a list


@dataclass(frozen=True, slots=True)
class _Toolset:
    toolset_id: str


@dataclass(slots=True)
class _Core:
    servers: frozenset[str] = frozenset()
    toolsets: Mapping[str, str] = field(default_factory=dict)
    caller: UserAPIKeyAuth | None = field(default_factory=lambda: CALLER)
    auth_context: dict[str, object] = field(default_factory=dict)  # mutable-ok: records the last call
    scoped_to: list[str] = field(default_factory=list)  # mutable-ok: records each call

    async def extract_mcp_auth_context(self, scope: object, path: str) -> tuple[object, ...]:
        return (self.caller, None, list(PATH_SERVERS), None, None, None)

    def get_mcp_server_by_name(self, name: str, client_ip: str | None = None) -> object | None:
        return object() if name in self.servers else None

    async def get_toolset_by_name_cached(self, prisma_client: object, name: str) -> _Toolset | None:
        toolset_id: Final = self.toolsets.get(name)
        return None if toolset_id is None else _Toolset(toolset_id)

    async def apply_toolset_scope(self, auth: UserAPIKeyAuth, toolset_id: str) -> UserAPIKeyAuth:
        self.scoped_to.append(toolset_id)
        return auth.model_copy(update={"mcp_toolset_id": toolset_id})

    def set_auth_context(self, **kwargs: object) -> None:
        self.auth_context.clear()
        self.auth_context.update(kwargs)


@pytest.fixture
def core(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Core]:
    fake: Final = _Core()
    module: Final = types.ModuleType("staticduo_test_lazymcp_core")
    module.extract_mcp_auth_context = fake.extract_mcp_auth_context  # pyright: ignore[reportAttributeAccessIssue]  # fake core module
    module.global_mcp_server_manager = fake  # pyright: ignore[reportAttributeAccessIssue]  # fake core module
    module._apply_toolset_scope = fake.apply_toolset_scope  # pyright: ignore[reportAttributeAccessIssue]  # fake core module
    module.set_auth_context = fake.set_auth_context  # pyright: ignore[reportAttributeAccessIssue]  # fake core module
    module._mcp_active_toolset_id = contextvars.ContextVar("toolset_id", default=None)  # pyright: ignore[reportAttributeAccessIssue]  # fake core module
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(proxy_server, "prisma_client", MagicMock())

    async def no_access_group(name: str) -> bool:
        return False

    monkeypatch.setattr(proxy_server, "_is_mcp_access_group_cached", no_access_group)
    yield fake


def _scope() -> dict[str, object]:  # mutable-ok: ASGI scope
    return {
        "type": "http",
        "path": "/mcp",
        "headers": [(b"x-mcp-toolset-id", b"forged"), (b"accept", b"application/json")],
        "client": ("127.0.0.1", 4000),
    }


async def _prepare(core: _Core, *, toolset_name: str | None = None, scope_name: str | None = None) -> None:
    gateway: Final = LazyMCPGateway("staticduo_test_lazymcp_core")
    toolset_token: Final = active_toolset_name.set(toolset_name)
    scope_token: Final = active_lazymcp_scope_name.set(scope_name)
    try:
        await gateway.prepare_request_context(_scope(), "/mcp")
    finally:
        active_lazymcp_scope_name.reset(scope_token)
        active_toolset_name.reset(toolset_token)


@pytest.mark.asyncio
async def test_named_toolset_scopes_the_caller_and_keeps_the_path_servers(core: _Core) -> None:
    core.toolsets = {"tools-a": "ts-1"}

    await _prepare(core, toolset_name="tools-a")

    assert core.scoped_to == ["ts-1"]
    assert core.auth_context["mcp_servers"] == PATH_SERVERS
    assert core.auth_context["user_api_key_auth"] == CALLER.model_copy(update={"mcp_toolset_id": "ts-1"})


@pytest.mark.asyncio
async def test_scope_naming_a_toolset_replaces_the_path_servers(core: _Core) -> None:
    core.toolsets = {"team-a": "ts-team"}

    await _prepare(core, scope_name="team-a")

    assert core.scoped_to == ["ts-team"]
    assert core.auth_context["mcp_servers"] is None


@pytest.mark.asyncio
async def test_scope_naming_a_server_leaves_the_caller_unscoped(core: _Core) -> None:
    core.servers = frozenset({"team-a"})
    core.toolsets = {"team-a": "ts-team"}

    await _prepare(core, scope_name="team-a")

    assert core.scoped_to == []
    assert core.auth_context["user_api_key_auth"] == CALLER
    assert core.auth_context["mcp_servers"] == PATH_SERVERS


@pytest.mark.asyncio
async def test_forged_toolset_header_is_dropped_before_the_mcp_app(core: _Core) -> None:
    gateway: Final = LazyMCPGateway("staticduo_test_lazymcp_core")
    scope: Final = _scope()

    await gateway.prepare_request_context(scope, "/mcp")

    assert scope["headers"] == [(b"accept", b"application/json")]
    assert core.scoped_to == []


@pytest.mark.asyncio
async def test_unknown_scope_is_not_found(core: _Core) -> None:
    with pytest.raises(HTTPException) as raised:
        await _prepare(core, scope_name="ghost")

    assert (raised.value.status_code, raised.value.detail) == (
        404,
        "MCP server, toolset, or access group 'ghost' not found",
    )
    assert core.auth_context == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("toolsets", "caller", "prisma", "status", "detail"),
    [
        ({}, CALLER, True, 404, "Toolset 'tools-a' not found"),
        ({"tools-a": "ts-1"}, None, True, 403, "Toolset access requires an authenticated principal"),
        ({"tools-a": "ts-1"}, CALLER, False, 503, "Database not available"),
    ],
)
async def test_named_toolset_failures(
    core: _Core,
    monkeypatch: pytest.MonkeyPatch,
    toolsets: Mapping[str, str],
    caller: UserAPIKeyAuth | None,
    prisma: bool,
    status: int,
    detail: str,
) -> None:
    core.toolsets = toolsets
    core.caller = caller
    if not prisma:
        monkeypatch.setattr(proxy_server, "prisma_client", None)

    with pytest.raises(HTTPException) as raised:
        await _prepare(core, toolset_name="tools-a")

    assert (raised.value.status_code, raised.value.detail) == (status, detail)
    assert core.scoped_to == []


@pytest.mark.asyncio
async def test_scope_and_toolset_contexts_cannot_combine(core: _Core) -> None:
    with pytest.raises(RuntimeError, match="cannot bind both scoped and toolset contexts"):
        await _prepare(core, toolset_name="tools-a", scope_name="team-a")


def test_core_mcp_app_mounts_the_gateway_under_lazymcp() -> None:
    from litellm.proxy.mcp_server import server

    mounts: Final = {route.path: route.app for route in server.app.routes if isinstance(route, Mount)}

    assert mounts["/lazymcp"] == server.lazymcp_gateway.handle_streamable_http
    assert mounts["/lazymcp/{mcp_server_name}"] == server.lazymcp_gateway.handle_streamable_http
    assert mounts["/mcp"] == server.handle_streamable_http_mcp


@pytest.mark.asyncio
async def test_session_lifecycle_starts_and_stops_the_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    from litellm.proxy.mcp_server import server

    events: Final[list[str]] = []  # mutable-ok: records lifecycle order

    class _Gateway:
        async def start(self) -> None:
            events.append("start")

        async def stop(self) -> None:
            events.append("stop")

    upstream_cm: Final = AsyncMock()
    monkeypatch.setattr(server, "lazymcp_gateway", _Gateway())
    monkeypatch.setattr(server, "_SESSION_MANAGERS_INITIALIZED", False)
    monkeypatch.setattr(server, "_session_manager_cm", None)
    monkeypatch.setattr(server, "_session_manager_stateful_cm", None)
    monkeypatch.setattr(server, "_stateful_auth_context_cleanup_task", None)
    monkeypatch.setattr(server.session_manager_stateless, "run", lambda: upstream_cm)
    monkeypatch.setattr(server.session_manager_stateful, "run", lambda: upstream_cm)
    monkeypatch.setattr(server.operations.global_mcp_server_manager, "close_all_upstream_sessions", AsyncMock())

    await server.initialize_session_managers()
    started: Final = tuple(events)
    await server.shutdown_session_managers()

    assert started == ("start",)
    assert tuple(events) == ("start", "stop")
    assert server._SESSION_MANAGERS_INITIALIZED is False
