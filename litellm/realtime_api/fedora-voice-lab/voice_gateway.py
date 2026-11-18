import json
import os
import re
import secrets
from hmac import compare_digest
from pathlib import Path
from typing import TYPE_CHECKING, Final
from urllib.parse import parse_qsl

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocket

if TYPE_CHECKING:
    from litellm.proxy._types import UserAPIKeyAuth

_CALL: Final = re.compile(rb"/v1/live/rtc_litellm_[A-Za-z0-9_-]+")
MODEL: Final = "chatgpt-staticduo/gpt-live-1.1-codex"
_OFFER_QUERY: Final = frozenset((("intent", "quicksilver"), ("architecture", "avas")))
_PROFILE_FIELDS: Final = frozenset(("chatgpt_auth_profile", "chatgpt_token_dir", "chatgpt_auth_file"))
_FORWARDED_HEADERS: Final = frozenset(
    (
        b"content-type",
        b"content-length",
        b"host",
        b"openai-alpha",
        b"openai-beta",
        b"x-session-id",
        b"x-oai-attestation",
    )
)


class VoiceGateway:
    def __init__(self, backend: ASGIApp, client_key: str) -> None:
        if not re.fullmatch(r"sk-[A-Za-z0-9_-]{32,}", client_key):
            raise ValueError("Expected a randomly generated voice key")
        self.backend = backend
        self.client_auth = f"Bearer {client_key}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        protocol: Final = scope["type"]
        if protocol == "lifespan":
            await self.backend(scope, receive, send)
            return
        raw_path: Final = scope.get("raw_path", b"")
        path: Final = scope.get("path", "")
        canonical: Final = raw_path == path.encode("utf-8") and not scope.get("root_path")
        offer: Final = protocol == "http" and raw_path == b"/v1/live" and scope["method"] == "POST"
        sideband: Final = protocol == "websocket" and _CALL.fullmatch(raw_path) is not None
        query: Final = scope.get("query_string", b"")
        if not canonical or not (offer or sideband) or (sideband and query):
            await self.deny(protocol, scope, receive, send, 404)
            return
        if query:
            try:
                params: Final = parse_qsl(query.decode("ascii"), strict_parsing=True, max_num_fields=2)
            except (ValueError, UnicodeDecodeError):
                await self.deny(protocol, scope, receive, send, 400)
                return
            if len(params) != 2 or frozenset(params) != _OFFER_QUERY:
                await self.deny(protocol, scope, receive, send, 400)
                return
        inbound: Final = tuple(scope["headers"])
        auth: Final = tuple(value for name, value in inbound if name == b"authorization")
        if len(auth) != 1 or not compare_digest(auth[0], self.client_auth):
            await self.deny(protocol, scope, receive, send, 401)
            return
        filtered: Final = tuple((name, value) for name, value in inbound if name in _FORWARDED_HEADERS)
        await self.backend({**scope, "headers": (*filtered, (b"authorization", auth[0]))}, receive, send)

    @staticmethod
    async def deny(protocol: str, scope: Scope, receive: Receive, send: Send, status: int) -> None:
        if protocol == "websocket":
            await WebSocket(scope, receive, send).close(code=1008)
        elif protocol == "http":
            await PlainTextResponse("Voice gateway request denied", status_code=status)(scope, receive, send)


async def authenticate(request: Request, api_key: str) -> "UserAPIKeyAuth":
    from litellm.proxy._types import LitellmUserRoles, UserAPIKeyAuth

    key: Final = os.environ["VOICE_GATEWAY_KEY"]
    path: Final = request.url.path
    if not compare_digest(api_key.encode(), key.encode()):
        raise HTTPException(401, "Invalid voice key")
    if path != "/v1/live" and _CALL.fullmatch(path.encode()) is None:
        raise HTTPException(403, "Voice key is limited to Codex signaling and sideband")
    if path == "/v1/live":
        try:
            media_type: Final = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            session: Final = (
                json.loads(str((await request.form()).get("session", "{}")))
                if media_type == "multipart/form-data"
                else (await request.json()).get("session")
            )
        except (AttributeError, ValueError) as exc:
            raise HTTPException(400, "Invalid voice session") from exc
        if not isinstance(session, dict) or session.get("model") != MODEL:
            raise HTTPException(403, "Voice key is limited to the configured model")
        if has_profile_override(session):
            raise HTTPException(400, "The proxy selects the voice profile")
    return UserAPIKeyAuth(api_key=key, user_role=LitellmUserRoles.INTERNAL_USER, models=[MODEL])


def has_profile_override(value: object) -> bool:
    if isinstance(value, dict):
        return any(key in _PROFILE_FIELDS or has_profile_override(child) for key, child in value.items())
    return isinstance(value, list) and any(map(has_profile_override, value))


def create_app() -> VoiceGateway:
    if "LITELLM_MASTER_KEY" in os.environ or "DATABASE_URL" in os.environ:
        raise RuntimeError("The voice lab requires a dedicated environment without an admin key or database")
    if not re.fullmatch(r"[A-Za-z0-9_-]{40,}", os.environ.get("LITELLM_SALT_KEY", "")):
        raise RuntimeError("Expected a dedicated random call handle signing salt")
    auth_dir: Final = Path(os.environ["CHATGPT_TOKEN_DIR"])
    voice_auth: Final = auth_dir / "staticduo.json"
    if (
        not auth_dir.is_absolute()
        or auth_dir.is_symlink()
        or voice_auth.is_symlink()
        or not voice_auth.is_file()
        or voice_auth.stat().st_nlink != 1
        or voice_auth.stat().st_mode & 0o777 != 0o600
        or any(path.name not in ("staticduo.json", "staticduo.json.lock") for path in auth_dir.iterdir())
    ):
        raise RuntimeError("Expected a private credential directory containing only the dedicated voice profile")
    os.environ["CONFIG_FILE_PATH"] = str(Path(__file__).with_name("voice-models.yaml").resolve())
    os.environ["CHATGPT_AUTH_FILE"] = "no-default-profile.json"
    os.environ["LITELLM_MASTER_KEY"] = "sk-" + secrets.token_hex(32)
    from litellm.proxy.proxy_server import app

    return VoiceGateway(app, os.environ["VOICE_GATEWAY_KEY"])
