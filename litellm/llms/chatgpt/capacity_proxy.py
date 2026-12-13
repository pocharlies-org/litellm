from collections.abc import AsyncGenerator

from fastapi.responses import StreamingResponse

from litellm.proxy.common_request_processing import (
    _sse_stream_headers,  # pyright: ignore[reportPrivateUsage]  # the hub's keepalive SSE headers for a prebuilt error stream
)
from litellm.proxy.common_utils.openai_error_payload import OverloadedProxyException
from litellm.proxy.common_utils.responses_stream_errors import ResponsesStreamErrorState


class CodexCapacityProxyException(OverloadedProxyException):
    def responses_sse_frame(self) -> str:
        return ResponsesStreamErrorState().format_error(
            {"type": self.type, "code": "server_is_overloaded", "message": self.message}
        )

    def responses_sse_response(self) -> StreamingResponse:
        async def body() -> AsyncGenerator[str, None]:
            yield self.responses_sse_frame()

        return StreamingResponse(body(), media_type="text/event-stream", headers=_sse_stream_headers(self.headers))
