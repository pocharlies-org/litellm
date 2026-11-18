import hashlib
import json
import os
import pathlib
import stat
import sys
import urllib.request
from typing import Final

ALIAS: Final = "chatgpt-staticduo/gpt-live-1.1-codex"
UPSTREAM: Final = "chatgpt/gpt-live-1.1-codex"
PROFILE: Final = "staticduo"
DEPLOYMENT_ID: Final = "88ea6822-b929-4ef4-93d1-2d85762b6093"
PAYLOAD: Final = {
    "model_name": ALIAS,
    "litellm_params": {"model": UPSTREAM, "chatgpt_auth_profile": PROFILE},
    "model_info": {"id": DEPLOYMENT_ID, "mode": "realtime"},
}
PROFILE_FIELDS: Final = frozenset(("chatgpt_auth_profile", "chatgpt_auth_file", "chatgpt_token_dir"))
ROUTING_FIELDS: Final = frozenset(
    (
        *PROFILE_FIELDS,
        "fallbacks",
        "default_fallbacks",
        "context_window_fallbacks",
        "content_policy_fallbacks",
        "model_group_alias",
        "model_alias_map",
        "chatgpt_profile_pool_model_groups",
        "routing_groups",
        "default_litellm_params",
    )
)


def require(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(message)


def contains_routing_reference(value: object) -> bool:
    if isinstance(value, dict):
        return any(
            (key in PROFILE_FIELDS and child is not None)
            or contains_routing_reference(key)
            or contains_routing_reference(child)
            for key, child in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(contains_routing_reference(item) for item in value)
    return isinstance(value, str) and any(marker in value for marker in (ALIAS, DEPLOYMENT_ID, "*"))


def main() -> None:
    import psycopg
    import yaml

    from litellm.proxy.common_utils.encrypt_decrypt_utils import decrypt_if_encrypted_with
    from litellm.types.router import Deployment

    key: Final = os.environ["LITELLM_MASTER_KEY"]
    salt: Final = os.getenv("LITELLM_SALT_KEY") or key
    require(os.getenv("STORE_MODEL_IN_DB", "").lower() == "true", "Expected database-backed model management")
    require(not os.getenv("LITELLM_CONFIG_BUCKET_NAME"), "Unexpected remote config source")
    config: Final = yaml.safe_load(pathlib.Path("/app/config.yaml").read_text())
    require(not config.get("model_list"), "Unexpected YAML model deployments")

    auth_dir: Final = pathlib.Path(os.environ["CHATGPT_TOKEN_DIR"])
    default_auth: Final = auth_dir / os.getenv("CHATGPT_AUTH_FILE", "auth.json")
    voice_auth: Final = auth_dir / f"{PROFILE}.json"
    require(default_auth.is_file() and default_auth.resolve() != voice_auth.resolve(), "Default account changed")
    require(not voice_auth.is_symlink(), "Voice credential path must not be a symlink")
    if voice_auth.exists():
        voice_stat: Final = voice_auth.stat()
        require(
            stat.S_ISREG(voice_stat.st_mode) and voice_stat.st_nlink == 1 and stat.S_IMODE(voice_stat.st_mode) == 0o600,
            "Voice credential must be a separate regular file with mode 0600",
        )
        require(os.access(voice_auth, os.R_OK | os.W_OK), "Proxy runtime cannot read and refresh the voice credential")

    with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=5) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        rows: Final = db.execute(
            'SELECT model_id, model_name, litellm_params, model_info, blocked FROM "LiteLLM_ProxyModelTable" '
            "ORDER BY model_id"
        ).fetchall()
        settings: Final = dict(
            db.execute(
                'SELECT param_name, param_value FROM "LiteLLM_Config" '
                "WHERE param_name IN ('router_settings', 'litellm_settings', 'general_settings')"
            ).fetchall()
        )
    routing: Final = tuple(
        {key: value for key, value in (source.get(section) or {}).items() if key in ROUTING_FIELDS}
        for source in (config, settings)
        for section in ("router_settings", "litellm_settings", "general_settings")
    )
    require(
        not any(map(contains_routing_reference, routing)), "Review routing: profile override or wildcard/alias match"
    )

    target: Final = tuple(row for row in rows if row[1] == ALIAS or row[0] == DEPLOYMENT_ID)
    require(len(target) <= 1, "Conflicting voice deployment rows")
    for model_id, name, params, _, _ in rows:
        require(
            not any(params.get(field) is not None for field in ("chatgpt_auth_file", "chatgpt_token_dir"))
            and not params.get("litellm_credential_name"),
            "Review deployment credential indirection before adding the profile",
        )
        require("*" not in name, "Review wildcard model groups before adding the profile")
        raw_profile: Final = params.get("chatgpt_auth_profile")
        profile: Final = decrypt_if_encrypted_with(raw_profile, salt) if isinstance(raw_profile, str) else None
        require(raw_profile is None or profile is not None, "Unknown stored profile format or signing key")
        require(model_id == DEPLOYMENT_ID or profile != PROFILE, "Another deployment uses the voice profile")
        extra_routing: Final = {field: params[field] for field in ROUTING_FIELDS - PROFILE_FIELDS if field in params}
        require(not contains_routing_reference(extra_routing), "Review deployment routing before adding the profile")

    request: Final = urllib.request.Request(
        "http://127.0.0.1:4000/model/info",
        headers={"Authorization": "Bearer " + key},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        active: Final = json.load(response)["data"]
    active_target: Final = tuple(
        row for row in active if row["model_name"] == ALIAS or row["model_info"]["id"] == DEPLOYMENT_ID
    )

    if target:
        model_id, name, params, info, blocked = target[0]
        expected: Final = Deployment.model_validate(PAYLOAD).litellm_params.model_dump(exclude_none=True)
        decoded: Final = {
            field: decrypt_if_encrypted_with(value, salt) if isinstance(value, str) else value
            for field, value in params.items()
            if value is not None
        }
        require(
            (model_id, name) == (DEPLOYMENT_ID, ALIAS)
            and decoded == expected
            and (info or {}).get("mode") == "realtime"
            and (info or {}).get("team_id") is None
            and blocked is False,
            "Deployment exists with unexpected configuration; do not overwrite it",
        )
        require(voice_auth.is_file(), "Configured deployment lacks its voice credential")
        require(
            len(active_target) == 1
            and active_target[0]["model_name"] == ALIAS
            and active_target[0]["model_info"]["id"] == DEPLOYMENT_ID
            and active_target[0]["litellm_params"]["model"] == UPSTREAM,
            "Database deployment and runtime route differ",
        )
    else:
        require(not active_target, "Runtime route exists without the expected database deployment")

    baseline: Final = (
        tuple(row for row in rows if row not in target),
        routing,
        config.get("router_settings"),
        settings.get("router_settings"),
    )
    digest: Final = hashlib.sha256(json.dumps(baseline, sort_keys=True).encode()).hexdigest()
    deployment_status: Final = "present and matching" if target else "absent"
    credential_status: Final = "file present (identity unverified)" if voice_auth.exists() else "missing"
    sys.stdout.write(
        f"Unrelated models and routing digest: {digest}\n"
        f"Voice deployment: {deployment_status}\n"
        f"Voice credential: {credential_status}\n"
    )


if __name__ == "__main__":
    if sys.argv[1:] == ["--payload"]:
        sys.stdout.write(json.dumps(PAYLOAD, indent=2) + "\n")
    elif sys.argv[1:]:
        raise SystemExit("Usage: fedora_voice_preflight.py [--payload]")
    else:
        try:
            main()
        except Exception as exc:
            raise SystemExit(f"Preflight could not complete ({type(exc).__name__})") from None
