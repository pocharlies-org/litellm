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
4. For a client-owned call, require a trustworthy association between the
   provider call, its creating account/project and the authorized proxy
   caller. A raw call ID and a valid LiteLLM key do not establish that
   association. Use proxy signaling where the client supports it. Otherwise
   the creator must provide verifiable enrollment; don't select a pooled
   account or grant access based on an ID prefix.
5. Acceptance on devices: use a known target host, confirm the handshake,
   speak and hear a reply, then hang up. Verify one accounting record and
   release of the call's concurrency slot. Run on Fedora before promoting
   the identical image to NAS. An in-process provider test does not replace
   either device check.

## Fedora rollout: staticduo voice profile

Fedora's default ChatGPT profile belongs to a different account. Provision
the NAS account as the named Fedora profile `staticduo` with its own OAuth
session. The public deployment name is `chatgpt-staticduo/gpt-live-1.1-codex`.
The intended deployment parameters (no credential material) are:

```yaml
model_name: chatgpt-staticduo/gpt-live-1.1-codex
litellm_params:
  model: chatgpt/gpt-live-1.1-codex
  chatgpt_auth_profile: staticduo
```

Register only this exact model, with no wildcard or text fallback to the
profile. Keep the profile out of automatic account discovery and rotation;
check that a text request cannot select it through a caller-supplied profile
override. Bind only authorized voice callers to this deployment when
implementing external-call attach. Verify both the allowed voice case and
rejection of an unrelated account's call before promoting to NAS.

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

## Operator-trusted external attach

A raw provider call ID does not prove who created it, so the owner-bound handle stays required
by default and every other caller keeps receiving `Invalid realtime call`. The operator of this
deployment grants that trust to named callers: set `STATICDUO_TRUSTED_VOICE_CALL_USERS` to a
comma-separated list of key `user_id`s and `STATICDUO_TRUSTED_VOICE_CALL_ALIAS` to the voice
deployment alias. A listed caller may then attach an `rtc_...` call its client created directly
with the provider. Routing comes only from that deployment: `model`, `chatgpt_auth_profile` and
`api_base` are read from the model inventory, so the caller cannot steer the account, and the
attach still passes model access, budget and rate-limit checks before the socket is accepted.
This is an operator statement, not proof from the provider: it asserts that the listed user is
the only client and that their own account created the call. Keep the voice alias in the caller's
allowed models and the voice credential configured only on that deployment.
