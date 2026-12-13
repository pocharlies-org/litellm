"""LiteLLM dependencies for the private pricing policies."""

import json
from collections.abc import Mapping
from typing import TYPE_CHECKING, Final

from pydantic import BaseModel, JsonValue, TypeAdapter

from staticduo_litellm.pricing import memory_luna
from staticduo_litellm.pricing.catalog import apply_catalog_overlay
from staticduo_litellm.pricing.memory_luna import MEMORY_LUNA_MODEL, MemoryLunaReference

if TYPE_CHECKING:
    from litellm.router import Router


def memory_luna_reference(router: "Router | None") -> MemoryLunaReference:
    import litellm

    return memory_luna.memory_luna_reference(
        router, TypeAdapter(Mapping[str, object]).validate_python(getattr(litellm, "model_cost"))
    )


def _catalog_entry(name: str, row: Mapping[str, object]) -> Mapping[str, object]:
    from litellm.litellm_core_utils.model_cost_table import AliasedCostEntry

    if isinstance(row, AliasedCostEntry) and name != row.names[0]:
        return {"alias_of": row.names[0]}
    return row


def overlay_installed_rows(
    rows: dict[str, dict[str, object]],  # mutable-ok: native live model_cost
) -> dict[str, dict[str, object]]:  # mutable-ok: live model_cost
    from litellm.rust_bridge._rust import ModelCostMap, RustRejected

    document: Final = {name: _catalog_entry(name, row) for name, row in rows.items()}
    overlaid: Final = apply_catalog_overlay(document)
    installed: Final = ModelCostMap.finalize(json.dumps(overlaid, separators=(",", ":")).encode())
    return rows if isinstance(installed, RustRejected) else installed.rows


def memory_luna_response(result: object, custom_llm_provider: str | None) -> BaseModel | Mapping[str, JsonValue]:
    from litellm.cost_calculator import get_usage_object

    return memory_luna.memory_luna_response(result, custom_llm_provider, get_usage_object)


__all__ = [
    "MEMORY_LUNA_MODEL",
    "MemoryLunaReference",
    "apply_catalog_overlay",
    "memory_luna_reference",
    "memory_luna_response",
    "overlay_installed_rows",
]
