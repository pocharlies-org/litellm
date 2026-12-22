"""Fail closed when the core OAuth algorithm changes during an upstream update."""

import hashlib
from typing import Final

CHATGPT_OAUTH_UPSTREAM_COMMIT: Final = "e1505c736c7687aa39281d94df66e63b241ca8b6"
CHATGPT_OAUTH_UPSTREAM_PATH: Final = "litellm/llms/chatgpt/authenticator.py"
CHATGPT_OAUTH_UPSTREAM_SHA256: Final = "c79d751b91f3bf0ab0236f5edb06b1090ad197302eba6a2eb96071f1ca30d21b"
CHATGPT_OAUTH_UPSTREAM_NORMALIZED_SHA256: Final = "b7cc7fcd5b664a130d2cfb39db6bbb277593d64cce0de104344c782018161b62"


class ProviderUpstreamDriftError(RuntimeError):
    pass


def check_provider_upstream_source(source: bytes) -> None:
    """Nightly passes the fresh upstream file before preparing a candidate."""
    if hashlib.sha256(source).hexdigest() != CHATGPT_OAUTH_UPSTREAM_SHA256:
        raise ProviderUpstreamDriftError(
            "ChatGPT upstream OAuth changed; reconcile oauth_engine.py and provider contracts before promotion"
        )
