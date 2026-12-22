"""Fail closed when the core OAuth algorithm changes during an upstream update."""

import hashlib
from typing import Final

CHATGPT_OAUTH_UPSTREAM_COMMIT: Final = "429f814a043fc62656d5f02287416383a90e85d6"
CHATGPT_OAUTH_UPSTREAM_PATH: Final = "litellm/llms/chatgpt/authenticator.py"
CHATGPT_OAUTH_UPSTREAM_SHA256: Final = "c79d751b91f3bf0ab0236f5edb06b1090ad197302eba6a2eb96071f1ca30d21b"
CHATGPT_OAUTH_UPSTREAM_NORMALIZED_SHA256: Final = "c79d751b91f3bf0ab0236f5edb06b1090ad197302eba6a2eb96071f1ca30d21b"


class ProviderUpstreamDriftError(RuntimeError):
    pass


def check_provider_upstream_source(source: bytes) -> None:
    """Nightly passes the fresh upstream file before preparing a candidate."""
    if hashlib.sha256(source).hexdigest() != CHATGPT_OAUTH_UPSTREAM_SHA256:
        raise ProviderUpstreamDriftError(
            "ChatGPT upstream OAuth changed; reconcile oauth_engine.py and provider contracts before promotion"
        )
