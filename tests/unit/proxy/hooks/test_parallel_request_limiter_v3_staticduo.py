import asyncio
import time
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Final

import pytest
from fastapi import HTTPException

from litellm.caching.caching import DualCache
from litellm.proxy._types import UserAPIKeyAuth
from litellm.proxy.hooks.parallel_request_limiter_v3 import (
    PARALLEL_REQUEST_SLOT_TTL_SECONDS,
    _request_stash,
    isolated_request_stash,
)
from litellm.proxy.hooks.parallel_request_limiter_v3 import (
    PROXY_MaxParallelRequestsHandler_v3 as _PROXY_MaxParallelRequestsHandler,
)
from litellm.proxy.hooks.realtime_call_lease import realtime_call_attachment
from litellm.proxy.utils import InternalUsageCache, hash_token
from litellm.redis.stores.rate_limits import (
    CounterKind,
    LocalValue,
    RateLimitCounter,
    RateLimitEntry,
    RateLimitScope,
)
from litellm.types.utils import (
    ModelResponse,
    Usage,
)
from tests._support.rust_parallel_request_limiter import (
    PROXY_MaxParallelRequestsHandler_v3 as NativeLimiter,
)


class TimeController:
    def __init__(self) -> None:
        self._current = datetime.utcnow()  # noqa: DTZ003  # the limiter's time provider reads naive UTC

    def now(self) -> datetime:
        return self._current

    def advance(self, seconds: float) -> None:
        self._current += timedelta(seconds=seconds)


@pytest.fixture
def time_controller(monkeypatch: pytest.MonkeyPatch) -> TimeController:
    controller: Final = TimeController()
    monkeypatch.setattr(time, "time", lambda: controller.now().timestamp())
    return controller


def _counter(key: str, value: str, kind: CounterKind = "tokens") -> RateLimitCounter:
    return RateLimitScope(key, value).counter(kind)


def _local(handler: _PROXY_MaxParallelRequestsHandler, entry: RateLimitEntry) -> LocalValue | None:
    return handler.rate_limits.local((entry,))[0]


def _tokens(handler: _PROXY_MaxParallelRequestsHandler, key: str, value: str) -> float:
    return float(_local(handler, _counter(key, value)) or 0)


async def _log_success(
    handler: _PROXY_MaxParallelRequestsHandler,
    kwargs: dict[str, object],  # mutable-ok: forwarded to the logger hook signature
    response_obj: object,
) -> None:
    started: Final = datetime.now()  # noqa: DTZ005  # callback timestamps use the legacy naive contract
    await handler.async_log_success_event(
        kwargs=kwargs, response_obj=response_obj, start_time=started, end_time=started
    )


@pytest.fixture(autouse=True)
def _isolated_request_stash() -> Iterator[None]:
    token: Final = _request_stash.set(None)
    yield
    _request_stash.reset(token)


@pytest.mark.asyncio
async def test_realtime_slot_renews_after_transfer_and_outlives_signaling_cleanup(
    time_controller: TimeController,
) -> None:
    cache: Final = DualCache()
    handler: Final = NativeLimiter(internal_usage_cache=InternalUsageCache(cache), time_provider=time_controller.now)
    auth: Final = UserAPIKeyAuth(api_key="realtime-owner", max_parallel_requests=1)
    request: Final[dict[str, object]] = {"model": "gpt-4o", "litellm_call_id": "realtime-call"}
    await handler.async_pre_call_hook(auth, cache, request, "arealtime_calls")
    assert await handler.transfer_realtime_call_slot({"litellm_call_id": "wrong-owner"}) is None
    lease: Final = await handler.transfer_realtime_call_slot(request)
    assert lease is not None
    assert await handler.transfer_realtime_call_slot(request) is None
    try:
        await handler.async_post_call_failure_hook(request, RuntimeError("signaling complete"), auth)
        time_controller.advance(PARALLEL_REQUEST_SLOT_TTL_SECONDS - 1)
        assert await lease.renew()
        time_controller.advance(2)
        with isolated_request_stash(), pytest.raises(HTTPException) as refused:
            await handler.async_pre_call_hook(auth, cache, {"model": "gpt-4o"}, "acompletion")
        assert refused.value.status_code == 429
    finally:
        await lease.close()
    with isolated_request_stash():
        await handler.async_pre_call_hook(auth, cache, {"model": "gpt-4o"}, "acompletion")


@pytest.mark.asyncio
async def test_realtime_attachment_skips_only_parallel_limit_and_refunds_its_tokens() -> None:
    cache: Final = DualCache()
    handler: Final = NativeLimiter(internal_usage_cache=InternalUsageCache(cache))
    auth: Final = UserAPIKeyAuth(api_key="realtime-owner", max_parallel_requests=1, rpm_limit=2, tpm_limit=1000)
    request: Final = {"model": "gpt-4o", "litellm_call_id": "realtime-call"}
    socket: Final = object()
    await handler.async_pre_call_hook(auth, cache, request, "arealtime_calls")
    lease: Final = await handler.transfer_realtime_call_slot(request)
    assert lease is not None
    try:
        await handler.async_release_realtime_attachment(request, auth)
        admitted: Final = _tokens(handler, "api_key", auth.api_key or "")
        with isolated_request_stash(), realtime_call_attachment(socket):
            attachment: Final = {"model": "gpt-4o", "websocket": socket, "litellm_call_id": "attachment"}
            await handler.async_pre_call_hook(auth, cache, attachment, "_arealtime")
            assert await handler.transfer_realtime_call_slot(attachment) is None
            assert _tokens(handler, "api_key", auth.api_key or "") > admitted
            await handler.async_release_realtime_attachment(attachment, auth)
            assert _tokens(handler, "api_key", auth.api_key or "") == admitted
        with isolated_request_stash(), realtime_call_attachment(socket), pytest.raises(HTTPException) as refused:
            await handler.async_pre_call_hook(auth, cache, {"model": "gpt-4o", "websocket": socket}, "_arealtime")
        assert refused.value.status_code == 429
        assert refused.value.headers is not None
        assert refused.value.headers["rate_limit_type"] == "requests"
    finally:
        await lease.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("success_first", [True, False])
@pytest.mark.parametrize("failure_path", ["failure_event", "post_call_failure_hook"])
async def test_concurrent_failure_and_success_callbacks_settle_a_reservation_once_v3(
    success_first: bool, failure_path: str
) -> None:
    api_key: Final = hash_token("sk-concurrent-failure-and-success")
    model: Final = "gpt-4o-mini"
    project: Final = "proj-concurrent"
    cache: Final = DualCache()
    handler: Final = NativeLimiter(internal_usage_cache=InternalUsageCache(cache))
    auth: Final = UserAPIKeyAuth(
        api_key=api_key,
        tpm_limit=10_000,
        project_id=project,
        project_metadata={"model_itpm_limit": {model: 10_000}, "model_otpm_limit": {model: 10_000}},
    )
    call_id: Final = "concurrent-call"
    await handler.async_pre_call_hook(
        auth,
        cache,
        {
            "model": model,
            "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": 50,
            "litellm_call_id": call_id,
        },
        "completion",
    )
    counters: Final = (
        ("api_key", api_key),
        ("model_per_project_itpm", f"{project}:{model}"),
        ("model_per_project_otpm", f"{project}:{model}"),
    )
    assert all(_tokens(handler, *scope) > 0 for scope in counters)
    kwargs: Final = {
        "litellm_call_id": call_id,
        "model": model,
        "standard_logging_object": {"metadata": {"user_api_key_hash": api_key}},
    }
    now: Final = datetime.now()
    failure: Final = (
        handler.async_log_failure_event(dict(kwargs), None, now, now)
        if failure_path == "failure_event"
        else handler.async_post_call_failure_hook(dict(kwargs), RuntimeError("stream ended"), auth)
    )
    success: Final = _log_success(
        handler, dict(kwargs), ModelResponse(usage=Usage(prompt_tokens=20, completion_tokens=10, total_tokens=30))
    )
    first, second = (success, failure) if success_first else (failure, success)
    await asyncio.gather(first, second)
    assert tuple(_tokens(handler, *scope) for scope in counters) == (30, 20, 10)
