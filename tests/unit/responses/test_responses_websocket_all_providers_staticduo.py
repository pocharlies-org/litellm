import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from functools import partial
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, TypeAlias

import pytest

if TYPE_CHECKING:
    from litellm.proxy._types import UserAPIKeyAuth


class _ClientSocket:
    """A client socket that, like Starlette's, stops receiving once the server closes it."""

    def __init__(self, *frames: str) -> None:
        self._frames: Final = iter(frames)
        self.sent: Final[list[dict[str, object]]] = []  # mutable-ok: recorder of the frames the server sent
        self.close_code: int | None = None

    async def send_text(self, data: str) -> None:
        self.sent.append(json.loads(data))

    async def receive_text(self) -> str:
        frame: Final = next(self._frames, None)
        if self.close_code is not None or frame is None:
            raise RuntimeError("WebSocket is not connected")
        return frame

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.close_code = code


_OUTPUT_TOKENS_PER_TURN: Final = 2


def _turn_completed(
    input_tokens: int = 5,
    output_tokens: int = _OUTPUT_TOKENS_PER_TURN,
    instructions: str | None = None,
    cached_tokens: int | None = None,
) -> str:
    return json.dumps(
        {
            "type": "response.completed",
            "response": {
                "id": "resp_turn",
                "status": "completed",
                "output": [],
                "usage": {
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "total_tokens": input_tokens + output_tokens,
                    **({} if cached_tokens is None else {"input_tokens_details": {"cached_tokens": cached_tokens}}),
                },
                **({} if instructions is None else {"instructions": instructions}),
            },
        }
    )


_FIVE_HUNDRED_TOKEN_FRAME: Final = {"type": "response.create", "input": "x" * 1600, "max_output_tokens": 100}


_SERVED_TURN_USAGE: Final = (300, 200)


_TPM_KEY: Final = "hashed-tpm-limited-key"


_TPM_TEAM: Final = "tpm-limited-team"


_SERVED_TURN: Final = partial(_turn_completed, *_SERVED_TURN_USAGE)


async def _the_served_turn(_call: Mapping[str, object], served_turn: Callable[[], str]) -> AsyncIterator[object]:
    yield json.loads(served_turn())


async def _relay_managed(
    websocket: _ClientSocket,
    first_message: str,
    user_api_key_dict: "UserAPIKeyAuth",
    served_turn: Callable[[], str],
    deployment_params: Mapping[str, object] = MappingProxyType({}),
    answer: Callable[[Mapping[str, object], Callable[[], str]], AsyncIterator[object]] = _the_served_turn,
) -> int:
    from unittest.mock import patch

    from litellm.litellm_core_utils.litellm_logging import Logging
    from litellm.llms.custom_httpx.llm_http_handler import BaseLLMHTTPHandler

    provider_calls: Final[list[object]] = []  # mutable-ok: recorder of provider calls

    async def provider_answering(
        *args: object,
        **kwargs: object,  # kwargs-ok: stands in for litellm.aresponses
    ) -> AsyncIterator[object]:
        provider_calls.append(kwargs.get("input"))
        return answer(kwargs, served_turn)

    with patch("litellm.aresponses", provider_answering):
        await BaseLLMHTTPHandler().async_responses_websocket(
            model="anthropic/claude-sonnet-4-5",
            websocket=websocket,
            logging_obj=Logging(
                model="anthropic/claude-sonnet-4-5",
                messages=[],
                stream=True,
                call_type="aresponses",
                start_time=0,
                litellm_call_id="socket-open",
                function_id="test-func",
            ),
            responses_api_provider_config=None,
            user_api_key_dict=user_api_key_dict,
            litellm_metadata={"model_group": "gpt-4o"},
            first_message=first_message,
            **deployment_params,
        )
    return len(provider_calls)


_Relay: TypeAlias = Callable[[_ClientSocket, str, "UserAPIKeyAuth", Callable[[], str]], Awaitable[int]]


async def _relay_on_a_tpm_limited_key(
    monkeypatch: pytest.MonkeyPatch,
    relay: _Relay,
    websocket: _ClientSocket,
    first_message: str,
    tpm_limit: int,
    served_turn: Callable[[], str] = _SERVED_TURN,
    team_metadata: dict[str, object] | None = None,  # mutable-ok: forwarded to UserAPIKeyAuth.team_metadata
    held_window: tuple[str, str] = ("api_key", _TPM_KEY),
    closed: bool = False,
) -> tuple[int, float]:
    import litellm
    from litellm.caching.dual_cache import DualCache
    from litellm.litellm_core_utils.socket_logging import collect_socket_logging
    from litellm.proxy._types import UserAPIKeyAuth
    from litellm.proxy.hooks.parallel_request_limiter_v3 import (
        PROXY_MaxParallelRequestsHandler_v3,
        get_or_create_request_stash,
    )
    from litellm.proxy.utils import InternalUsageCache
    from litellm.redis.stores.rate_limits import RateLimitScope

    limiter: Final = PROXY_MaxParallelRequestsHandler_v3(internal_usage_cache=InternalUsageCache(DualCache()))
    monkeypatch.setattr(litellm, "callbacks", [limiter])
    get_or_create_request_stash().owner_litellm_call_id = "socket-open"

    with collect_socket_logging() as socket_logging:
        turns_sent: Final = await relay(
            websocket,
            first_message,
            UserAPIKeyAuth(
                api_key=_TPM_KEY,
                tpm_limit=tpm_limit,
                team_id=None if team_metadata is None else _TPM_TEAM,
                team_metadata=team_metadata,
            ),
            served_turn,
        )
        _ = await socket_logging.finished()
        if closed:
            await socket_logging.give_back_unclaimed()

    held: Final = limiter.rate_limits.local((RateLimitScope(*held_window).counter("tokens"),))[0]
    return turns_sent, float(held or 0)


class TestWebSocketTurnAdmission:
    @pytest.mark.asyncio
    async def test_a_managed_turn_at_codex_capacity_reports_the_error_and_gives_back_its_tpm_reservation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from litellm.llms.chatgpt.capacity_retry import CodexCapacityError

        websocket: Final = _ClientSocket()
        capacity: Final = CodexCapacityError("gpt-4o")

        def provider_at_capacity() -> str:
            raise capacity

        outcome: Final = await _relay_on_a_tpm_limited_key(
            monkeypatch,
            _relay_managed,
            websocket,
            json.dumps(_FIVE_HUNDRED_TOKEN_FRAME),
            tpm_limit=1000,
            served_turn=provider_at_capacity,
        )

        assert websocket.sent == [{"type": "error", "error": dict(capacity.error_fields)}]
        assert outcome == (1, 0)
