import asyncio
import json
import os
import re
from collections.abc import Mapping
from hmac import compare_digest
from pathlib import Path
from typing import Final

from pydantic import TypeAdapter
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.types import Message
from starlette.websockets import WebSocket

from litellm._logging import verbose_proxy_logger
from litellm.proxy._types import UserAPIKeyAuth, hash_token
from litellm.proxy.auth.auth_checks import can_key_call_resolved_model
from litellm.proxy.auth.user_api_key_auth import get_websocket_api_key, user_api_key_auth_websocket_for_model
from litellm.proxy.hooks.parallel_request_limiter import (
    _PROXY_MaxParallelRequestsHandler,  # pyright: ignore[reportPrivateUsage]  # built-in limiter has no public alias
)
from litellm.proxy.hooks.parallel_request_limiter_v3 import (
    _PROXY_MaxParallelRequestsHandler_v3,  # pyright: ignore[reportPrivateUsage]  # built-in limiter has no public alias
    isolated_request_stash,
)
from litellm.proxy.realtime_endpoints.call_sessions import process_codex_request
from litellm.proxy.spend_tracking.budget_reservation import release_or_invalidate_budget_reservation
from litellm.realtime_api.existing_call_transport import (
    ExistingCallAuthorization,
    read_voice_identity,
    relay_existing_call,
)
from litellm.realtime_api.main import (
    _realtime_guardrail_configured,  # pyright: ignore[reportPrivateUsage]  # same guardrail admission as Live sessions
)

_MODEL: Final = "chatgpt-staticduo/gpt-live-1.1-codex"
_OWNER: Final = "staticduo"
_SHA256: Final = re.compile(r"[0-9a-f]{64}")
_METADATA: Final = TypeAdapter(Mapping[str, object])
_MODEL_LIST: Final = TypeAdapter[tuple[object, ...] | None](tuple[object, ...] | None)


def _matched_key(websocket: WebSocket, digest: str) -> bool:
    if not _SHA256.fullmatch(digest):
        return False
    authorization: Final = websocket.headers.getlist("authorization")
    if len(authorization) != 1 or not authorization[0].startswith("Bearer sk-"):
        return False
    key: Final = authorization[0].removeprefix("Bearer ")
    if not compare_digest(hash_token(key), digest):
        return False
    try:
        return get_websocket_api_key(websocket) == key
    except HTTPException:
        return False


def _authorized(auth: UserAPIKeyAuth, digest: str, owner: str) -> bool:
    return (
        auth.via_virtual_key
        and auth.user_id == owner
        and not auth.is_session_token
        and auth.jwt_claims is None  # pyright: ignore[reportUnknownMemberType]  # only presence of legacy claims matters
        and auth.impersonated_by is None
        and auth.api_key is not None
        and compare_digest(auth.api_key, digest)
    )


async def _relay_authorized(
    websocket: WebSocket, call_id: str, auth: UserAPIKeyAuth, profile_path: Path, pin: str
) -> None:
    from litellm.proxy import proxy_server as server

    await can_key_call_resolved_model(
        _MODEL,
        _MODEL_LIST.validate_python(
            server.llm_model_list  # pyright: ignore[reportUnknownMemberType]  # validated legacy model inventory
        ),
        auth,
        server.llm_router,
    )
    identity: Final = await asyncio.to_thread(read_voice_identity, profile_path, pin)
    if identity is None:
        await websocket.close(code=1011, reason="Voice account unavailable")
        return

    async def receive() -> Message:
        return {"type": "http.request", "body": json.dumps({"model": _MODEL}).encode()}

    request: Final = Request({**websocket.scope, "type": "http", "method": "GET"}, receive=receive)
    data: Final[dict[str, object]] = {  # mutable-ok: shared pre-call hooks enrich request data
        "model": _MODEL,
        "websocket": websocket,
    }
    limiter: Final = server.proxy_logging_obj.get_proxy_hook("parallel_request_limiter")
    if isinstance(limiter, _PROXY_MaxParallelRequestsHandler):
        limiter.begin_realtime_attachment(data)
    with isolated_request_stash():
        try:
            processed, _ = await process_codex_request(request, data, auth, _MODEL, "_arealtime")
            metadata: Final = _METADATA.validate_python(processed.get("litellm_metadata") or {})
            request_metadata: Final = _METADATA.validate_python(processed.get("metadata") or {})
            requested_guardrails: Final = any(
                source.get("guardrails") for source in (processed, metadata, request_metadata)
            )
            if processed.get("model") != _MODEL or requested_guardrails or _realtime_guardrail_configured(metadata):
                await websocket.close(code=1008, reason="Voice attachment not allowed by model policy")
                return
            token, account_id = identity
            await relay_existing_call(websocket, ExistingCallAuthorization(call_id, token, account_id))
        finally:
            if isinstance(limiter, (_PROXY_MaxParallelRequestsHandler, _PROXY_MaxParallelRequestsHandler_v3)):
                await limiter.async_release_realtime_attachment(data, auth)


async def external_live_sideband(websocket: WebSocket, call_id: str) -> None:
    digest: Final = os.getenv("LITELLM_CODEX_VOICE_KEY_SHA256", "")
    pin: Final = os.getenv("LITELLM_CODEX_VOICE_IDENTITY_SHA256", "")
    profile: Final = os.getenv("LITELLM_CODEX_VOICE_PROFILE")
    owner: Final = os.getenv("LITELLM_CODEX_VOICE_OWNER_ID", _OWNER)
    expected_path: Final = f"/v1/live/{call_id}".encode()
    canonical_path: Final = websocket.scope.get("raw_path", expected_path) == expected_path and not websocket.scope.get(
        "query_string"
    )
    configured_identity: Final = bool(owner.strip()) and _SHA256.fullmatch(pin) is not None
    configured_profile: Final = profile in ("nas-default", "fedora-staticduo")
    if not all((canonical_path, configured_profile, configured_identity)) or not _matched_key(websocket, digest):
        await websocket.close(code=1008, reason="Voice attachment not authorized")
        return
    auth_dir: Final = Path(os.getenv("CHATGPT_TOKEN_DIR", "~/.config/litellm/chatgpt")).expanduser()
    profile_path: Final = auth_dir / ("auth.json" if profile == "nas-default" else "staticduo.json")
    try:
        auth: Final = await user_api_key_auth_websocket_for_model(
            websocket, _MODEL, close_on_auth_error=False, pinned_live_model=_MODEL
        )
    except Exception:  # noqa: BLE001  # never expose credential or call information from auth errors
        await websocket.close(code=1008, reason="Voice attachment not authorized")
        return
    try:
        if not _authorized(auth, digest, owner):
            await websocket.close(code=1008, reason="Voice attachment not authorized")
            return
        await _relay_authorized(websocket, call_id, auth, profile_path, pin)
    except Exception:  # noqa: BLE001  # never include provider exceptions or call URLs in logs
        verbose_proxy_logger.warning("Codex external voice attachment failed")
        await websocket.close(code=1011, reason="Voice attachment unavailable")
    finally:
        await release_or_invalidate_budget_reservation(budget_reservation=auth.budget_reservation)
