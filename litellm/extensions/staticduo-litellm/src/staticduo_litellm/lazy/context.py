import contextvars
from typing import Final

active_toolset_name: Final[contextvars.ContextVar[str | None]] = contextvars.ContextVar(
    "_mcp_active_toolset_name", default=None
)
active_lazymcp_scope_name: Final[contextvars.ContextVar[str | None]] = contextvars.ContextVar(
    "_mcp_active_lazymcp_scope_name", default=None
)
