#!/usr/bin/env bash
set -eu

if ! [[ -t 0 && -t 1 ]]; then
    echo 'Run from a private interactive terminal so the device code stays there.' >&2
    exit 1
fi

exec ssh -t -o BatchMode=yes fedora 'docker exec -it litellm python -c '\''
import os
import sys
from pathlib import Path
from litellm.llms.chatgpt.authenticator import Authenticator

if not sys.stdout.isatty():
    sys.exit("Private terminal required")
if Path(os.environ.get("CHATGPT_TOKEN_DIR", "")).resolve() != Path("/app/data/chatgpt-auth"):
    sys.exit("Unexpected live credential directory")
if os.path.lexists("/app/data/chatgpt-auth/staticduo.json"):
    sys.exit("A live profile already exists; no changes made")
os.umask(0o077)
stage = Path("/app/data/.codex-voice-enrollment")
try:
    stage.mkdir(mode=0o700)
except FileExistsError:
    sys.exit("Enrollment was already staged; inspect it before retrying")
stage.chmod(0o700)
if stage.stat().st_mode & 0o077:
    sys.exit("Enrollment directory is not private")
try:
    auth = Authenticator({"chatgpt_auth_profile": "staticduo", "chatgpt_token_dir": str(stage)})
    authenticated = bool(auth.get_access_token()) and (stage / "staticduo.json").is_file()
except Exception:
    sys.exit("Enrollment did not finish; no live profile was installed")
if not authenticated:
    sys.exit("No staged credential was saved")
print("Enrollment staged; no live profile or alias has been activated.")
'\'''
