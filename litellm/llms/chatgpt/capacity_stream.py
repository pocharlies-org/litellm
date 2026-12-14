from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Final

import httpx
from openai._streaming import ServerSentEvent

from litellm._logging import verbose_logger
from litellm.exceptions import MidStreamFallbackError
from litellm.llms.chatgpt.capacity_retry import CodexCapacityError, CodexCapacityRetry, codex_capacity_event
from litellm.responses.streaming_iterator import (
    ManagedResponsesWebSocketHandler,
    ResponsesAPIStreamingIterator,
    ResponsesWsTurnAdmission,
    _provider_error_fields,
)
from litellm.types.llms.openai import ResponsesAPIStreamingResponse

if TYPE_CHECKING:
    from litellm.litellm_core_utils.litellm_logging import Logging as LiteLLMLoggingObj
    from litellm.llms.base_llm.responses.transformation import BaseResponsesAPIConfig


class CodexCapacityResponsesStream(ResponsesAPIStreamingIterator):
    def __init__(
        self,
        response: httpx.Response,
        model: str,
        responses_api_provider_config: BaseResponsesAPIConfig,
        logging_obj: LiteLLMLoggingObj,
        decoded_events: AsyncIterator[ServerSentEvent] | None,
        litellm_metadata: dict[str, object] | None = None,  # mutable-ok: mirrors the upstream iterator signature
        custom_llm_provider: str | None = None,
        request_data: dict[str, object] | None = None,  # mutable-ok: mirrors the upstream iterator signature
        call_type: str | None = None,
    ) -> None:
        super().__init__(
            response,
            model,
            responses_api_provider_config,
            logging_obj,
            litellm_metadata,
            custom_llm_provider,
            request_data,
            call_type,
        )
        if decoded_events is not None:
            self.stream_iterator = decoded_events

    def _map_error_event_exception(self, error_obj: object) -> Exception:
        error: Final = codex_capacity_event(
            {"type": "error", "error": _provider_error_fields(error_obj)}, self.model or "", self.response.headers
        )
        if error is None:
            return super()._map_error_event_exception(error_obj)
        policy: Final = CodexCapacityRetry.configured()
        return error if policy is None else error.for_client_retry(policy.initial_seconds)

    def _maybe_raise_for_error_event(self, result: object) -> None:
        try:
            super()._maybe_raise_for_error_event(result)
        except MidStreamFallbackError as fallback:
            if isinstance(fallback.original_exception, CodexCapacityError):
                raise fallback.original_exception from None
            raise

    async def __anext__(self) -> ResponsesAPIStreamingResponse:
        try:
            return await super().__anext__()
        except CodexCapacityError:
            await self._close_after_cut()
            raise


class CodexCapacityResponsesWebSocketHandler(ManagedResponsesWebSocketHandler):
    async def run(self) -> Exception | None:
        if self._connection_provider != "chatgpt" or CodexCapacityRetry.configured() is None:
            return await super().run()
        try:
            await self._run_with_disconnect_monitor()
        except Exception as exc:  # noqa: BLE001  # same last-resort answer as the base run loop
            verbose_logger.exception("ManagedResponsesWS: unexpected error: %s", exc)
            await self._send_error(500, f"Internal server error: {exc}")
        return self._failure

    async def _run_with_disconnect_monitor(self) -> None:
        async def receive() -> str | None:
            try:
                return await self.websocket.receive_text()
            except Exception as exc:  # noqa: BLE001  # the WebSocket adapter exposes transport-specific disconnect errors
                verbose_logger.debug("ManagedResponsesWS: client disconnected: %s", exc)
                return None

        async def process_turn(message: str, admission: ResponsesWsTurnAdmission | None) -> str | None:
            next_frame: Final = asyncio.create_task(receive())
            turn: Final = asyncio.create_task(self._process_response_create(message, admission))
            try:
                done, _ = await asyncio.wait((turn, next_frame), return_when=asyncio.FIRST_COMPLETED)
                if next_frame in done and next_frame.result() is None:
                    return None
                await turn
                return await next_frame
            finally:
                for task in (turn, next_frame):
                    if not task.done():
                        task.cancel()
                _ = await asyncio.gather(turn, next_frame, return_exceptions=True)

        first: Final = self.first_message
        initial: Final = await receive() if first is None else await process_turn(first, None)
        message = initial  # rebind-ok: next WebSocket frame
        while message is not None:
            message = await process_turn(message, self.turn_admission)
