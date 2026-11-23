# Fork environment variables

## Codex Voice attachment

These settings apply to the external WebSocket endpoint for attaching to an existing Codex Voice call. The standard LiteLLM authorization and model policies still apply.

| Variable | Behavior |
| --- | --- |
| `LITELLM_CODEX_VOICE_KEY_SHA256` | Lowercase, 64-character SHA-256 digest of the exact LiteLLM virtual key sent as the Bearer credential. The endpoint also verifies that the key belongs to the configured owner. Unset or invalid digests deny attachment. Supply the digest, not the key. |
| `LITELLM_CODEX_VOICE_IDENTITY_SHA256` | Lowercase, 64-character SHA-256 digest of the UTF-8 compact JSON array of the ChatGPT account ID and user ID, in that order. The endpoint matches the digest against the selected profile's token claims. Unset or malformed digests deny attachment. |
| `LITELLM_CODEX_VOICE_OWNER_ID` | LiteLLM user ID that must exactly match the authenticated virtual key's owner. If unset, the endpoint uses the fork's built-in owner. An explicitly blank value denies attachment. |
| `LITELLM_CODEX_VOICE_PROFILE` | Selects the existing ChatGPT OAuth profile file under `CHATGPT_TOKEN_DIR`. The endpoint recognizes `nas-default` for `auth.json` and `fedora-staticduo` for `staticduo.json`. There is no default; unset or unsupported values deny attachment. |

## Loopback OAuth relay

These variables configure LiteLLM's receiving side of the relay. They do not select an end user's OAuth grant.

| Variable | Behavior |
| --- | --- |
| `LITELLM_LOOPBACK_OAUTH_LOG_KEY` | Optional HMAC key used to derive the short correlation ID from OAuth state. If unset, the code uses a fixed fallback. This setting does not authenticate the relay. |
| `LITELLM_LOOPBACK_OAUTH_RELAY_SECRET` | Shared Bearer credential for relay requests when no secret file is configured. LiteLLM rejects authentication when the configured secret is shorter than 32 characters. Keep the value in operator secret management. |
| `LITELLM_LOOPBACK_OAUTH_RELAY_SECRET_FILE` | Path to a UTF-8 file containing the shared relay credential. With a nonempty path, LiteLLM strips surrounding whitespace from the file contents and uses them instead of the environment secret. An unreadable, empty, or too-short file causes authentication to fail without falling back to the environment secret. |

## Admin UI

| Variable | Behavior |
| --- | --- |
| `LITELLM_UI_PUBLIC_URL` | Optional browser-facing HTTP or HTTPS origin for Admin UI login and Lens redirects when the UI is served separately from the proxy. Supply a hostname and optional port. An optional trailing slash is allowed. Do not include a path, user info, query, or fragment. LiteLLM uses the proxy base URL when this setting is unset or invalid. |
