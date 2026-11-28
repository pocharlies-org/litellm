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

import pytest

DOCKERFILE_PATH = os.path.join(
    os.path.dirname(__file__),
    "..",
    "..",
    "litellm/deploy/docker/Dockerfile",
)


def _runtime_stage(dockerfile_text: str) -> str:
    """Return the contents of the shared runtime build stage."""
    match = re.search(r"^FROM [^\n]+\bAS runtime[ \t]*\n(.*?)(?=^FROM |\Z)", dockerfile_text, re.MULTILINE | re.DOTALL)
    assert match, "Dockerfile has no `FROM ... AS runtime` stage"
    return match.group(1)


@pytest.mark.skipif(
    not os.path.exists(DOCKERFILE_PATH),
    reason="Dockerfile not present in this checkout",
)
def test_runtime_stage_adds_public_wolfi_repo():
    """The runtime stage must add the public Wolfi apk repo so `apk add`
    works for users without a Chainguard enterprise subscription."""
    with open(DOCKERFILE_PATH, "r", encoding="utf-8") as f:
        contents = f.read()

    runtime_stage = _runtime_stage(contents)

    assert re.search(
        r"""^RUN\s+(?:echo\s+|printf\s+["']%s\\n["']\s+)["']?https://packages\.wolfi\.dev/os["']?"""
        r"\s*>{1,2}\s*/etc/apk/repositories\s*$",
        runtime_stage,
        re.MULTILINE,
    ), (
        "Runtime stage must write the public Wolfi apk repo to /etc/apk/repositories "
        "so `apk add` works without Chainguard enterprise credentials. "
        "See https://github.com/BerriAI/litellm/issues/33518"
    )
