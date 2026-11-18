import asyncio
import json
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Final
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from voice_gateway import MODEL, create_app


def test_isolated_proxy_voice_boundary(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from litellm.llms.custom_httpx import llm_http_handler
    from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
    from litellm.proxy import proxy_server
    from litellm.proxy.realtime_endpoints import call_sessions

    profile: Final = tmp_path / "staticduo.json"
    profile.write_text(
        json.dumps(
            {"access_token": "synthetic-profile-token", "account_id": "synthetic", "expires_at": time.time() + 900}
        )
    )
    profile.chmod(0o600)
    voice_key: Final = "sk-" + secrets.token_urlsafe(32)
    monkeypatch.setenv("CHATGPT_TOKEN_DIR", str(tmp_path))
    monkeypatch.setenv("CHATGPT_API_BASE", "https://voice.invalid/backend-api/codex")
    monkeypatch.setenv("VOICE_GATEWAY_KEY", voice_key)
    monkeypatch.setenv("LITELLM_SALT_KEY", secrets.token_urlsafe(48))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("LITELLM_MASTER_KEY", raising=False)
    monkeypatch.setenv("CONFIG_FILE_PATH", "unused")
    monkeypatch.setenv("CHATGPT_AUTH_FILE", "unused")
    supervise: Final = AsyncMock()
    monkeypatch.setattr(call_sessions, "supervise_codex_call", supervise)

    def provider_signal(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "voice.invalid"
        assert request.url.path == "/backend-api/codex/realtime/calls"
        assert request.headers["authorization"] == "Bearer synthetic-profile-token"
        assert json.loads(request.content) == {"sdp": "v=0\r\n", "session": {"model": "gpt-live-1.1-codex"}}
        return httpx.Response(201, text="v=0\r\ns=answer\r\n", headers={"location": "/backend-api/codex/live/rtc_stub"})

    signal: Final = Mock(side_effect=provider_signal)
    handler: Final = AsyncHTTPHandler(transport=httpx.MockTransport(signal))
    monkeypatch.setattr(llm_http_handler, "get_async_httpx_client", Mock(return_value=handler))

    @asynccontextmanager
    async def provider_socket(*args: object, **kwargs: object):
        assert httpx.URL(args[0]).path == "/backend-api/codex/live/rtc_stub"
        assert httpx.Headers(kwargs["additional_headers"])["authorization"] == "Bearer synthetic-profile-token"
        event: Final = asyncio.Event()

        async def send(message: str) -> None:
            assert json.loads(message) == {"type": "response.create"}
            event.set()

        async def recv(*, decode: bool = False) -> bytes:
            await asyncio.wait_for(event.wait(), timeout=5)
            event.clear()
            return b'{"type":"response.output_text.delta","delta":"stub"}'

        yield SimpleNamespace(send=send, recv=recv)

    connect: Final = Mock(side_effect=provider_socket)
    monkeypatch.setattr("websockets.connect", connect)
    auth: Final = {"Authorization": f"Bearer {voice_key}"}
    other_key: Final = {"Authorization": "Bearer sk-unrelated-text-proxy-key"}
    with TestClient(create_app()) as client:
        try:
            assert proxy_server.master_key and proxy_server.master_key != voice_key
            assert proxy_server.prisma_client is None
            assert [row["model_name"] for row in proxy_server.llm_model_list] == [MODEL]
            assert proxy_server.llm_model_list[0]["litellm_params"]["chatgpt_auth_profile"] == "staticduo"
            assert proxy_server.user_custom_auth is not None

            body: Final = {"sdp": "v=0\r\n", "session": {"model": MODEL}}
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
                nested: Final = {**body, "session": {"model": MODEL, field: "other"}}
                assert client.post("/v1/live", headers=auth, json=nested).status_code == 401
            signal.assert_not_called()

            response: Final = client.post(
                "/v1/live",
                headers={**auth, "x-litellm-api-key": "ignored-alternate-header"},
                files={"sdp": (None, body["sdp"]), "session": (None, json.dumps(body["session"]), "application/json")},
            )
            assert response.status_code == 201, response.text
            assert response.text == "v=0\r\ns=answer\r\n"
            location: Final = response.headers["location"]
            assert location.startswith("/v1/live/rtc_litellm_") and "rtc_stub" not in location
            signal.assert_called_once()
            supervise.assert_awaited_once()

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
            connect.assert_not_called()

            with client.websocket_connect(location, headers=auth) as websocket:
                websocket.send_json({"type": "response.create"})
                assert websocket.receive_json()["delta"] == "stub"
            connect.assert_called_once()
        finally:
            assert client.portal is not None
            client.portal.call(handler.client.aclose)
