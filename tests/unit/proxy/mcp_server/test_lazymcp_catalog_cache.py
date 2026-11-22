from types import ModuleType
from typing import Final

import pytest

from litellm.caching.in_memory_cache import InMemoryCache
from litellm.proxy import proxy_server
from litellm.proxy.common_utils.user_api_key_cache import UserApiKeyCache
from litellm.redis.stores.auth_cache import AuthObject
from staticduo_litellm.compatibility import mcp
from staticduo_litellm.lazy.schema import LAZYMCP_CACHE_TTL_SECONDS


@pytest.mark.asyncio
async def test_lazymcp_catalog_cache_keeps_scopes_and_invalidates_independently(monkeypatch: pytest.MonkeyPatch) -> None:
    cache: Final = InMemoryCache(default_ttl=LAZYMCP_CACHE_TTL_SECONDS, clock=lambda: 0.0)
    monkeypatch.setattr(mcp, "_CATALOG_CACHE", cache)
    auth_cache: Final = UserApiKeyCache()
    auth_key: Final = AuthObject.user("user")
    auth_cache.set_cache(auth_key, {"user_id": "user"})
    monkeypatch.setattr(proxy_server, "user_api_key_cache", auth_cache)
    writer: Final = mcp.CoreMCPAdapter(ModuleType("writer"))
    reader: Final = mcp.CoreMCPAdapter(ModuleType("reader"))
    first: Final = "lazymcp:catalog:snapshot:first:allowed"
    second: Final = "lazymcp:catalog:snapshot:second:allowed"

    await writer.cache_set(first, {"servers": [{"name": "first"}]})
    await writer.cache_set(second, {"servers": [{"name": "second"}]})

    assert await reader.cache_get(first) == {"servers": [{"name": "first"}]}
    assert await reader.cache_get(second) == {"servers": [{"name": "second"}]}
    mcp.invalidate_lazymcp_cache()
    assert await reader.cache_get(first) is None
    assert await reader.cache_get(second) is None
    assert auth_cache.get_cache(auth_key) == {"user_id": "user"}
