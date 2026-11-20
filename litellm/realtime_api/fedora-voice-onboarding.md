# Fedora Codex voice QA

Use the [isolated voice lab](fedora-voice-lab/README.md) to test the account
mapping. Do not add the alias to the shared text router. A deployment
marked as realtime does not enforce route or key access by itself.

Use the separate Fedora OAuth login for the same ChatGPT user and account
as the NAS default profile. If the profile has not been staged, run
`bash litellm/scripts/enroll_fedora_voice.sh` from a private interactive
terminal on the NAS and complete the device login. The script stages a
separate account on Fedora without installing it in the live proxy.
Do not copy an active refresh token between hosts.

Compare the account and user from that login with the known NAS identity
without printing either. Mount the staged snapshot read only using the
lab instructions. Use a dedicated key and keep the live Fedora default and
existing text fallbacks. For proxy-created calls, verify media, sideband,
hangup, billing, and quota before promotion. For `ExistingCall`, enable the
separate lab route and verify that Codex creates the call independently,
that OpenAI accepts the control connection, and that audio and hangup work
on the device. The lab relay does not handle billing or quota for that call
