import asyncio
import base64
import json
import secrets
import time
from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from contextlib import asynccontextmanager
from functools import reduce
from hashlib import sha256
from pathlib import Path
from ssl import SSLContext
from sys import getrecursionlimit
from types import SimpleNamespace
from typing import Final
from unittest.mock import Mock

import httpx
import pytest
import voice_gateway
from pydantic import JsonValue, TypeAdapter
from starlette.testclient import TestClient
from starlette.types import Receive, Scope, Send
from starlette.websockets import WebSocket, WebSocketDisconnect
from voice_gateway import MODEL, VoiceGateway, create_app

from litellm.realtime_api.existing_call_transport import ExistingCallAuthorization


def write_profile(
    profile: Path, *, user: str | None = "synthetic-user", stored_account: str = "synthetic", lifetime: int = 900
) -> str:
    expiry: Final = int(time.time()) + lifetime
    payload: Final = (
        base64.urlsafe_b64encode(
            json.dumps(
                {
                    "exp": expiry,
                    "https://api.openai.com/auth": {
                        "chatgpt_account_id": "synthetic",
                        "chatgpt_user_id": user,
                    },
                }
            ).encode()
        )
        .decode()
        .rstrip("=")
    )
    token: Final = f"eyJhbGciOiJSUzI1NiJ9.{payload}.synthetic-signature"
    profile.write_text(json.dumps({"access_token": token, "account_id": stored_account, "expires_at": expiry}))
    profile.chmod(0o600)
    return token


def setup_voice_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, selection: str | None) -> str:
    voice_key: Final = "sk-" + secrets.token_urlsafe(32)
    tmp_path.chmod(0o700)
    monkeypatch.setenv("CHATGPT_TOKEN_DIR", str(tmp_path))
    monkeypatch.setenv("CHATGPT_API_BASE", "https://wrong-base.invalid")
    monkeypatch.setenv("OPENAI_CHATGPT_API_BASE", "https://also-wrong.invalid")
    monkeypatch.setenv("VOICE_GATEWAY_KEY", voice_key)
    monkeypatch.delenv("VOICE_GATEWAY_EXISTING_CALLS", raising=False)
    monkeypatch.setenv("VOICE_GATEWAY_IDENTITY_SHA256", sha256(b'["synthetic","synthetic-user"]').hexdigest())
    monkeypatch.setenv("LITELLM_SALT_KEY", secrets.token_urlsafe(48))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("LITELLM_MASTER_KEY", raising=False)
    monkeypatch.setenv("CONFIG_FILE_PATH", "unused")
    monkeypatch.setenv("CHATGPT_AUTH_FILE", "unused")
    monkeypatch.setenv("VOICE_GATEWAY_ROUTER_PROFILE", "wrong-profile")
    monkeypatch.setenv("STATICDUO_AUTH_READ_ONLY", "false")
    if selection is None:
        monkeypatch.delenv("VOICE_GATEWAY_PROFILE", raising=False)
    else:
        monkeypatch.setenv("VOICE_GATEWAY_PROFILE", selection)
    return voice_key


@pytest.mark.parametrize(
    ("field", "expected"),
    (
        ("instructions", False),
        ("chatgpt_auth_profile", True),
        ("chatgpt_token_dir", True),
        ("chatgpt_auth_file", True),
    ),
)
def test_profile_override_checks_nested_keys_beyond_the_python_recursion_limit(field: str, expected: bool) -> None:
    def nest(child: JsonValue, _level: int) -> JsonValue:
        return {"items": [child]}

    leaf: Final[JsonValue] = {field: "chatgpt_auth_profile"}
    session: Final = reduce(nest, range(getrecursionlimit()), leaf)
    assert voice_gateway.has_profile_override(session) is expected


@pytest.mark.parametrize(
    ("selection", "filename", "router_profile"),
    (("fedora-staticduo", "staticduo.json", "staticduo"), ("nas-default", "auth.json", None)),
)
def test_isolated_proxy_voice_boundary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, selection: str, filename: str, router_profile: str | None
) -> None:
    from litellm.llms.custom_httpx import llm_http_handler
    from litellm.llms.custom_httpx.http_handler import get_async_httpx_client
    from litellm.proxy import proxy_server
    from litellm.proxy.realtime_endpoints.call_supervision import CALL_SUPERVISORS

    profile: Final = tmp_path / filename
    provider_token: Final = write_profile(profile)
    provider_snapshot: Final = profile.read_bytes()
    voice_key: Final = setup_voice_env(monkeypatch, tmp_path, selection)

    def provider_signal(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "chatgpt.com"
        assert request.url.path == "/backend-api/codex/realtime/calls"
        assert request.headers["authorization"] == f"Bearer {provider_token}"
        assert request.headers["ChatGPT-Account-Id"] == "synthetic"
        assert json.loads(request.content) == {"sdp": "v=0\r\n", "session": {"model": "gpt-live-1.1-codex"}}
        return httpx.Response(201, text="v=0\r\ns=answer\r\n", headers={"location": "/v1/realtime/calls/rtc_stub"})

    signal: Final = Mock(side_effect=provider_signal)
    handler: Final = get_async_httpx_client(
        llm_provider="voice-gateway-test", params={"transport": httpx.MockTransport(signal)}
    )
    monkeypatch.setattr(llm_http_handler, "get_async_httpx_client", Mock(return_value=handler))

    terminal: Final = asyncio.Event()
    observer_closed: Final = asyncio.Event()
    attachment_closed: Final = asyncio.Event()
    close_call: Final = Mock()

    def provider_socket(
        url: str,
        *,
        additional_headers: Mapping[str, str],
        max_size: int,
        ssl: SSLContext | bool | None,
        open_timeout: int | None = None,
    ) -> object:
        assert httpx.URL(url).host == "api.openai.com"
        assert httpx.URL(url).path == "/v1/live/rtc_stub"
        assert httpx.Headers(additional_headers)["authorization"] == f"Bearer {provider_token}"
        assert httpx.Headers(additional_headers)["ChatGPT-Account-Id"] == "synthetic"
        if connect.call_count == 1:
            return observer_connection()
        return client_connection()

    class ObserverSocket:
        async def __aiter__(self) -> AsyncIterator[str]:
            yield '{"type":"session.started"}'
            await asyncio.wait_for(terminal.wait(), timeout=10)
            yield '{"type":"session.closed","usage":{"seconds":1}}'

        async def send(self, message: str) -> None:
            close_call(json.loads(message))
            terminal.set()

        async def close(self) -> None:
            observer_closed.set()

    async def observer_connection() -> ObserverSocket:
        return ObserverSocket()

    @asynccontextmanager
    async def client_connection() -> AsyncGenerator[SimpleNamespace]:
        event: Final = asyncio.Event()

        async def send(message: str) -> None:
            assert json.loads(message) == {"type": "response.create"}
            event.set()

        async def recv(*, decode: bool = False) -> bytes:
            await asyncio.wait_for(event.wait(), timeout=5)
            event.clear()
            return b'{"type":"response.output_text.delta","delta":"stub"}'

        try:
            yield SimpleNamespace(send=send, recv=recv)
        finally:
            attachment_closed.set()

    async def wait_for_attachment_close() -> None:
        await asyncio.wait_for(attachment_closed.wait(), timeout=5)

    connect: Final = Mock(side_effect=provider_socket)
    monkeypatch.setattr("websockets.connect", connect)
    auth: Final = {"Authorization": f"Bearer {voice_key}"}
    other_key: Final = {"Authorization": "Bearer sk-unrelated-text-proxy-key"}
    with TestClient(create_app()) as client:
        try:
            assert proxy_server.master_key and proxy_server.master_key != voice_key
            assert proxy_server.prisma_client is None
            deployments: Final = TypeAdapter(tuple[Mapping[str, JsonValue], ...]).validate_python(
                getattr(proxy_server, "llm_model_list", None)
            )
            assert [row["model_name"] for row in deployments] == [MODEL]
            deployment_params: Final = deployments[0]["litellm_params"]
            assert isinstance(deployment_params, dict)
            assert deployment_params.get("chatgpt_auth_profile") == router_profile
            assert proxy_server.user_custom_auth is not None

            sdp: Final = "v=0\r\n"
            session: Final = {"model": MODEL}
            body: Final = {"sdp": sdp, "session": session}
            for path in (
                "/v1/responses",
                "/v1/chat/completions",
                "/v1/realtime/calls",
                "/v1/live/sessions",
                "/model/new",
            ):
                assert client.post(path, headers=auth, json={"model": MODEL, "fallbacks": [MODEL]}).status_code == 404
            assert client.get("/v1/live", headers=auth).status_code == 404
            assert client.post("/v1/%6cive", headers=auth, json=body).status_code == 404
            assert client.post("/v1/live", headers=other_key, json=body).status_code == 401
            assert client.post("/v1/live", headers={"x-litellm-api-key": voice_key}, json=body).status_code == 401
            assert client.post("/v1/live?model=other", headers=auth, json=body).status_code == 400
            assert client.post("/v1/live", headers=auth, json={**body, "session": {"model": "text"}}).status_code == 401
            for field in ("chatgpt_auth_profile", "chatgpt_token_dir", "chatgpt_auth_file"):
                assert client.post("/v1/live", headers=auth, json={**body, field: "other"}).status_code == 401
                assert (
                    client.post(
                        "/v1/live", headers=auth, json={**body, "session": {**session, field: "other"}}
                    ).status_code
                    == 401
                )
            signal.assert_not_called()

            response: Final = client.post(
                "/v1/live",
                headers={**auth, "x-litellm-api-key": "ignored-alternate-header"},
                files={"sdp": (None, sdp), "session": (None, json.dumps(session), "application/json")},
            )
            assert response.status_code == 201, response.text
            assert response.text == "v=0\r\ns=answer\r\n"
            location: Final = response.headers["location"]
            assert location.startswith("/v1/live/rtc_litellm_") and "rtc_stub" not in location
            signal.assert_called_once()
            connect.assert_called_once()

            for path, headers in (
                (location, other_key),
                ("/v1/live/rtc_stub", auth),
                ("/v1/live/rtc_litellm_invalid", auth),
                (location + "?model=other", auth),
                ("/v1/realtime", auth),
            ):
                with pytest.raises(WebSocketDisconnect) as failure, client.websocket_connect(path, headers=headers):
                    pytest.fail("Rejected sideband was accepted")
                assert failure.value.code == 1008
            connect.assert_called_once()

            write_profile(profile, user="different-user")
            assert client.post("/v1/live", headers=auth, json=body).status_code == 503
            with pytest.raises(WebSocketDisconnect) as wrong_identity, client.websocket_connect(location, headers=auth):
                pytest.fail("A different OAuth identity was accepted")
            assert wrong_identity.value.code == 1008
            signal.assert_called_once()
            connect.assert_called_once()
            profile.write_bytes(provider_snapshot)

            with client.websocket_connect(location, headers=auth) as websocket:
                websocket.send_json({"type": "response.create"})
                assert websocket.receive_json()["delta"] == "stub"
                websocket.close()
                assert client.portal is not None
                client.portal.call(wait_for_attachment_close)
            assert connect.call_count == 2
        finally:
            assert client.portal is not None
            client.portal.call(CALL_SUPERVISORS.shutdown)
            client.portal.call(handler.client.aclose)
    close_call.assert_called_once_with({"type": "session.close"})
    assert observer_closed.is_set()


@pytest.mark.parametrize("selection", (None, "auto", "nas", "staticduo"))
def test_voice_gateway_requires_explicit_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, selection: str | None
) -> None:
    setup_voice_env(monkeypatch, tmp_path, selection)
    write_profile(tmp_path / "auth.json")
    with pytest.raises(RuntimeError, match="Set VOICE_GATEWAY_PROFILE"):
        create_app()


@pytest.mark.parametrize("filename", ("staticduo.json", "auth.json"))
def test_existing_call_is_relayed_only_by_the_private_gateway(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, filename: str
) -> None:
    profile: Final = tmp_path / filename
    provider_token: Final = write_profile(profile)
    voice_key: Final = "sk-" + secrets.token_urlsafe(32)
    auth: Final = {"Authorization": f"Bearer {voice_key}"}
    pin: Final = sha256(b'["synthetic","synthetic-user"]').hexdigest()
    attached: Final = Mock()

    async def backend(scope: Scope, receive: Receive, send: Send) -> None:
        pytest.fail("ExistingCall must not reach the signaling backend")

    async def relay(client: WebSocket, authorization: ExistingCallAuthorization) -> None:
        attached(authorization.call_id)
        assert authorization.access_token == provider_token
        assert authorization.account_id == "synthetic"
        await client.accept()
        await client.send_json({"type": "session.started"})

    monkeypatch.setattr(voice_gateway, "relay_existing_call", relay)
    path: Final = "/v1/live/rtc_provider_call"
    disabled: Final = TestClient(VoiceGateway(backend, voice_key, profile, pin, allow_existing_calls=False))
    with pytest.raises(WebSocketDisconnect) as rejected, disabled.websocket_connect(path, headers=auth):
        pytest.fail("The external call path must be off by default")
    assert rejected.value.code == 1008

    client: Final = TestClient(VoiceGateway(backend, voice_key, profile, pin, allow_existing_calls=True))
    for target, headers in (
        (path, {"Authorization": "Bearer sk-another-key"}),
        (path, {"X-Litellm-Api-Key": voice_key}),
        (path + "?account=other", auth),
        ("/v1/live/%72tc_provider_call", auth),
        ("/v1/live/rtc_provider%2fother", auth),
    ):
        with pytest.raises(WebSocketDisconnect) as rejected, client.websocket_connect(target, headers=headers):
            pytest.fail("Unauthorized relay")
        assert rejected.value.code == 1008
    assert client.post(path, headers=auth).status_code == 404
    attached.assert_not_called()

    with client.websocket_connect(path, headers={**auth, "ChatGPT-Account-Id": "other"}) as socket:
        assert socket.receive_json() == {"type": "session.started"}
    attached.assert_called_once_with("rtc_provider_call")

    write_profile(profile, user="different-user")
    with pytest.raises(WebSocketDisconnect) as rejected, client.websocket_connect(path, headers=auth):
        pytest.fail("A different OAuth identity was accepted")
    assert rejected.value.code == 1008
    attached.assert_called_once()


@pytest.mark.parametrize(
    ("user", "stored_account", "lifetime"),
    (
        ("different-user", "synthetic", 900),
        (None, "synthetic", 900),
        ("synthetic-user", "other", 900),
        ("synthetic-user", "synthetic", -1),
    ),
)
def test_voice_gateway_rejects_unpinned_or_inconsistent_oauth_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, user: str | None, stored_account: str, lifetime: int
) -> None:
    setup_voice_env(monkeypatch, tmp_path, "fedora-staticduo")
    write_profile(tmp_path / "staticduo.json", user=user, stored_account=stored_account, lifetime=lifetime)
    with pytest.raises(RuntimeError, match="Voice OAuth identity could not be verified"):
        create_app()
