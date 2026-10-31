"""Fail closed when the core OAuth algorithm changes during an upstream update."""

import hashlib
from typing import Final

CHATGPT_OAUTH_UPSTREAM_COMMIT: Final = "b8283d8b61f9d15bdc734d58a7f8a0a38cff5bd4"
CHATGPT_OAUTH_UPSTREAM_PATH: Final = "litellm/llms/chatgpt/authenticator.py"
CHATGPT_OAUTH_UPSTREAM_SHA256: Final = "ebc095a793dd8f4518fde2f01bb1fc772be9d7ab8171c0863864dce9051a2c8a"
CHATGPT_OAUTH_UPSTREAM_AST_SHA256: Final = "cad2dd1594852752a046c0703830c991e1496bf8161b68a357b89819b219138b"


class ProviderUpstreamDriftError(RuntimeError):
    pass


def check_provider_upstream_source(source: bytes) -> None:
    """Nightly passes the fresh upstream file before preparing a candidate."""
    if hashlib.sha256(source).hexdigest() != CHATGPT_OAUTH_UPSTREAM_SHA256:
        raise ProviderUpstreamDriftError(
            "ChatGPT upstream OAuth changed; reconcile oauth_engine.py and provider contracts before promotion"
        )
