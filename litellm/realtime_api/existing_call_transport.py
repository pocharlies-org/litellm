import asyncio
import json
import logging
import re
import time
from collections.abc import AsyncGenerator, Mapping
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass, field
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path
from typing import Final

from pydantic import JsonValue, TypeAdapter, ValidationError
from starlette.responses import PlainTextResponse
from starlette.types import Message
from starlette.websockets import WebSocket, WebSocketDisconnect
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosedOK, InvalidStatus, WebSocketException

_JSON_OBJECT: Final = TypeAdapter(Mapping[str, JsonValue])
_CALL_ID: Final = re.compile(r"rtc_[A-Za-z0-9_-]{1,192}")
_ACCOUNT_ID: Final = re.compile(r"[A-Za-z0-9_-]{1,128}")
_ACCESS_TOKEN: Final = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
_LIVE_ENDPOINT: Final = "wss://api.openai.com/v1/live"
_MAX_MESSAGE_BYTES: Final = 1024 * 1024
_IO_TIMEOUT_SECONDS: Final = 10
_MAX_RELAY_SECONDS: Final = 60 * 60
_PROVIDER_LOG: Final = logging.Logger(__name__, level=logging.CRITICAL + 1)


@dataclass(frozen=True, slots=True)
class ExistingCallAuthorization:
    call_id: str = field(repr=False)
    access_token: str = field(repr=False)
    account_id: str = field(repr=False)


class _DirectConnect(connect):
    def process_redirect(self, exc: Exception) -> Exception:
        return exc


def is_provider_call_id(call_id: str) -> bool:
    return _CALL_ID.fullmatch(call_id) is not None and not call_id.startswith("rtc_litellm_")


def read_voice_identity(profile_file: Path, expected: str) -> tuple[str, str] | None:
    from litellm.llms.chatgpt.common_utils import OPENAI_AUTH_CLAIM_KEY, decode_jwt_claims
    from litellm.llms.chatgpt.oauth_engine import TOKEN_EXPIRY_SKEW_SECONDS

    try:
        record: Final = _JSON_OBJECT.validate_json(profile_file.read_bytes())
    except (OSError, ValidationError):
        return None
    token: Final = record.get("access_token")
    if not isinstance(token, str) or len(token) > 8192 or not _ACCESS_TOKEN.fullmatch(token):
        return None
    token_claims: Final = decode_jwt_claims(token)
    expiry: Final = token_claims.get("exp")
    if type(expiry) is not int or expiry <= time.time() + TOKEN_EXPIRY_SKEW_SECONDS:
        return None
    claims: Final = token_claims.get(OPENAI_AUTH_CLAIM_KEY)
    if not isinstance(claims, dict):
        return None
    account_id: Final = claims.get("chatgpt_account_id")
    user_id: Final = claims.get("chatgpt_user_id")
    if not isinstance(account_id, str) or not isinstance(user_id, str):
        return None
    if not account_id or not user_id or record.get("account_id") != account_id:
        return None
    identity: Final = json.dumps((account_id, user_id), separators=(",", ":")).encode()
    return (token, account_id) if compare_digest(sha256(identity).hexdigest(), expected) else None


def _open_provider(authorization: ExistingCallAuthorization) -> _DirectConnect:
    return _DirectConnect(
        f"{_LIVE_ENDPOINT}/{authorization.call_id}",
        additional_headers=(
            ("Authorization", f"Bearer {authorization.access_token}"),
            ("ChatGPT-Account-Id", authorization.account_id),
            ("OpenAI-Alpha", "quicksilver=v2"),
        ),
        proxy=None,
        compression=None,
        logger=_PROVIDER_LOG,
        open_timeout=_IO_TIMEOUT_SECONDS,
        close_timeout=_IO_TIMEOUT_SECONDS,
        max_size=_MAX_MESSAGE_BYTES,
        max_queue=4,
    )


def _decode_client(message: Message) -> str | bytes | int | None:
    if message.get("type") == "websocket.disconnect":
        return None
    text: Final[object] = message.get("text")
    binary: Final[object] = message.get("bytes")
    if isinstance(text, str):
        return 1009 if len(text) > _MAX_MESSAGE_BYTES or len(text.encode()) > _MAX_MESSAGE_BYTES else text
    if isinstance(binary, bytes):
        return 1009 if len(binary) > _MAX_MESSAGE_BYTES else binary
    return 1003


async def _client_messages(client: WebSocket, first_message: asyncio.Task[Message]) -> AsyncGenerator[Message]:
    yield await first_message
    while True:
        yield await client.receive()


async def _client_to_provider(
    client: WebSocket, provider: ClientConnection, first_message: asyncio.Task[Message]
) -> int | None:
    async for message in _client_messages(client, first_message):
        if (frame := _decode_client(message)) is None or isinstance(frame, int):
            return frame
        await asyncio.wait_for(provider.send(frame), _IO_TIMEOUT_SECONDS)
    return None


async def _provider_to_client(client: WebSocket, provider: ClientConnection) -> int:
    async for message in provider:
        if isinstance(message, str):
            await asyncio.wait_for(client.send_text(message), _IO_TIMEOUT_SECONDS)
        else:
            await asyncio.wait_for(client.send_bytes(message), _IO_TIMEOUT_SECONDS)
    return 1000


async def _relay(client: WebSocket, provider: ClientConnection, first_message: asyncio.Task[Message]) -> int | None:
    to_provider: Final = asyncio.create_task(_client_to_provider(client, provider, first_message))
    to_client: Final = asyncio.create_task(_provider_to_client(client, provider))
    tasks: Final = (to_provider, to_client)
    try:
        done, _ = await asyncio.wait(tasks, timeout=_MAX_RELAY_SECONDS, return_when=asyncio.FIRST_COMPLETED)
        if to_provider in done:
            return to_provider.result()
        return to_client.result() if to_client in done else 1001
    finally:
        for task in tasks:
            _ = task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _close(client: WebSocket, code: int) -> None:
    with suppress(asyncio.TimeoutError, OSError, WebSocketDisconnect):
        await asyncio.wait_for(client.close(code=code), _IO_TIMEOUT_SECONDS)


async def _deny_unavailable_call(client: WebSocket, status: int) -> None:
    if "websocket.http.response" not in client.scope.get("extensions", {}):
        await _close(client, 1008)
        return
    with suppress(asyncio.TimeoutError, OSError, WebSocketDisconnect):
        await asyncio.wait_for(
            client.send_denial_response(PlainTextResponse("Voice call unavailable", status_code=status)),
            _IO_TIMEOUT_SECONDS,
        )


async def _attach(client: WebSocket, authorization: ExistingCallAuthorization) -> int | None:
    await asyncio.wait_for(client.receive(), _IO_TIMEOUT_SECONDS)
    async with AsyncExitStack() as stack:
        handshake: Final = asyncio.create_task(stack.enter_async_context(_open_provider(authorization)))
        first_message: Final = asyncio.create_task(client.receive())
        try:
            _ = await asyncio.wait((handshake, first_message), return_when=asyncio.FIRST_COMPLETED)
            if first_message.done() and first_message.result().get("type") == "websocket.disconnect":
                return None
            provider: Final = await handshake
            await asyncio.wait_for(client.accept(), _IO_TIMEOUT_SECONDS)
            return await _relay(client, provider, first_message)
        finally:
            _ = handshake.cancel()
            _ = first_message.cancel()
            await asyncio.gather(handshake, first_message, return_exceptions=True)


async def relay_existing_call(client: WebSocket, authorization: ExistingCallAuthorization) -> None:
    valid_token: Final = len(authorization.access_token) <= 8192 and _ACCESS_TOKEN.fullmatch(authorization.access_token)
    if (
        not is_provider_call_id(authorization.call_id)
        or not _ACCOUNT_ID.fullmatch(authorization.account_id)
        or not valid_token
    ):
        await _close(client, 1008)
        return

    try:
        code: Final = await _attach(client, authorization)
    except WebSocketDisconnect:
        return
    except ConnectionClosedOK:
        await _close(client, 1000)
        return
    except InvalidStatus as exc:
        if exc.response.status_code in (404, 410):
            await _deny_unavailable_call(client, exc.response.status_code)
        else:
            await _close(client, 1011)
        return
    except (asyncio.TimeoutError, OSError, WebSocketException):
        await _close(client, 1011)
        return
    if code is not None:
        await _close(client, code)
