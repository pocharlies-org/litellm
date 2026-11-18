# Private Codex voice lab

This lab starts a separate LiteLLM app with exactly one deployment, `chatgpt-staticduo/gpt-live-1.1-codex`. It is an alternative to inserting a global alias in the existing Fedora proxy. It has its own credential directory, signing salt and non-admin client key. Its configuration has no database, account pool, model fallback or text models

Run only the `voice_gateway:create_app` ASGI factory. The outer app allows `POST /v1/live` for an SDP offer and a WebSocket attach at the proxy-issued `/v1/live/rtc_litellm_…` Location. Both require the single dedicated Bearer key. The app forwards that key unchanged to a LiteLLM auth hook that grants access only to this alias. The mandatory startup master key is random per process and never supplied to either route. Ordinary responses, completions, management routes and other Live routes are outside the allowlist

## Synthetic verification

From the worktree root with the checkout's proxy and test dependencies installed:

```bash
lab="$PWD/litellm/realtime_api/fedora-voice-lab"
PYTHONPATH="$PWD:$PWD/litellm/extensions/staticduo-litellm/src:$lab" \
  LITELLM_OFFLINE_MODE=true python -m pytest -q --disable-socket --allow-unix-socket \
  "$lab/test_voice_gateway.py"
```

This starts the actual LiteLLM lifespan with the supplied YAML and auth hook. It verifies the single loaded deployment and performs multipart SDP signaling and a sideband event round trip in process. Both upstream transports are stubbed and observe the synthetic voice profile's token. The test denies text paths, management paths, a different model, unrelated keys, alternate auth, profile overrides, raw call IDs and tampered handles before upstream. It stubs call supervision. No network listener, OAuth, audio, billing or Linux filesystem isolation is exercised

## Local-only launch after profile provisioning

Only after a separate approved OAuth login, provision `staticduo.json` in a directory owned by the dedicated service account, with directory mode `0700` and file mode `0600`. Do not mount the production profile directory or grant the production service account access to the voice directory. An ASGI boundary limits remote callers; the filesystem/process separation still depends on the operating system's service accounts and mounts. Keep the voice key and call signing salt in the isolated service environment; generate the voice key with `sk-` plus at least 32 random bytes encoded as URL-safe base64, and use a separate random salt. Use the repository checkout containing the Live 1.1 signaling changes

Use a dedicated runtime directory owned by the same service account with mode `0700`, and a clean environment containing only the needed runtime variables. `VOICE_RUNTIME_DIR`, `CHATGPT_TOKEN_DIR`, `VOICE_GATEWAY_KEY` and `LITELLM_SALT_KEY` must already be set; no global credentials, proxy database URL or production environment file should be inherited. Launch the process on its private Unix socket. No TCP port or reverse proxy is part of this lab:

```bash
lab="$PWD/litellm/realtime_api/fedora-voice-lab"
(umask 077
 PYTHONPATH="$PWD:$PWD/litellm/extensions/staticduo-litellm/src:$lab" \
   LITELLM_OFFLINE_MODE=true python -m uvicorn voice_gateway:create_app --factory \
   --uds "$VOICE_RUNTIME_DIR/voice.sock" --lifespan on --no-proxy-headers --no-access-log)
```

## Codex client requirements

For the Codex app-server's V3 `Webrtc` flow, the inspected client supports separate HTTP offer and sideband base URLs and a voice model override. It consumes the call ID from the signaling response's Location and appends it to the sideband path. However, that client derives authorization headers for both transports from the active model provider, which also supplies the backing text requests. A dedicated voice key therefore needs explicit support for a separate voice credential or a trusted private connector that holds the voice key and authenticates its callers separately. The Unix socket above is not a Codex HTTP URL by itself. Do not point the production Codex text provider at this lab or share the text key with this service

For `ExistingCall`, the app already negotiated the call and sends its original provider call ID to the app-server. Changing the sideband host does not create a proxy handle or prove ownership, so the lab rejects that path. Use client mode that creates the call through the proxy, or add a trusted enrollment flow that establishes the creating account and authorized caller before attach. Do not relax the raw ID check
