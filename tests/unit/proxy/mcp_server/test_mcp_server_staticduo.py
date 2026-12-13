from typing import Final
from unittest.mock import MagicMock, patch

import pytest
from mcp.types import TextContent
from staticduo_litellm.compatibility import mcp
from staticduo_litellm.lazy.schema import LAZYMCP_CACHE_TTL_SECONDS

from litellm.caching.in_memory_cache import InMemoryCache
from litellm.types.mcp import MCPAuth
from litellm.types.mcp_server.mcp_server_manager import MCPServer
from tests._support.mcp_auth_profiles import (
    BOTS_TOKEN,
    DEFAULT_CREDENTIAL,
    MINTED_PROFILE_TOKEN,
    ProfileUpstream,
    credential_label,
    install_profile_manager,
    plain_server,
    profile_manager,
    stored_caller_granted,
    tickets_server,
)


def _interactive_oauth_server() -> MCPServer:
    return tickets_server(
        overrides={
            "auth_type": MCPAuth.oauth2,
            "authentication_token": None,
            "oauth2_flow": "authorization_code",
            "authorization_url": "https://issuer.example/authorize",
            "token_url": "https://issuer.example/token",
            "client_id": "gateway-client",
            "client_secret": "gateway-secret",
        }
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("grants_database")
async def test_lazymcp_catalog_follows_the_current_profile_grant(monkeypatch: pytest.MonkeyPatch) -> None:
    from litellm.proxy import proxy_server
    from litellm.proxy.mcp_server import server as mcp_server

    upstream: Final = ProfileUpstream()
    manager: Final = profile_manager(tickets_server(), upstream)
    install_profile_manager(monkeypatch, manager)
    monkeypatch.setattr(mcp_server, "global_mcp_server_manager", manager)
    monkeypatch.setattr(proxy_server, "prisma_client", MagicMock())
    monkeypatch.setattr(mcp, "_CATALOG_CACHE", InMemoryCache(default_ttl=LAZYMCP_CACHE_TTL_SECONDS, clock=lambda: 0.0))

    async def catalog_tools(granted: str | None) -> tuple[object, ...]:
        async with manager.catalog.operation():
            catalog: Final = await mcp_server.lazymcp_gateway.service.catalog(
                stored_caller_granted(granted), None, None, None, None, None, None
            )
        return tuple(tool["name"] for server in catalog["servers"] for tool in server["tools"])

    default_tools: Final = await catalog_tools(None)
    static_tools: Final = await catalog_tools("bots")
    oauth_tools: Final = await catalog_tools("ops")
    cached_default_tools: Final = await catalog_tools(None)

    assert default_tools == cached_default_tools
    assert (default_tools, static_tools, oauth_tools) == tuple(
        (f"tickets-tool_{credential_label(f'Bearer {credential}')}",)
        for credential in (DEFAULT_CREDENTIAL, BOTS_TOKEN, MINTED_PROFILE_TOKEN)
    )
    assert upstream.authorizations("tools/list") == tuple(
        f"Bearer {credential}" for credential in (DEFAULT_CREDENTIAL, BOTS_TOKEN, MINTED_PROFILE_TOKEN)
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("grants_database")
async def test_lazymcp_discovery_keeps_the_authorized_scope_when_a_profile_is_unusable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from litellm.proxy import proxy_server
    from litellm.proxy.mcp_server import server as mcp_server

    upstream: Final = ProfileUpstream()
    manager: Final = profile_manager(tickets_server(), upstream)
    manager.config_mcp_servers = {**manager.config_mcp_servers, "plain": plain_server()}
    install_profile_manager(monkeypatch, manager)
    monkeypatch.setattr(mcp_server, "global_mcp_server_manager", manager)
    monkeypatch.setattr(proxy_server, "prisma_client", MagicMock())
    caller: Final = stored_caller_granted("ghost")

    with patch.object(
        mcp_server, "_prepare_mcp_server_headers", wraps=mcp_server._prepare_mcp_server_headers
    ) as prepare:
        async with manager.catalog.operation():
            mcp_server.set_auth_context(caller)
            discovery: Final = await mcp_server.lazymcp_gateway.service.describe({})
            qualified: Final = await mcp_server.lazymcp_gateway.service.describe({"server": "plain"})
            result: Final = await mcp_server.lazymcp_gateway.service.call(
                {"server": "plain", "tool": "tool_anonymous", "arguments": {}}
            )

        assert discovery == {
            "servers": [{"name": "plain", "description": "No description configured.", "tool_count": 1}]
        }
        assert qualified["server"] == "plain"
        assert result.content == [TextContent(type="text", text="added")]
        discovery_headers, qualified_headers, call_headers = prepare.call_args_list
        assert {server.server_id for server in discovery_headers.kwargs["scope_servers"]} == {"plain", "tickets"}
        assert tuple(server.server_id for server in qualified_headers.kwargs["scope_servers"]) == ("plain",)
        assert call_headers.kwargs["scope_servers"] is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("grants_database")
async def test_lazymcp_scoped_describe_checks_oauth_for_the_selected_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    from litellm.proxy import proxy_server
    from litellm.proxy.mcp_server import server as mcp_server

    upstream: Final = ProfileUpstream()
    manager: Final = profile_manager(_interactive_oauth_server(), upstream)
    install_profile_manager(monkeypatch, manager)
    monkeypatch.setattr(mcp_server, "global_mcp_server_manager", manager)
    monkeypatch.setattr(proxy_server, "prisma_client", MagicMock())

    async with manager.catalog.operation():
        mcp_server.set_auth_context(stored_caller_granted(None))
        needs_sign_in: Final = await mcp_server.lazymcp_gateway.service.describe({"server": "tickets"})
        mcp_server.set_auth_context(stored_caller_granted("bots"))
        static_profile: Final = await mcp_server.lazymcp_gateway.service.describe({"server": "tickets"})

    assert needs_sign_in["auth_status"] == "auth_required"
    assert tuple(tool["name"] for tool in static_profile["tools"]) == (
        f"tickets-tool_{credential_label(f'Bearer {BOTS_TOKEN}')}",
    )
    assert upstream.authorizations("tools/list") == (f"Bearer {BOTS_TOKEN}",)
