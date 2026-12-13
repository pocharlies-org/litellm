from __future__ import annotations

from collections.abc import Callable
from logging import Logger

from litellm._logging import verbose_logger


def invalidate_lazymcp_catalog() -> None:
    from staticduo_litellm.compatibility.mcp import invalidate_lazymcp_cache

    invalidate_lazymcp_cache()


def notify_lazymcp_toolset_changed(
    invalidate: Callable[[], None] = invalidate_lazymcp_catalog,
    logger: Logger = verbose_logger,
) -> None:
    """Evict LazyMCP catalog entries after a toolset change.

    Absorbs only ImportError and RuntimeError, at debug. Anything else reaches the caller, whose own
    handler logs the failed in-memory eviction at warning
    """
    try:
        invalidate()
    except (ImportError, RuntimeError) as lazy_exc:
        logger.debug("invalidate_toolset_cache: failed to evict LazyMCP entries: %s", lazy_exc)


def notify_lazymcp_oauth_changed(
    invalidate: Callable[[], None] = invalidate_lazymcp_catalog,
    logger: Logger = verbose_logger,
) -> None:
    """Evict LazyMCP catalog entries after a per-user MCP OAuth credential change.

    Absorbs every Exception at warning, because the credential write already succeeded and the catalog
    cache TTL remains the backstop
    """
    try:
        invalidate()
    except Exception as exc:  # noqa: BLE001 - catalog cache TTL remains the backstop
        logger.warning("Failed to invalidate LazyMCP catalog after MCP OAuth update: %s", exc)
