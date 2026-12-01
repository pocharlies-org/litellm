"""
Static checks on the root Dockerfile's apk repository configuration.

The base image (cgr.dev/chainguard/wolfi-base) only configures the
authenticated Chainguard apk repo (https://apk.cgr.dev/chainguard) in
/etc/apk/repositories, which requires a Chainguard enterprise subscription.
Anyone pulling the published litellm image and running `apk add` inside it
hits SSL/auth failures with no fallback repo configured, so nothing can be
installed. See https://github.com/BerriAI/litellm/issues/33518
"""

import os
import re
from typing import Final

import pytest

DOCKERFILE_PATH: Final = os.path.join(
    os.path.dirname(__file__),
    "..",
    "..",
    "litellm/deploy/docker/Dockerfile",
)


def _runtime_stage(dockerfile_text: str) -> str:
    match: Final = re.search(
        r"^FROM [^\n]+\bAS runtime-os-standard[ \t]*\n(.*?)(?=^FROM |\Z)", dockerfile_text, re.MULTILINE | re.DOTALL
    )
    assert match, "Dockerfile has no `FROM ... AS runtime-os-standard` stage"
    return match.group(1)


@pytest.mark.skipif(
    not os.path.exists(DOCKERFILE_PATH),
    reason="Dockerfile not present in this checkout",
)
def test_standard_runtime_uses_only_the_public_wolfi_apk_repo() -> None:
    with open(DOCKERFILE_PATH, "r", encoding="utf-8") as f:
        contents: Final = f.read()

    runtime_stage: Final = _runtime_stage(contents)

    assert re.search(
        r"""^RUN\s+(?:echo\s+|printf\s+["']%s\\n["']\s+)["']?https://packages\.wolfi\.dev/os["']?"""
        r"\s*>\s*/etc/apk/repositories\s*$",
        runtime_stage,
        re.MULTILINE,
    ), (
        "Standard runtime must replace the authenticated apk repo with the public Wolfi repo "
        "so `apk add` works without Chainguard enterprise credentials. "
        "See https://github.com/BerriAI/litellm/issues/33518"
    )
