from typing import Final
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["/live", "/v1/live", "/openai/v1/live"])
@pytest.mark.parametrize(
    ("method", "suffix"),
    [
        ("POST", ""),
        ("POST", "/opaque/fork"),
        ("POST", "/opaque/accept"),
        ("POST", "/opaque/reject"),
        ("POST", "/opaque/refer"),
        ("POST", "/opaque/hangup"),
        ("GET", "/opaque/content"),
    ],
)
async def test_public_live_http_routes_reach_live_auth_before_generic_passthrough(monkeypatch, prefix, method, suffix):
    from litellm.proxy import proxy_server
    from litellm.proxy.realtime_endpoints import live

    authenticate = AsyncMock(side_effect=HTTPException(401, "Live authentication required"))
    monkeypatch.setattr(live, "_auth", authenticate)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=proxy_server.app), base_url="http://proxy"
    ) as client:
        response = await client.request(
            method,
            prefix + "/sessions" + suffix,
            json={"session": {"model": "voice"}, "transport": {"type": "webrtc", "sdp": "offer"}},
        )
    assert response.status_code == 401
    assert "Live authentication required" in response.text
    authenticate.assert_awaited_once()


@pytest.mark.parametrize("prefix", ["/live", "/v1/live", "/openai/v1/live"])
def test_public_live_session_websocket_authenticates_and_expects_session_start(
    monkeypatch: pytest.MonkeyPatch, prefix: str
) -> None:
    from litellm.proxy import proxy_server

    master_key: Final = "sk-live-route-registration-test-master-key"
    monkeypatch.setattr(proxy_server, "master_key", master_key)
    monkeypatch.setattr(proxy_server, "general_settings", {})
    client: Final = TestClient(proxy_server.app)
    path: Final = f"{prefix}/sessions"

    with pytest.raises(WebSocketDisconnect) as unauthenticated:
        with client.websocket_connect(path, headers={"authorization": "Bearer invalid"}):
            pytest.fail("Live session accepted an invalid key")
    assert unauthenticated.value.code == 1008

    with client.websocket_connect(path, headers={"authorization": f"Bearer {master_key}"}) as websocket:
        websocket.send_json({"type": "session.update"})
        assert websocket.receive_json() == {
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": "First message must be a session.start JSON object with a non-empty session.model.",
                "code": "invalid_session_start",
            },
        }
        with pytest.raises(WebSocketDisconnect) as rejected:
            websocket.receive_text()
    assert rejected.value.code == 1008


@pytest.mark.parametrize("prefix", ["/live", "/v1/live", "/openai/v1/live"])
@pytest.mark.parametrize("suffix", ["/opaque/attach", "/opaque/fork"])
def test_public_live_websockets_reach_live_auth_before_legacy_sideband(monkeypatch, prefix, suffix):
    from litellm.proxy import proxy_server
    from litellm.proxy.realtime_endpoints import live

    authenticate = AsyncMock(side_effect=HTTPException(403, "Live authentication rejected"))
    monkeypatch.setattr(live, "_auth", authenticate)
    monkeypatch.setattr(proxy_server, "general_settings", {})
    # TestClient runs the proxy lifespan, and the boot check refuses a weak or unset master key
    # before the app serves anything. Set a safe key here instead of relying on the ambient one, so
    # the request really reaches the routes: with a key in place the legacy sideband dependency
    # would reject the "Bearer test" header, so awaiting _auth still proves which auth ran first.
    monkeypatch.setenv("LITELLM_MASTER_KEY", "sk-live-route-registration-test-master-key")
    # A previous proxy test may leave the module scheduler bound to a closed loop.
    monkeypatch.setattr(proxy_server, "scheduler", None)
    with TestClient(proxy_server.app) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(prefix + "/sessions" + suffix, headers={"authorization": "Bearer test"}):
                pass
    authenticate.assert_awaited_once()
