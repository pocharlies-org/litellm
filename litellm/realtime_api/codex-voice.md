# Codex voice: repair and acceptance plan

There are two distinct paths. With proxy signaling, the client sends its SDP
offer to LiteLLM, receives an SDP answer and a Location, and attaches its
control WebSocket to that Location with the same proxy key. With a
client-owned call, the app negotiates WebRTC first and asks its remote
app-server to attach to an existing provider call. The proxy might see only
that last WebSocket request. A working microphone or an open WebRTC data
channel does not establish that the control connection succeeded.

1. Identify the path before changing the provider. Correlate client creation,
   SDP answer, target app-server, proxy POST, and sideband handshake by time.
   Record stages, transport, model and HTTP status; omit actual call IDs,
   credentials, SDP, and audio. A user-facing startup timeout alone does not
   identify the failing stage.
2. For ChatGPT Live offers created by the proxy, preserve the absence of the
   frameless session type. Keep explicit session types, standard Realtime and
   Translation behavior. Verify both Codex Live model names used by the
   clients, including the control channel URL.
3. Exercise the HTTP and WebSocket routes together: submit an offer, follow
   the returned Location, and exchange an event using the caller's key.
   Check that a different key and a raw external call ID cannot attach.
   The debug log should identify a missing proxy handle without echoing it.
4. For a client-owned call, test the separate route in the private voice
   gateway. It allows the designated operator to attach using the fixed
   OAuth identity and leaves the attach decision to OpenAI. It does not
   infer ownership from the call ID or select an account from a pool.
5. Acceptance on devices: use a known target host, confirm the handshake,
   speak and hear a reply, then hang up. Verify one accounting record and
   release of the call's concurrency slot. Run on Fedora before promoting
   the identical image to NAS. An in-process provider test does not replace
   either device check.

## Voice account mapping

The voice service associates its dedicated credential with the authenticated
`staticduo` user. On Fedora it uses the named ChatGPT profile `staticduo`;
on NAS it uses the default ChatGPT profile. Both must resolve to the same
verified ChatGPT account. Fedora's default profile belongs to a different
account. Both configurations use the isolated voice deployment
`chatgpt-staticduo/gpt-live-1.1-codex`. For Fedora its parameters are:

```yaml
model_name: chatgpt-staticduo/gpt-live-1.1-codex
litellm_params:
  model: chatgpt/gpt-live-1.1-codex
  chatgpt_auth_profile: staticduo
```

Keep the deployment in the isolated voice service while validating the
account boundary. It must not become a wildcard or fallback in the shared
text router. The NAS configuration deliberately omits the named profile.
Neither clients nor request parameters choose the account.

## Execution status, 2026-11-18

The Desktop trace showed WebRTC negotiation followed by an existing-call
attachment. The proxy did not receive that call's offer. The NAS app-server
version (0.169.1) can also exchange an SDP offer via the proxy when its client
sends the WebRTC transport instead. Changing only the call-base URL does not
redirect an offer that the app-server never receives.

The regression test sends a multipart offer to the LiteLLM route and follows
the returned handle. With distinct default and voice test credentials, it
checks that only the voice credential reaches the simulated upstream on both
transports. This does not establish ownership of an external call or test
microphone audio. No raw-ID attachment has been enabled.

The [Fedora procedure](fedora-voice-onboarding.md) stages a separate login.
Before promoting, require a client-owned fresh-call test, a negative isolation
test using another controlled identity, and successful audio from both
unmodified clients. Neither host has received this candidate.

## Personal and work routing, 2026-11-19

The configured Codex endpoint confirmed an active virtual key for user
`staticduo` with a team assigned. Select the dedicated OAuth account only
for Codex voice. Do not change the user's default text deployment, team,
project, budget, or work fallbacks. Merely changing the attribution in the
proxy's spend log does not change which upstream subscription pays for a call.

The isolated Fedora probe received a real SDP answer and a sideband event.
The same account also received `session.started` on a second call created
by the probe outside the proxy. Neither result authenticates the creator
of a call ID supplied later by a client. The standard Codex existing-call
request supplies no provider-signed receipt for the call; its thread
attestation is not bound to that ID. No successful device audio test or
production rollout is recorded. Keep the existing owner-bound handle check.

## External calls

The shared proxy keeps the owner-bound handle check. On the opt-in [private
gateway](fedora-voice-lab/README.md), a separate `ExistingCall` route relays
the control WebSocket for a provider call ID supplied by the operator.
WebRTC signaling and media stay between the client and OpenAI. The gateway
pins the OAuth identity and requires the dedicated key. Neither check
identifies the creator of the upstream call. The lab does not book LiteLLM
usage or reserve a proxy-created call slot for an externally managed call.

## Existing calls on the shared proxy

The standard Desktop sideband URL, `/v1/live/{call_id}`, can also relay the
original OpenAI ID when the proxy is provisioned for the dedicated personal
virtual key. The proxy verifies the selected key through its normal
authentication and model policy, selects the voice account on the server, and
waits for OpenAI to accept the attachment before accepting the client socket.
Signed handles and the private gateway continue to work independently.

Configure these values on each host before deploying:

- `LITELLM_CODEX_VOICE_KEY_SHA256`: SHA-256 of the exact personal virtual
  key used by Codex, without the Bearer prefix. The key must have access to
  `chatgpt-staticduo/gpt-live-1.1-codex`.
- `LITELLM_CODEX_VOICE_OWNER_ID`: the exact LiteLLM user ID that owns the key.
  Defaults to `staticduo` when unset. Set it on hosts where the same operator
  has a different internal user ID. An empty value disables admission.
- `LITELLM_CODEX_VOICE_PROFILE`: `fedora-staticduo` selects
  `staticduo.json`; `nas-default` selects `auth.json` in
  `CHATGPT_TOKEN_DIR`.
- `LITELLM_CODEX_VOICE_IDENTITY_SHA256`: the expected account and user
  fingerprint described in the private gateway README. Verify it from the
  designated OAuth identity; use the same fingerprint on both hosts.

The credential snapshot must be current. The relay reads it without refreshing
or changing it, and fails closed on an identity or expiry mismatch. The
externally created call stays on that OpenAI account; the proxy enforces
admission and concurrency limits but does not create a LiteLLM per-call spend
record for this attachment. Keep the alias and credential dedicated to voice.
