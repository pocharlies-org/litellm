from collections.abc import Sequence
from functools import cache
from typing import Final


@cache
def _request_limiter_types() -> tuple[type, ...]:
    from litellm.proxy.hooks.parallel_request_limiter import _PROXY_MaxParallelRequestsHandler
    from litellm.proxy.hooks.parallel_request_limiter_v3 import _PROXY_MaxParallelRequestsHandler_v3
    from litellm.proxy.hooks.parallel_request_limiter_v3_native import ParallelRequestLimiterNativeLogger

    return (_PROXY_MaxParallelRequestsHandler, _PROXY_MaxParallelRequestsHandler_v3, ParallelRequestLimiterNativeLogger)


def pre_call_callbacks(callbacks: Sequence[object], *, internal_realtime_observer: bool) -> Sequence[object]:
    if not internal_realtime_observer:
        return callbacks
    limiters: Final = _request_limiter_types()
    return tuple(callback for callback in callbacks if not isinstance(callback, limiters))
