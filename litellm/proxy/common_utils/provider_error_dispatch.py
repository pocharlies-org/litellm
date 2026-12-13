from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from fastapi.responses import StreamingResponse

    from litellm.proxy._types import ProxyException


@runtime_checkable
class TranslatesToProxyException(Protocol):
    def to_proxy_exception(self, message: str, headers: Mapping[str, object]) -> ProxyException: ...


@runtime_checkable
class HasResponsesSseFrame(Protocol):
    def responses_sse_frame(self) -> str: ...


@runtime_checkable
class StreamsResponsesSseError(Protocol):
    def responses_sse_response(self) -> StreamingResponse: ...
