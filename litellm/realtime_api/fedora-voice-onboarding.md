# Fedora: add the Staticduo Codex voice deployment

The shared router deployment below is on hold. Use the [isolated voice
lab](fedora-voice-lab/README.md) for the profile mapping and acceptance.
Do not register the voice alias globally until access is enforced across
all routes and the intended Codex client flow passes device acceptance.

The preflight and request body below are ready for review. Applying the body requires a separate rollout and proof of the access rules in an isolated proxy; the `realtime` model metadata alone does not restrict which endpoints can use the deployment

## Read-only preflight

Run these commands from the worktree root. The first command only prints the fixed request body. The second reads the Fedora proxy's mounted config, database and effective model inventory. It prints only the digest and target state, and makes no upstream request

```bash
python3 litellm/realtime_api/fedora_voice_preflight.py --payload
ssh -o BatchMode=yes fedora 'test "$(hostname -s)" = fedora && docker exec -i litellm python -' \
  < litellm/realtime_api/fedora_voice_preflight.py
```

On November 18, 2026, the Fedora proxy reported LiteLLM 1.111.0, 79 models in the runtime inventory, and no target deployment or profile file. The database had no other model referencing `staticduo`. Existing cross-account fallback is enabled and must stay as configured. The preflight checks the YAML and database routing inputs separately, including aliases, pools, fallback lists and default parameters. It rejects wildcard or credential indirection it cannot rule out. The admin API masks profile names, so the preflight compares the stored profile in the container and never prints decrypted values

## Before applying

From a private interactive terminal on the NAS, run `bash litellm/scripts/enroll_fedora_voice.sh`
in the voice worktree. Complete the official device login with the NAS account. The script
stages a separate OAuth session in Fedora's `/app/data/.codex-voice-enrollment` and stops
if staging or the live profile already exists. It does not publish credentials or models.
Before installing the staged file, compare its account identity with the NAS default
without displaying either value, and verify the access rules below.

1. Use a separate authorized OAuth login for the account used as `chatgpt/` in the NAS. Provision it under the Fedora proxy's `$CHATGPT_TOKEN_DIR` as `staticduo.json` with mode `0600` and proxy ownership. Confirm the account identity in the login flow. A regular file with correct permissions does not prove identity. Keep Fedora's existing `auth.json` and its refresh process intact. Do not copy an active rotating refresh token between hosts
2. Confirm the deployment can be used only on the selected voice routes and by the intended caller. In an isolated proxy with the candidate policy, use a stub provider and the intended key, an unrelated key, and a normal key with broad model permissions. Check that the intended key succeeds on the selected voice route, that an unrelated key cannot use it, and that direct text use and request-supplied fallback to the alias or deployment ID both fail before any OAuth token or provider call. Check the deployed authorization policy for direct, namespaced, batched and aliased routes. Prefer an explicit key allowlist limited to the tested voice routes and the single alias. Neither a dedicated key nor `mode: realtime` prevents an existing unrestricted key from addressing a global row. If the candidate lacks a matching server-side policy, keep the rollout pending
3. Verify caller-supplied `chatgpt_auth_profile`, `chatgpt_token_dir` and `chatgpt_auth_file` are rejected for normal inference, including supported nested parameters and payloads for the selected voice routes. A stored deployment may set its own profile; the caller must not be able to override even a valid profile name. Check the effective key/session model allowlists and alias settings. The preflight reads router config and deployment rows, not key or team access tables
4. Run preflight again just before applying and record its digest. Keep the rollout window free of other model/router edits. Take a secure backup of the affected routing state according to the Fedora stack procedure; do not attach the backup to a review

## Apply and verify

In the Fedora Admin API, send the generated JSON once to `POST /model/new` using the existing master credential over the container loopback. Do not use the default NAS admin connector. The model is added to the proxy database. No router setting, wildcard, neutral model alias or global credential default is part of this operation

If preflight already reports `present and matching`, the operation is complete and the POST is skipped. If the POST times out, preflight before retrying. The fixed deployment ID is the database primary key. If preflight reports a conflicting ID, duplicate alias or unexpected existing configuration, stop and review instead of updating or deleting the other row. Do not add a team ID to the payload without reviewing the additional team write made by `/model/new`

After the POST, verify that the deployment and runtime route match and the digest of unrelated model rows and selected routing settings is unchanged. Verify the intended customer flow using the fresh profile, including successful voice signaling and hangup. A working call still does not validate attaching to a provider call created outside this proxy. Treat external attach as a separate supported flow only when it can prove ownership. Recheck that default text calls still use their previous profile and no text-model fallback can select this one

If validation fails, use `POST /model/delete` with `{"id":"88ea6822-b929-4ef4-93d1-2d85762b6093"}` only after confirming the row was created by this rollout. Then verify it disappeared and the baseline digest still agrees. Remove the newly created profile only if it was created for this rollout and no other deployment uses it. Revoke the separate OAuth session if required by the account owner
