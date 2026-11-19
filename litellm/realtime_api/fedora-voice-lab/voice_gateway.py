import json
import os
import re
import secrets
import time
from collections.abc import Mapping, Sequence
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path
from typing import TYPE_CHECKING, Final
from urllib.parse import parse_qsl

from existing_call_transport import ExistingCallAuthorization, is_provider_call_id, relay_existing_call
from pydantic import JsonValue, TypeAdapter, ValidationError
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocket

if TYPE_CHECKING:
    from litellm.proxy._types import UserAPIKeyAuth

_CALL: Final = re.compile(rb"/v1/live/rtc_litellm_[A-Za-z0-9_-]+")
_LIVE_PREFIX: Final = "/v1/live/"
MODEL: Final = "chatgpt-staticduo/gpt-live-1.1-codex"
VOICE_USER_ID: Final = "staticduo"
_JSON_OBJECT: Final = TypeAdapter(Mapping[str, JsonValue])
_JSON_VALUE: Final = TypeAdapter[JsonValue](JsonValue)
_HEADERS: Final = TypeAdapter(Sequence[tuple[bytes, bytes]])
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


def scope_fields(scope: Scope) -> Mapping[str, object]:
    return scope


class VoiceGateway:
    def __init__(
        self, backend: ASGIApp, client_key: str, profile_file: Path, identity_pin: str, *, allow_existing_calls: bool
    ) -> None:
        if not re.fullmatch(r"sk-[A-Za-z0-9_-]{32,}", client_key):
            raise ValueError("Expected a randomly generated voice key")
        self.backend = backend
        self.client_auth = f"Bearer {client_key}".encode()
        self.profile_file = profile_file
        self.identity_pin = identity_pin
        self.allow_existing_calls = allow_existing_calls

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        fields: Final = scope_fields(scope)
        protocol: Final[object] = fields["type"]
        if protocol == "lifespan":
            await self.backend(scope, receive, send)
            return
        if not isinstance(protocol, str) or protocol not in ("http", "websocket"):
            return
        raw_path: Final[object] = fields.get("raw_path", b"")
        path: Final[object] = fields.get("path", "")
        if not isinstance(raw_path, bytes) or not isinstance(path, str):
            await self.deny(protocol, scope, receive, send, 404)
            return
        canonical: Final = raw_path == path.encode("utf-8") and not fields.get("root_path")
        offer: Final = protocol == "http" and raw_path == b"/v1/live" and fields.get("method") == "POST"
        sideband: Final = protocol == "websocket" and _CALL.fullmatch(raw_path) is not None
        call_id: Final = path.removeprefix(_LIVE_PREFIX) if path.startswith(_LIVE_PREFIX) else ""
        existing: Final = protocol == "websocket" and self.allow_existing_calls and is_provider_call_id(call_id)
        query: Final[object] = fields.get("query_string", b"")
        allowed: Final = offer or ((sideband or existing) and query == b"")
        if not canonical or not allowed:
            await self.deny(protocol, scope, receive, send, 404)
            return
        if not isinstance(query, bytes):
            await self.deny(protocol, scope, receive, send, 400)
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
        inbound: Final = _HEADERS.validate_python(fields["headers"], strict=True)
        auth: Final = tuple(value for name, value in inbound if name == b"authorization")
        if len(auth) != 1 or not compare_digest(auth[0], self.client_auth):
            await self.deny(protocol, scope, receive, send, 401)
            return
        identity: Final = read_voice_identity(self.profile_file, self.identity_pin)
        if identity is None:
            await self.deny(protocol, scope, receive, send, 503)
            return
        if existing:
            access_token, account_id = identity
            await relay_existing_call(
                WebSocket(scope, receive, send), ExistingCallAuthorization(call_id, access_token, account_id)
            )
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
            session: Final[JsonValue] = (
                _JSON_VALUE.validate_json(str((await request.form()).get("session", "{}")))
                if media_type == "multipart/form-data"
                else _JSON_OBJECT.validate_python(await request.json()).get("session")
            )
        except (AttributeError, ValueError) as exc:
            raise HTTPException(400, "Invalid voice session") from exc
        if not isinstance(session, dict) or session.get("model") != MODEL:
            raise HTTPException(403, "Voice key is limited to the configured model")
        if has_profile_override(session):
            raise HTTPException(400, "The proxy selects the voice profile")
    return UserAPIKeyAuth(api_key=key, user_id=VOICE_USER_ID, user_role=LitellmUserRoles.INTERNAL_USER, models=[MODEL])


def has_profile_override(value: JsonValue) -> bool:
    if isinstance(value, dict):
        return any(key in _PROFILE_FIELDS or has_profile_override(child) for key, child in value.items())
    return isinstance(value, list) and any(map(has_profile_override, value))


def read_voice_identity(profile_file: Path, expected: str) -> tuple[str, str] | None:
    from litellm.llms.chatgpt.common_utils import OPENAI_AUTH_CLAIM_KEY, decode_jwt_claims
    from litellm.llms.chatgpt.oauth_engine import TOKEN_EXPIRY_SKEW_SECONDS

    try:
        record: Final = _JSON_OBJECT.validate_json(profile_file.read_bytes())
    except (OSError, ValidationError):
        return None
    token: Final = record.get("access_token")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", token):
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


def create_app() -> VoiceGateway:
    if "LITELLM_MASTER_KEY" in os.environ or "DATABASE_URL" in os.environ:
        raise RuntimeError("The voice lab requires a dedicated environment without an admin key or database")
    if not re.fullmatch(r"[A-Za-z0-9_-]{40,}", os.environ.get("LITELLM_SALT_KEY", "")):
        raise RuntimeError("Expected a dedicated random call handle signing salt")
    selection: Final = os.environ.get("VOICE_GATEWAY_PROFILE")
    if selection not in ("nas-default", "fedora-staticduo"):
        raise RuntimeError("Set VOICE_GATEWAY_PROFILE to nas-default or fedora-staticduo")
    pin: Final = os.environ.get("VOICE_GATEWAY_IDENTITY_SHA256", "")
    if not re.fullmatch(r"[0-9a-f]{64}", pin):
        raise RuntimeError("Expected a SHA-256 pin for the dedicated voice OAuth identity")
    auth_dir: Final = Path(os.environ["CHATGPT_TOKEN_DIR"])
    filename: Final = "auth.json" if selection == "nas-default" else "staticduo.json"
    voice_auth: Final = auth_dir / filename
    private_dir: Final = not (
        not auth_dir.is_absolute()
        or auth_dir.is_symlink()
        or not auth_dir.is_dir()
        or auth_dir.stat().st_mode & 0o777 != 0o700
    )
    profile_file: Final = voice_auth.is_file() and not voice_auth.is_symlink()
    if not private_dir or not profile_file:
        raise RuntimeError("Expected a private credential directory containing only the dedicated voice profile")
    profile_stat: Final = voice_auth.stat()
    private_profile: Final = profile_stat.st_nlink == 1 and profile_stat.st_mode & 0o777 == 0o600
    only_profile: Final = all(path.name in (filename, f"{filename}.lock") for path in auth_dir.iterdir())
    if not private_profile or not only_profile:
        raise RuntimeError("Expected a private credential directory containing only the dedicated voice profile")
    if read_voice_identity(voice_auth, pin) is None:
        raise RuntimeError("Voice OAuth identity could not be verified")
    existing_calls: Final = os.environ.get("VOICE_GATEWAY_EXISTING_CALLS", "false")
    if existing_calls not in ("true", "false"):
        raise RuntimeError("Set VOICE_GATEWAY_EXISTING_CALLS to true or false")
    os.environ["CONFIG_FILE_PATH"] = str(Path(__file__).with_name("voice-models.yaml").resolve())
    os.environ.pop("CHATGPT_API_BASE", None)
    os.environ.pop("OPENAI_CHATGPT_API_BASE", None)
    os.environ["CHATGPT_AUTH_FILE"] = "auth.json" if selection == "nas-default" else "no-default-profile.json"
    if selection == "nas-default":
        os.environ.pop("VOICE_GATEWAY_ROUTER_PROFILE", None)
    else:
        os.environ["VOICE_GATEWAY_ROUTER_PROFILE"] = VOICE_USER_ID
    os.environ["STATICDUO_AUTH_READ_ONLY"] = "true"
    os.environ["LITELLM_MASTER_KEY"] = "sk-" + secrets.token_hex(32)
    from litellm.proxy.proxy_server import app

    return VoiceGateway(
        app, os.environ["VOICE_GATEWAY_KEY"], voice_auth, pin, allow_existing_calls=existing_calls == "true"
    )
