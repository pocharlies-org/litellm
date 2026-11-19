# Private Codex voice lab

This lab starts a separate LiteLLM app with exactly one deployment, `chatgpt-staticduo/gpt-live-1.1-codex`. It is an alternative to inserting a global alias in the existing Fedora proxy. It has its own credential directory, signing salt and non-admin client key. Its configuration has no database, account pool, model fallback or text models

Run only the `voice_gateway:create_app` ASGI factory. The outer app allows `POST /v1/live` for an SDP offer and a WebSocket attach at the proxy-issued `/v1/live/rtc_litellm_…` Location. Both require the single dedicated Bearer key. The app forwards that key unchanged to a LiteLLM auth hook that authenticates it as `staticduo` and grants access only to this alias. The mandatory startup master key is random per process and never supplied to either route. Ordinary responses, completions, and management routes are outside the allowlist

Set `VOICE_GATEWAY_EXISTING_CALLS=true` to also allow `GET /v1/live/{call_id}` as a WebSocket upgrade for existing Codex Live calls. This is a separate route in the private gateway. It checks the same dedicated key and OAuth identity pin, then connects to the fixed OpenAI Live endpoint with that profile. It relays events in both directions and closes the control connection on disconnect. It does not create or hang up the call, handle WebRTC audio, or use the proxy-created call lease and accounting pipeline. The operator is trusting holders of this dedicated key to supply IDs for calls they are allowed to control. An ID alone provides no proof of ownership, and an attached call is not a LiteLLM spend record

## Synthetic verification

From the worktree root with the checkout's proxy and test dependencies installed:

```bash
lab="$PWD/litellm/realtime_api/fedora-voice-lab"
PYTHONPATH="$PWD:$PWD/litellm/extensions/staticduo-litellm/src:$lab" \
  LITELLM_OFFLINE_MODE=true python -m pytest -q --disable-socket --allow-unix-socket \
  "$lab/test_voice_gateway.py" "$lab/test_existing_call_transport.py"
```

The tests start the actual LiteLLM app for both profile selections and exercise multipart SDP signaling and a sideband event round trip with stubbed OpenAI connections. They also exercise the separate ExistingCall relay and check that unrelated keys, a different pinned identity and invalid paths cannot use it. No OAuth exchange, device audio, or billing persistence is exercised

## Local-only launch after profile provisioning

After a separate approved OAuth login, provision a private credential snapshot with directory mode `0700` and file mode `0600`. Set `VOICE_GATEWAY_PROFILE=fedora-staticduo` for the named `staticduo.json` profile, or `VOICE_GATEWAY_PROFILE=nas-default` for the NAS default `auth.json` mapping. Both choices use a dedicated copy of the same intended account. The lab refuses to start without an explicit choice, and neither choice retries with another account

Set `VOICE_GATEWAY_IDENTITY_SHA256` from the known expected identity using the SHA-256 hex digest of Python's `json.dumps((account_id, user_id), separators=(",", ":")).encode()`. Use the ChatGPT OAuth `chatgpt_account_id` and `chatgpt_user_id` values of a separately verified login. The lab compares the pin with the identity claims in the access token from its private snapshot and requires the stored account selection to agree. Keep the IDs and credential out of logs and source. The pin is a local check of an operator provisioned OAuth snapshot. OpenAI authenticates the access token when it receives the request

Mount the snapshot read only, keep it unchanged while the process runs, and reprovision it before restarting when the access token expires. The lab performs no OAuth refresh. Keep the production profile directory and service account separate from the lab. Keep the voice key and call signing salt in the isolated service environment. Generate the voice key with `sk-` plus at least 32 random bytes encoded as URL-safe base64, and use a separate random salt

Use a dedicated runtime directory with mode `0700` and a clean environment. Set `VOICE_RUNTIME_DIR`, `CHATGPT_TOKEN_DIR`, `VOICE_GATEWAY_KEY`, `LITELLM_SALT_KEY`, `VOICE_GATEWAY_PROFILE` and `VOICE_GATEWAY_IDENTITY_SHA256` before launch. Keep global credentials, the proxy database URL and production environment files out of this environment. Launch the process on its private Unix socket:

```bash
lab="$PWD/litellm/realtime_api/fedora-voice-lab"
(umask 077
 PYTHONPATH="$PWD:$PWD/litellm/extensions/staticduo-litellm/src:$lab" \
   LITELLM_OFFLINE_MODE=true python -m uvicorn voice_gateway:create_app --factory \
   --uds "$VOICE_RUNTIME_DIR/voice.sock" --lifespan on --no-proxy-headers --no-access-log \
   --ws websockets --ws-max-size 1048576 --ws-max-queue 4)
```

## Codex client requirements

For the Codex app-server's V3 `Webrtc` flow, the inspected client supports separate HTTP offer and sideband base URLs and a voice model override. It consumes the call ID from the signaling response's Location and appends it to the sideband path. However, that client derives authorization headers for both transports from the active model provider, which also supplies the backing text requests. A dedicated voice key therefore needs explicit support for a separate voice credential or a trusted private connector that holds the voice key and authenticates its callers separately. The Unix socket above is not a Codex HTTP URL by itself. Do not point the production Codex text provider at this lab or share the text key with this service

For `ExistingCall`, the app already negotiated the call and sends the original provider call ID to the app-server. This gateway supports the Codex V3 Live sideband, `/v1/live/{call_id}`. The client needs to route that sideband to the private gateway and authenticate there with its dedicated credential. An override for the sideband URL changes the destination, but the inspected app-server still gets its authentication headers from the configured model provider. A client that cannot supply the separate credential would need an authenticated private connector or client support. The shared LiteLLM proxy retains its signed call handle requirement
