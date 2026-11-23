import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Final

import pytest
from starlette.types import Message, Scope
from starlette.websockets import WebSocket
from websockets.asyncio.client import connect
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosedError, InvalidStatus
from websockets.frames import Close
from websockets.http11 import Response

from litellm.realtime_api import existing_call_transport as transport

_AUTHORIZATION: Final = transport.ExistingCallAuthorization("rtc_approved", "token.synthetic.signature", "account-abc")


class ASGISocket:
    def __init__(self, *, supports_denial: bool = True) -> None:
        self.inbound: asyncio.Queue[Message] = asyncio.Queue(maxsize=2)
        self.outbound: asyncio.Queue[Message] = asyncio.Queue(maxsize=3)
        self.inbound.put_nowait({"type": "websocket.connect"})
        scope: Final[Scope] = {
            "type": "websocket",
            "extensions": {"websocket.http.response": {}} if supports_denial else {},
        }
        self.socket = WebSocket(scope, self.inbound.get, self.outbound.put)

    async def receive(self) -> Message:
        return await asyncio.wait_for(self.outbound.get(), 1)


class ProviderSocket:
    def __init__(self) -> None:
        self.inbound: asyncio.Queue[str | bytes | Exception] = asyncio.Queue(maxsize=2)
        self.outbound: asyncio.Queue[str | bytes] = asyncio.Queue(maxsize=1)
        self.connected = asyncio.Event()
        self.closed = asyncio.Event()

    async def recv(self) -> str | bytes:
        frame: Final = await self.inbound.get()
        if isinstance(frame, Exception):
            raise frame
        return frame

    async def send(self, frame: str | bytes) -> None:
        await self.outbound.put(frame)

    async def __aiter__(self) -> AsyncGenerator[str | bytes]:
        while True:
            yield await self.recv()

    @asynccontextmanager
    async def open(self, authorization: transport.ExistingCallAuthorization) -> AsyncGenerator["ProviderSocket"]:
        assert authorization == _AUTHORIZATION
        self.connected.set()
        try:
            yield self
        finally:
            self.closed.set()


@pytest.mark.asyncio
async def test_handshake_precedes_accept_without_provider_frames_and_disconnect_releases_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client: Final = ASGISocket()
    provider: Final = ProviderSocket()
    handshake_pending: Final = asyncio.Event()
    handshake_finished: Final = asyncio.Event()

    @asynccontextmanager
    async def open_provider(authorization: transport.ExistingCallAuthorization) -> AsyncGenerator[ProviderSocket]:
        handshake_pending.set()
        await handshake_finished.wait()
        async with provider.open(authorization) as socket:
            yield socket

    monkeypatch.setattr(transport, "_open_provider", open_provider)
    relay: Final = asyncio.create_task(transport.relay_existing_call(client.socket, _AUTHORIZATION))
    await asyncio.wait_for(handshake_pending.wait(), 1)
    assert client.outbound.empty()

    handshake_finished.set()
    assert await client.receive() == {"type": "websocket.accept", "subprotocol": None, "headers": []}

    client.inbound.put_nowait({"type": "websocket.receive", "text": '{"type":"response.create"}'})
    assert await asyncio.wait_for(provider.outbound.get(), 1) == '{"type":"response.create"}'
    provider.inbound.put_nowait(b"payload")
    assert await client.receive() == {"type": "websocket.send", "bytes": b"payload"}

    client.inbound.put_nowait({"type": "websocket.disconnect", "code": 1000})
    await asyncio.wait_for(relay, 1)
    assert provider.closed.is_set()
    assert client.outbound.empty()
    assert provider.outbound.empty()


@pytest.mark.asyncio
async def test_disconnect_during_upstream_handshake_aborts_provider_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    client: Final = ASGISocket()
    handshake_pending: Final = asyncio.Event()
    socket_aborted: Final = asyncio.Event()

    async def handshake(headers: tuple[tuple[str, str], ...], user_agent: str | None) -> None:
        handshake_pending.set()
        await asyncio.Future[None]()

    async def create_connection(connection: connect) -> SimpleNamespace:
        return SimpleNamespace(transport=SimpleNamespace(abort=socket_aborted.set), handshake=handshake)

    monkeypatch.setattr(connect, "create_connection", create_connection)
    relay: Final = asyncio.create_task(transport.relay_existing_call(client.socket, _AUTHORIZATION))
    await asyncio.wait_for(handshake_pending.wait(), 1)
    client.inbound.put_nowait({"type": "websocket.disconnect", "code": 1006})

    await asyncio.wait_for(relay, 1)

    assert socket_aborted.is_set()
    assert client.outbound.empty()


@pytest.mark.asyncio
async def test_provider_failure_cancels_blocked_client_and_hides_close_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    client: Final = ASGISocket()
    provider: Final = ProviderSocket()
    error_event: Final = '{"type":"error","message":"provider-auth-rejection"}'
    monkeypatch.setattr(transport, "_open_provider", provider.open)
    provider.inbound.put_nowait(error_event)
    provider.inbound.put_nowait(ConnectionClosedError(Close(4001, "provider-sensitive"), None))

    await asyncio.wait_for(transport.relay_existing_call(client.socket, _AUTHORIZATION), 1)

    assert (await client.receive())["type"] == "websocket.accept"
    assert await client.receive() == {"type": "websocket.send", "text": error_event}
    assert await client.receive() == {"type": "websocket.close", "code": 1011, "reason": ""}
    assert provider.closed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("call_id", ("rtc_foo/bar", "rtc_foo?model=other", "rtc_litellm_handle"))
async def test_unsafe_call_id_is_rejected_before_dial(monkeypatch: pytest.MonkeyPatch, call_id: str) -> None:
    client: Final = ASGISocket()
    provider: Final = ProviderSocket()
    monkeypatch.setattr(transport, "_open_provider", provider.open)
    authorization: Final = transport.ExistingCallAuthorization(call_id, "token.synthetic.signature", "account-abc")

    await asyncio.wait_for(transport.relay_existing_call(client.socket, authorization), 1)

    assert await client.receive() == {"type": "websocket.close", "code": 1008, "reason": ""}
    assert not provider.connected.is_set()


@pytest.mark.asyncio
async def test_relay_stops_at_message_size_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    client: Final = ASGISocket()
    provider: Final = ProviderSocket()
    monkeypatch.setattr(transport, "_open_provider", provider.open)
    client.inbound.put_nowait({"type": "websocket.receive", "bytes": b"x" * (1024 * 1024 + 1)})

    await asyncio.wait_for(transport.relay_existing_call(client.socket, _AUTHORIZATION), 1)

    assert (await client.receive())["type"] == "websocket.accept"
    assert await client.receive() == {"type": "websocket.close", "code": 1009, "reason": ""}
    assert provider.closed.is_set()
    assert provider.outbound.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "supports_denial"), ((302, True), (404, True), (410, True), (404, False)))
async def test_handshake_refusal_and_redirect_never_expose_credentials(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, status: int, supports_denial: bool
) -> None:
    client: Final = ASGISocket(supports_denial=supports_denial)
    attempted: Final = asyncio.Event()

    async def handshake(headers: tuple[tuple[str, str], ...], user_agent: str | None) -> None:
        assert dict(headers) == {
            "Authorization": "Bearer token.synthetic.signature",
            "ChatGPT-Account-Id": "account-abc",
            "OpenAI-Alpha": "quicksilver=v2",
        }
        raise InvalidStatus(Response(status, "provider-sensitive", Headers((("Location", "wss://other.invalid"),))))

    async def create_connection(connection: connect) -> SimpleNamespace:
        assert not attempted.is_set()
        attempted.set()
        assert connection.uri == "wss://api.openai.com/v1/live/rtc_approved"
        assert connection.proxy is None
        assert not connection.logger.isEnabledFor(logging.DEBUG)
        return SimpleNamespace(transport=SimpleNamespace(abort=lambda: None), handshake=handshake)

    monkeypatch.setattr(connect, "create_connection", create_connection)
    with caplog.at_level(logging.DEBUG):
        await asyncio.wait_for(transport.relay_existing_call(client.socket, _AUTHORIZATION), 1)

    result: Final = await client.receive()
    if status in (404, 410) and supports_denial:
        assert result["type"] == "websocket.http.response.start"
        assert result["status"] == status
        assert await client.receive() == {"type": "websocket.http.response.body", "body": b"Voice call unavailable"}
    else:
        assert result == {"type": "websocket.close", "code": 1011 if status == 302 else 1008, "reason": ""}
    assert client.outbound.empty()
    assert "token.synthetic.signature" not in caplog.text
    assert "provider-sensitive" not in caplog.text
