from __future__ import annotations

import math
import os
import random
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from threading import Lock
from typing import TYPE_CHECKING, Final, Literal, TypeAlias

import anyio
import httpx
from openai._streaming import ServerSentEvent, SSEDecoder
from pydantic import TypeAdapter, ValidationError

from litellm._logging import verbose_logger
from litellm.exceptions import ServiceUnavailableError
from litellm.litellm_core_utils.total_deadline import current_total_deadline
from litellm.responses.streaming_iterator import PRE_OUTPUT_LIFECYCLE_EVENT_TYPES

if TYPE_CHECKING:
    from prometheus_client import Counter

    from litellm.proxy._types import ProxyException

_ENV: Final = "LITELLM_CODEX_CAPACITY_RETRY_"
_CODE: Final = "server_is_overloaded"
_TYPE: Final = "service_unavailable_error"
_MESSAGE: Final = "Selected model is at capacity. Please try again later."
_CAPACITY_MESSAGES: Final = frozenset(
    {
        "model is at capacity",
        "selected model is at capacity",
        "selected model is at capacity. please try a different model",
        "selected model is at capacity. please try again later",
        "our servers are currently overloaded. please try again later",
    }
)
_MAX_LIFECYCLE_EVENTS: Final = 8
# Codex echoes its instructions and tools in `response.created`, so the bound is the held total, not each event.
_MAX_PREFIX_CHARS: Final = 1 << 20
_JSON_OBJECT: Final = TypeAdapter(dict[str, object])
_OBJECT_SEQUENCE: Final = TypeAdapter(tuple[object, ...])
_RETRY_UNSAFE_FIELDS: Final = ("store", "previous_response_id", "conversation", "background")
_CLIENT_TOOLS: Final = frozenset({"function", "custom", "local_shell", "shell", "apply_patch", "tool_search"})
CODEX_NO_CAPACITY_REPLAY: Final = "_litellm_codex_no_capacity_replay"


class CodexCapacityError(ServiceUnavailableError):
    def __init__(
        self,
        model: str,
        retry_after: str | None = None,
        retry_forbidden: bool = False,
        client_retry_after: str | None = None,
    ) -> None:
        headers: Final = {"Retry-After": retry_after} if retry_after is not None else {}
        self.client_retry_after = client_retry_after
        super().__init__(
            message=_MESSAGE,
            llm_provider="chatgpt",
            model=model,
            response=httpx.Response(503, headers=headers),
        )
        # Codex resubmits a `server_is_overloaded` event only when its error carries `headers.retry-after`.
        self.error_fields: Final[Mapping[str, object]] = {
            "code": _CODE,
            "type": _TYPE,
            "message": _MESSAGE,
            **({"headers": {"retry-after": client_retry_after}} if client_retry_after is not None else {}),
        }
        self.body = dict(self.error_fields)
        self.headers = headers
        self.code = _CODE
        self.type = _TYPE
        self.retry_after = retry_after
        self.retry_forbidden = retry_forbidden

    def for_client_retry(self, min_seconds: float) -> CodexCapacityError:
        """A cut after the proxy forwarded output cannot be replayed here, so Codex is told to resubmit the turn."""
        if self.retry_forbidden:
            return self
        seconds: Final = max(_retry_after_seconds(self.retry_after or "") or 0.0, min_seconds)
        return CodexCapacityError(self.model or "", self.retry_after, False, str(math.ceil(seconds)))

    def responses_sse_frame(self) -> str:
        from litellm.proxy.common_utils.responses_stream_errors import ResponsesStreamErrorState

        return ResponsesStreamErrorState().format_error(self.error_fields)

    def to_proxy_exception(self, message: str, headers: Mapping[str, object]) -> ProxyException:
        from litellm.llms.chatgpt.capacity_proxy import CodexCapacityProxyException

        return CodexCapacityProxyException(
            message=message,
            headers={name: str(value) for name, value in headers.items()},
            provider_specific_fields=None,
            client_retry_after=self.client_retry_after,
        )


def _number(name: str, default: float) -> float:
    try:
        value: Final = float(os.environ.get(_ENV + name, str(default)))
    except ValueError:
        return default
    return value if math.isfinite(value) and value > 0 else default


def _count(name: str, default: int) -> int:
    try:
        value: Final = int(os.environ.get(_ENV + name, str(default)))
    except ValueError:
        return default
    return value if value > 0 else default


@dataclass(frozen=True, slots=True)
class CodexCapacityRetry:
    initial_seconds: float
    max_delay_seconds: float
    budget_seconds: float
    max_attempts: int
    max_concurrent: int

    @classmethod
    def configured(cls) -> CodexCapacityRetry | None:
        if os.environ.get(_ENV + "ENABLED", "").strip().lower() not in {"true", "1"}:
            return None
        return cls(
            initial_seconds=_number("INITIAL_SECONDS", 5.0),
            max_delay_seconds=_number("MAX_DELAY_SECONDS", 60.0),
            budget_seconds=_number("BUDGET_SECONDS", 300.0),
            max_attempts=_count("MAX_ATTEMPTS", 8),
            max_concurrent=_count("MAX_CONCURRENT", 4),
        )


class _RecoverySlots:
    def __init__(self) -> None:
        self._lock = Lock()
        self._count = 0

    def try_acquire(self, limit: int) -> bool:
        with self._lock:
            if self._count >= limit:
                return False
            self._count += 1
            return True

    def release(self) -> None:
        with self._lock:
            self._count -= 1


_SLOTS: Final = _RecoverySlots()
_Outcome: TypeAlias = Literal["retry", "recovered", "exhausted", "concurrency_limited", "replay_skipped", "cancelled"]


class _CapacityMetric:
    def __init__(self) -> None:
        self._lock = Lock()
        self._initialized = False
        self._counter: Counter | None = None  # mutable-ok: Prometheus counter handle

    def get(self) -> Counter | None:  # mutable-ok: Prometheus counter handle
        with self._lock:
            if not self._initialized:
                self._initialized = True
                try:
                    from prometheus_client import Counter

                    self._counter = Counter(
                        "litellm_codex_capacity_recovery_total", "Codex capacity recovery events", ("outcome",)
                    )
                except (ImportError, OSError, ValueError):
                    verbose_logger.debug("Codex capacity Prometheus counter unavailable")
            return self._counter


_METRIC: Final = _CapacityMetric()


def _record(outcome: _Outcome) -> None:
    metric: Final = _METRIC.get()
    if metric is not None:
        try:
            metric.labels(outcome=outcome).inc()
        except (OSError, ValueError):
            verbose_logger.debug("Could not record Codex capacity recovery metric")
    verbose_logger.info("Codex capacity recovery outcome=%s", outcome)


def _obj(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        return {}
    try:
        return _JSON_OBJECT.validate_python(value)
    except ValidationError:
        return {}


def _json_object(raw: str) -> Mapping[str, object]:
    try:
        return _JSON_OBJECT.validate_json(raw)
    except ValidationError:
        return {}


def _text(value: object) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def _header(headers: Mapping[str, object], name: str) -> str | None:
    return next((value for key, value in headers.items() if key.lower() == name and isinstance(value, str)), None)


def _is_capacity(error: Mapping[str, object]) -> bool:
    code, error_type = _text(error.get("code")), _text(error.get("type"))
    if any(
        field.startswith(("rate_limit", "usage_limit", "insufficient_quota", "policy_capacity", "authentication"))
        for field in (code, error_type)
    ):
        return False
    return _CODE in (code, error_type) or (
        code in {"", _TYPE}
        and error_type in {"", "error", "server_error", _TYPE}
        and _text(error.get("message")).rstrip(".! ") in _CAPACITY_MESSAGES
    )


def _capacity_error(
    error: Mapping[str, object], model: str, *headers: Mapping[str, object]
) -> CodexCapacityError | None:
    if not _is_capacity(error):
        return None
    advice: Final = tuple(
        value
        for fields in headers
        if (value := _header(fields, "retry-after")) is not None and _retry_after_seconds(value) is not None
    )
    retry_after: Final = max(advice, key=lambda value: _retry_after_seconds(value) or 0.0, default=None)
    retry_forbidden: Final = any(_text(_header(fields, "x-retry-metadata")) == "no_more_retry" for fields in headers)
    return CodexCapacityError(model, retry_after, retry_forbidden)


def codex_capacity_event(event: Mapping[str, object], model: str, headers: httpx.Headers) -> CodexCapacityError | None:
    kind: Final = event.get("type")
    if kind not in ("error", "response.failed") and not (kind is None and "error" in event):
        return None
    response: Final = _obj(event.get("response"))
    error: Final = (_obj(response.get("error")) if kind == "response.failed" else _obj(event.get("error"))) or event
    return _capacity_error(
        error, model, _obj(error.get("headers")), _obj(response.get("headers")), _obj(event.get("headers")), headers
    )


def _has_response_state(event: Mapping[str, object]) -> bool:
    response: Final = _obj(event.get("response"))
    return any(section.get("usage") is not None or bool(section.get("output")) for section in (event, response))


def _can_hold_event(event: Mapping[str, object], raw: ServerSentEvent) -> bool:
    kind: Final = _text(event.get("type"))
    # Vendor events outside `response.*` (`keepalive`, `codex.rate_limits`) carry no output.
    return not raw.data or (
        (kind in PRE_OUTPUT_LIFECYCLE_EVENT_TYPES or not kind.startswith("response."))
        and not _has_response_state(event)
    )


@dataclass(frozen=True, slots=True)
class _Rejected:
    error: CodexCapacityError
    safe_to_retry: bool


@dataclass(frozen=True, slots=True)
class CapacityResponse:
    response: httpx.Response
    events: AsyncIterator[ServerSentEvent] | None = None


async def _prepend(
    events: Iterable[ServerSentEvent], remaining: AsyncIterator[ServerSentEvent]
) -> AsyncIterator[ServerSentEvent]:
    for event in events:
        yield event
    async for event in remaining:
        yield event


async def _inspect_stream(response: httpx.Response, model: str) -> CapacityResponse | _Rejected:
    events: Final = SSEDecoder().aiter_bytes(response.aiter_bytes())
    prefix: Final[list[ServerSentEvent]] = []  # mutable-ok: retain a bounded SSE prefix for the normal iterator
    held_chars = 0  # rebind-ok: running size of the held prefix
    lifecycle = 0  # rebind-ok: `response.*` events held so far
    while lifecycle < _MAX_LIFECYCLE_EVENTS and (raw := await anext(events, None)) is not None:
        if (error := codex_capacity_event(event := _json_object(raw.data), model, response.headers)) is not None:
            return _Rejected(error, True)  # everything before it was held, so the client has seen nothing
        prefix.append(raw)
        held_chars += len(raw.data)
        if held_chars > _MAX_PREFIX_CHARS or not _can_hold_event(event, raw):
            break
        lifecycle += _text(event.get("type")).startswith("response.")
    return CapacityResponse(response, _prepend(prefix, events))


def _inspect_aggregated(response: httpx.Response, model: str) -> _Rejected | None:
    replay_safe = True  # rebind-ok: prior SSE output disqualifies subsequent terminal errors for replay
    for raw in SSEDecoder().iter_bytes(response.iter_bytes()):
        if (event := _json_object(raw.data)).get("type") in ("response.completed", "response.incomplete"):
            return None
        if (error := codex_capacity_event(event, model, response.headers)) is not None:
            return _Rejected(error, replay_safe)
        replay_safe = replay_safe and _can_hold_event(event, raw)
    return None


async def _attempt(
    send: Callable[[], Awaitable[httpx.Response]], model: str, stream: bool
) -> CapacityResponse | _Rejected:
    try:
        response: Final = await send()
    except httpx.HTTPStatusError as failure:
        if failure.response.status_code not in (429, 503):
            raise
        payload: Final = _json_object(failure.response.text)
        error_fields: Final = _obj(payload.get("error")) or payload
        error: Final = _capacity_error(error_fields, model, _obj(error_fields.get("headers")), failure.response.headers)
        if error is None:
            raise
        return _Rejected(error, not _has_response_state(payload) and not _has_response_state(error_fields))

    if "text/event-stream" not in _text(_header(response.headers, "content-type")):
        return CapacityResponse(response)
    if not stream:
        return _inspect_aggregated(response, model) or CapacityResponse(response)
    try:
        result: Final = await _inspect_stream(response, model)
        if isinstance(result, CapacityResponse):
            return result
    except BaseException:
        await _close(response)
        raise
    await _close(response)
    return result


async def _close(response: httpx.Response) -> None:
    with anyio.move_on_after(1, shield=True):
        await response.aclose()


async def _retry_attempt(
    send: Callable[[], Awaitable[httpx.Response]], model: str, stream: bool, delay: float, remaining: float
) -> CapacityResponse | _Rejected | None:
    with anyio.move_on_after(remaining):
        await anyio.sleep(delay)
        _record("retry")
        return await _attempt(send, model, stream)
    return None


def _retry_after_seconds(value: str) -> float | None:
    if not value.isascii() or len(value) > 128 or any(char in value for char in "\r\n"):
        return None
    try:
        seconds: Final = float(value)
        return seconds if math.isfinite(seconds) and seconds >= 0 else None
    except ValueError:
        try:
            date: Final = parsedate_to_datetime(value)
            return max(0.0, (date - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return None


def _permits_replay(data: Mapping[str, object], headers: Mapping[str, object]) -> bool:
    return bool(
        _header(headers, "session_id")
        and _header(headers, "authorization")
        and data.get("store") is False
        and not has_codex_continuation(data)
        and _client_tools_only(data.get("tools"))
    )


def _client_tools_only(tools: object) -> bool:
    if tools is None:
        return True
    if not isinstance(tools, (list, tuple)):
        return False
    values: Final = _OBJECT_SEQUENCE.validate_python(tools)
    return all(_is_client_tool(tool) for tool in values)


def _is_client_tool(value: object) -> bool:
    tool: Final = _obj(value)
    kind: Final = _text(tool.get("type"))
    if kind == "namespace":
        return _client_tools_only(tool.get("tools"))
    if kind in {"shell", "apply_patch", "tool_search"}:
        execution: Final = tool.get("execution")
        environment: Final = _obj(tool.get("environment"))
        return execution == "client" or environment.get("type") == "local"
    return kind in _CLIENT_TOOLS


def has_codex_continuation(params: Mapping[str, object]) -> bool:
    return any(params.get(key) for key in _RETRY_UNSAFE_FIELDS)


async def recover_codex_capacity(
    send: Callable[[], Awaitable[httpx.Response]],
    policy: CodexCapacityRetry,
    *,
    model: str,
    stream: bool,
    data: Mapping[str, object],
    headers: Mapping[str, object],
    timeout: float | httpx.Timeout | None,
    allow_replay: bool = True,
) -> CapacityResponse:
    replay: Final = allow_replay and _permits_replay(data, headers)
    request_timeout: Final = timeout.read if isinstance(timeout, httpx.Timeout) else timeout
    budget: Final = policy.budget_seconds if request_timeout is None else min(policy.budget_seconds, request_timeout)
    total_deadline: Final = current_total_deadline()
    deadline: Final = min(anyio.current_time() + budget, anyio.current_effective_deadline())
    first: Final = await _attempt(send, model, stream)
    if isinstance(first, CapacityResponse):
        return first
    if not replay or not first.safe_to_retry or first.error.retry_forbidden:
        _record("replay_skipped")
        raise first.error.for_client_retry(policy.initial_seconds)
    if policy.max_attempts == 1:
        _record("exhausted")
        raise first.error
    if not _SLOTS.try_acquire(policy.max_concurrent):
        _record("concurrency_limited")
        raise first.error.for_client_retry(policy.initial_seconds)
    rejection = first  # rebind-ok: each failed attempt may provide new backoff advice
    backoff = min(policy.initial_seconds, policy.max_delay_seconds)  # rebind-ok: capped exponential backoff
    try:
        for _ in range(1, policy.max_attempts):
            delay = max(
                _retry_after_seconds(rejection.error.retry_after or "") or 0.0, random.uniform(backoff * 0.5, backoff)
            )
            remaining = deadline - anyio.current_time()
            if delay >= remaining or (total_deadline is not None and not total_deadline.allows_wait(delay)):
                break
            if (attempt := await _retry_attempt(send, model, stream, delay, remaining)) is None:
                break
            if isinstance(attempt, CapacityResponse):
                _record("recovered")
                return attempt
            rejection = attempt
            if not rejection.safe_to_retry or rejection.error.retry_forbidden:
                _record("replay_skipped")
                raise rejection.error
            backoff = min(backoff * 2, policy.max_delay_seconds)
        _record("exhausted")
        raise rejection.error
    except anyio.get_cancelled_exc_class():
        _record("cancelled")
        raise
    finally:
        _SLOTS.release()
