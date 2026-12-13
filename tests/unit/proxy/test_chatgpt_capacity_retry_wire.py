import asyncio
import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Final
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import JsonValue, TypeAdapter

from litellm import Router
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from litellm.proxy import proxy_server
from litellm.proxy._types import UserAPIKeyAuth
from litellm.proxy.auth.user_api_key_auth import user_api_key_auth, user_api_key_auth_websocket

_PRIMARY: Final = "gpt-6.2-sol"
_FALLBACK: Final = "gpt-5.5"
_CAPACITY_CODE: Final = "server_is_overloaded"
_OBJECT: Final = TypeAdapter(dict[str, JsonValue])


def _sse(event: str, payload: JsonValue, headers: httpx.Headers | None = None) -> httpx.Response:
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream", **(dict(headers) if headers else {})},
        text=f"event: {event}\ndata: {json.dumps(payload)}\n\n",
    )


def _overloaded() -> httpx.Response:
    return _sse(
        "error",
        {
            "type": "error",
            "error": {"code": _CAPACITY_CODE, "message": "Our servers are currently overloaded"},
        },
        headers=httpx.Headers({"Retry-After": "0.001"}),
    )


def _completed() -> httpx.Response:
    return _sse(
        "response.completed",
        {
            "type": "response.completed",
            "response": {
                "id": "resp_recovered",
                "object": "response",
                "created_at": 1,
                "status": "completed",
                "model": _PRIMARY,
                "output": [],
            },
        },
    )


def _auth() -> UserAPIKeyAuth:
    return UserAPIKeyAuth(api_key="test-proxy-key")


@dataclass(frozen=True, slots=True)
class _Rig:
    client: TestClient
    upstream: Mock


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[_Rig]:
    (tmp_path / "auth.json").write_text(
        json.dumps({"access_token": "codex-test-token", "account_id": "codex-test-account", "expires_at": 4102444800})
    )
    monkeypatch.setenv("CHATGPT_TOKEN_DIR", str(tmp_path))
    monkeypatch.delenv("CHATGPT_AUTH_FILE", raising=False)
    monkeypatch.setenv("LITELLM_CODEX_CAPACITY_RETRY_ENABLED", "true")
    monkeypatch.setenv("LITELLM_CODEX_CAPACITY_RETRY_INITIAL_SECONDS", "0.001")
    monkeypatch.setenv("LITELLM_CODEX_CAPACITY_RETRY_MAX_DELAY_SECONDS", "0.001")
    monkeypatch.setenv("LITELLM_CODEX_CAPACITY_RETRY_BUDGET_SECONDS", "2")
    monkeypatch.setenv("LITELLM_CODEX_CAPACITY_RETRY_MAX_ATTEMPTS", "2")
    upstream: Final = Mock()
    client: Final = AsyncHTTPHandler(transport=httpx.MockTransport(upstream))
    monkeypatch.setattr("litellm.llms.custom_httpx.llm_http_handler.get_async_httpx_client", Mock(return_value=client))
    router: Final = Router(
        model_list=[
            {"model_name": "codex", "litellm_params": {"model": f"chatgpt/{_PRIMARY}"}},
            {"model_name": "codex-fallback", "litellm_params": {"model": f"chatgpt/{_FALLBACK}"}},
        ],
        fallbacks=[{"codex": ["codex-fallback"]}],
        num_retries=1,
    )
    monkeypatch.setattr(proxy_server, "llm_router", router)
    monkeypatch.setitem(proxy_server.app.dependency_overrides, user_api_key_auth, _auth)
    monkeypatch.setitem(proxy_server.app.dependency_overrides, user_api_key_auth_websocket, _auth)
    proxy: Final = TestClient(proxy_server.app)
    try:
        yield _Rig(proxy, upstream)
    finally:
        proxy.close()
        asyncio.run(client.close())


def _stream_frames(response: httpx.Response) -> tuple[Mapping[str, JsonValue], ...]:
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream"), response.headers
    return tuple(_OBJECT.validate_json(line[6:]) for line in response.text.splitlines() if line.startswith("data: {"))


def _assert_same_deployment_replayed(upstream: Mock) -> None:
    first, replay = (call.args[0] for call in upstream.call_args_list)
    assert _OBJECT.validate_json(first.content)["model"] == _PRIMARY
    assert first.url == replay.url
    assert first.content == replay.content
    assert first.headers == replay.headers
    assert first.headers["chatgpt-account-id"] == "codex-test-account"


def _assert_canonical_capacity_frame(frame: Mapping[str, JsonValue]) -> None:
    assert frame["type"] == "error"
    error: Final = _OBJECT.validate_python(frame["error"])
    assert error["code"] == _CAPACITY_CODE
    assert error["type"] == "service_unavailable_error"
    assert "Selected model is at capacity" in str(error["message"])
    assert "retry-after" not in json.dumps(frame).lower()


def test_exhausted_capacity_is_a_terminal_sse_error_even_with_fallback_configured(rig: _Rig) -> None:
    rig.upstream.configure_mock(side_effect=(_overloaded(), _overloaded(), _completed()))
    response: Final = rig.client.post("/v1/responses", json={"model": "codex", "input": "hello", "stream": True})
    (terminal,) = _stream_frames(response)
    _assert_canonical_capacity_frame(terminal)
    assert "event: error" in response.text.splitlines()
    _assert_same_deployment_replayed(rig.upstream)


def test_exhausted_capacity_is_an_overloaded_503_for_a_non_streaming_request(rig: _Rig) -> None:
    rig.upstream.configure_mock(side_effect=(_overloaded(), _overloaded(), _completed()))
    response: Final = rig.client.post("/v1/responses", json={"model": "codex", "input": "hello"})
    assert response.status_code == 503, response.text
    assert response.headers["content-type"].startswith("application/json"), response.headers
    error: Final = _OBJECT.validate_python(_OBJECT.validate_json(response.content)["error"])
    assert error["code"] == _CAPACITY_CODE
    assert error["type"] == "service_unavailable_error"
    assert "Selected model is at capacity" in str(error["message"])
    _assert_same_deployment_replayed(rig.upstream)


def test_capacity_recovers_on_the_original_deployment_before_fallback(rig: _Rig) -> None:
    rig.upstream.configure_mock(side_effect=(_overloaded(), _completed()))
    response: Final = rig.client.post("/v1/responses", json={"model": "codex", "input": "hello", "stream": True})
    frames: Final = _stream_frames(response)
    assert [frame["type"] for frame in frames] == ["response.completed"]
    _assert_same_deployment_replayed(rig.upstream)


def test_capacity_keeps_terminal_code_after_a_keepalive(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    import litellm

    monkeypatch.setattr(litellm, "sse_keepalive_ping_interval_seconds", 0.001)
    monkeypatch.setenv("LITELLM_CODEX_CAPACITY_RETRY_INITIAL_SECONDS", "0.05")
    monkeypatch.setenv("LITELLM_CODEX_CAPACITY_RETRY_MAX_DELAY_SECONDS", "0.05")
    rig.upstream.configure_mock(side_effect=(_overloaded(), _overloaded()))
    response: Final = rig.client.post("/v1/responses", json={"model": "codex", "input": "hello", "stream": True})
    assert ": ping" in response.text
    (terminal,) = _stream_frames(response)
    _assert_canonical_capacity_frame(terminal)


@pytest.mark.timeout(10)
def test_managed_websocket_sends_a_terminal_capacity_error(rig: _Rig) -> None:
    rig.upstream.configure_mock(side_effect=(_overloaded(), _overloaded(), _completed()))
    with rig.client.websocket_connect("/v1/responses?model=codex") as websocket:
        websocket.send_json({"type": "response.create", "model": "codex", "input": "hello"})
        _assert_canonical_capacity_frame(_OBJECT.validate_python(websocket.receive_json()))
    _assert_same_deployment_replayed(rig.upstream)


@pytest.mark.timeout(10)
def test_managed_websocket_disconnect_cancels_pending_replay(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LITELLM_CODEX_CAPACITY_RETRY_INITIAL_SECONDS", "1")
    monkeypatch.setenv("LITELLM_CODEX_CAPACITY_RETRY_MAX_DELAY_SECONDS", "1")
    rejected: Final = Event()

    def overload(_: httpx.Request) -> httpx.Response:
        rejected.set()
        return _overloaded()

    rig.upstream.configure_mock(side_effect=overload)
    with rig.client.websocket_connect("/v1/responses?model=codex") as websocket:
        websocket.send_json({"type": "response.create", "model": "codex", "input": "hello"})
        assert rejected.wait(3)
        websocket.close()
    assert rig.upstream.call_count == 1
