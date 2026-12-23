# syntax=docker/dockerfile:1.7

ARG FLAVOR=standard

# Base image for building
ARG LITELLM_BUILD_IMAGE=cgr.dev/chainguard/wolfi-base@sha256:2784fca8e78c1f0625487a63bc01b0c86c5fe66c1f3f67ed6bbed48aa6f16200

# Runtime image
ARG LITELLM_RUNTIME_IMAGE=cgr.dev/chainguard/wolfi-base@sha256:2784fca8e78c1f0625487a63bc01b0c86c5fe66c1f3f67ed6bbed48aa6f16200
ARG LITELLM_FIPS_BUILD_IMAGE=cgr.dev/berri.ai/chainguard-base-fips@sha256:4f23c1a31be6a0778c4851c54474c7630b2feda7d113c7b1b5e7b1def8c89b04
ARG LITELLM_FIPS_RUNTIME_IMAGE=cgr.dev/berri.ai/chainguard-base-fips@sha256:4f23c1a31be6a0778c4851c54474c7630b2feda7d113c7b1b5e7b1def8c89b04
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.11.26@sha256:3d868e555f8f1dbc324afa005066cd11e1053fc4743b9808ca8025283e65efa5
ARG RUST_TOOLCHAIN_IMAGE=docker.io/library/rust:1.98.0-slim-bookworm@sha256:1469a27c125cb5a3aebfa4f4e4665d935b02fb72cc093b2c974b3d740e43f157
# Pinned by digest like the other base images; bump explicitly on Node upgrades.
ARG UI_BUILD_IMAGE=node:24.19-alpine3.24@sha256:d32cdf619f63fe0471182d08996dd516c6275bb5fd31ae06e55a570bd9e1ad43
# Checksum from https://www.pgbouncer.org/downloads/ (the Wolfi repo only carries 1.24.x)
ARG PGBOUNCER_VERSION=1.26.0
ARG PGBOUNCER_SHA256=afd25dd61ee6775d37b40629b87ce08736b3e6955f3057bb212e410fbf21c71d
ARG WOLFI_PYTHON_VERSION=3.13.18_git20261122-r0

FROM $UV_IMAGE AS uvbin

FROM $RUST_TOOLCHAIN_IMAGE AS rust-toolchain

FROM $LITELLM_BUILD_IMAGE AS prisma-openssl-builder
ARG OPENSSL_VERSION=3.5.10
ARG OPENSSL_SHA256=809c73022dfbda5dc7c6c6908cb838d59cbbace61c02f4e6b5cbf0b3c456ca03
USER root
RUN apk add --no-cache build-base perl curl
WORKDIR /build
RUN curl -fsSL -o openssl.tar.gz "https://github.com/openssl/openssl/releases/download/openssl-${OPENSSL_VERSION}/openssl-${OPENSSL_VERSION}.tar.gz" && \
    echo "${OPENSSL_SHA256}  openssl.tar.gz" | sha256sum -c - && \
    tar xzf openssl.tar.gz --strip-components=1 && \
    ./Configure --prefix=/opt/prisma-openssl --openssldir=/opt/prisma-openssl/ssl shared no-tests && \
    make -s -j"$(nproc)" build_libs && \
    mkdir -p /runtime/usr/lib /runtime/opt/prisma-openssl/ssl && \
    install -m 0755 libssl.so.3 libcrypto.so.3 /runtime/usr/lib/ && \
    ln -s /etc/ssl/cert.pem /etc/ssl/certs /runtime/opt/prisma-openssl/ssl/

FROM $LITELLM_BUILD_IMAGE AS pgbouncer-os-standard
ARG PGBOUNCER_VERSION
ARG PGBOUNCER_SHA256
USER root
RUN apk add --no-cache build-base pkgconf libevent-dev openssl-dev curl

FROM $LITELLM_FIPS_BUILD_IMAGE AS pgbouncer-os-fips
ARG PGBOUNCER_VERSION
ARG PGBOUNCER_SHA256
USER root
RUN --mount=type=secret,id=cgr-token \
    HTTP_AUTH="basic:virtualapk.cgr.dev:user:$(cat /run/secrets/cgr-token)" \
    apk add --no-cache build-base pkgconf libevent-dev openssl-dev curl

FROM pgbouncer-os-${FLAVOR} AS pgbouncer-builder
ARG PGBOUNCER_VERSION
ARG PGBOUNCER_SHA256
WORKDIR /build
RUN curl -fsSL -o pgbouncer.tar.gz "https://www.pgbouncer.org/downloads/files/${PGBOUNCER_VERSION}/pgbouncer-${PGBOUNCER_VERSION}.tar.gz" && \
    echo "${PGBOUNCER_SHA256}  pgbouncer.tar.gz" | sha256sum -c - && \
    tar xzf pgbouncer.tar.gz --strip-components=1 && \
    ./configure --prefix=/usr/local --with-openssl=/usr && \
    make -j"$(nproc)" pgbouncer && \
    install -m 0755 pgbouncer /usr/local/bin/pgbouncer

# Admin UI builder. Pinned to the build platform so the architecture-independent
# Next.js static export compiles once natively even in a multi-arch build,
# instead of once per target arch under QEMU.
FROM --platform=$BUILDPLATFORM $UI_BUILD_IMAGE AS ui-builder

ENV NEXT_TELEMETRY_DISABLED=1 \
    npm_config_fund=false \
    npm_config_audit=false

WORKDIR /ui

COPY litellm/ui/litellm-dashboard/package.json litellm/ui/litellm-dashboard/package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --prefer-offline

COPY litellm/ui/litellm-dashboard/ ./
RUN npm run build

# Builder stage
FROM $LITELLM_BUILD_IMAGE AS builder-os-standard
ARG WOLFI_PYTHON_VERSION
ARG TARGETARCH

WORKDIR /app
USER root

COPY --from=uvbin /uv /usr/local/bin/uv
COPY --from=uvbin /uvx /usr/local/bin/uvx
COPY --from=rust-toolchain /usr/local/cargo /usr/local/cargo
COPY --from=rust-toolchain /usr/local/rustup /usr/local/rustup

RUN apk add --no-cache \
    bash \
    gcc \
    python-3.13=${WOLFI_PYTHON_VERSION} \
    python-3.13-dev=${WOLFI_PYTHON_VERSION} \
    openssl \
    libssl3 \
    openssl-dev \
    nodejs \
    npm \
    libsndfile

ENV CARGO_HOME=/usr/local/cargo \
    RUSTUP_HOME=/usr/local/rustup \
    PATH="/usr/local/cargo/bin:${PATH}"

RUN case "$TARGETARCH" in \
        amd64) expected_arch=x86_64 ;; \
        arm64) expected_arch=aarch64 ;; \
        *) exit 1 ;; \
    esac && \
    rustc_version="$(rustc -vV)" && \
    test "$(printf '%s\n' "$rustc_version" | grep -c '^release: ')" -eq 1 && \
    test "$(printf '%s\n' "$rustc_version" | grep -Fxc 'release: 1.98.0')" -eq 1 && \
    test "$(printf '%s\n' "$rustc_version" | grep -c '^commit-hash: ')" -eq 1 && \
    test "$(printf '%s\n' "$rustc_version" | grep -Fxc 'commit-hash: 88d9e12ae178fab0fb5cc050a94da85685d449ea')" -eq 1 && \
    test "$(printf '%s\n' "$rustc_version" | grep -c '^host: ')" -eq 1 && \
    test "$(printf '%s\n' "$rustc_version" | grep -Fxc "host: ${expected_arch}-unknown-linux-gnu")" -eq 1 && \
    test "$(printf '%s\n' "$rustc_version" | grep -c '^LLVM version: ')" -eq 1 && \
    test "$(printf '%s\n' "$rustc_version" | grep -Fxc 'LLVM version: 22.1.8')" -eq 1 && \
    cargo --version | grep -Eq '^cargo 1\.98\.0 ' && \
    test ! -e /usr/lib/libLLVM.so.22.1 && \
    test ! -L /usr/lib/libLLVM.so.22.1

FROM $LITELLM_FIPS_BUILD_IMAGE AS builder-os-fips

WORKDIR /app
USER root

COPY --from=uvbin /uv /usr/local/bin/uv
COPY --from=uvbin /uvx /usr/local/bin/uvx

RUN --mount=type=secret,id=cgr-token \
    HTTP_AUTH="basic:virtualapk.cgr.dev:user:$(cat /run/secrets/cgr-token)" \
    apk add --no-cache \
    bash \
    gcc \
    python-3.13 \
    python-3.13-dev \
    rust \
    openssl \
    libssl3 \
    openssl-dev \
    nodejs \
    npm \
    libsndfile \
    clang \
    cmake \
    go \
    make \
    perl

FROM builder-os-${FLAVOR} AS builder-deps

ENV UV_PROJECT_ENVIRONMENT=/app/.venv \
    CARGO_NET_RETRY=5 \
    CARGO_HTTP_MULTIPLEXING=false \
    SQLX_OFFLINE=true \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0 \
    PATH="/app/.venv/bin:${PATH}"

# Copy dependency metadata first for layer caching
COPY pyproject.toml uv.lock ./
COPY litellm/enterprise/pyproject.toml litellm/enterprise/
COPY litellm/proxy-extras/pyproject.toml litellm/proxy-extras/
COPY litellm/extensions/staticduo-litellm/pyproject.toml litellm/extensions/staticduo-litellm/
COPY litellm/packaging/litellm-proxy/pyproject.toml litellm/packaging/litellm-proxy/

FROM builder-deps AS builder-deps-standard
ARG TARGETARCH
RUN case "$TARGETARCH" in \
        amd64) \
            expected_ml_dtypes_wheel=ml_dtypes-0.5.4-cp313-cp313-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl; \
            expected_ml_dtypes_hash=533ce891ba774eabf607172254f2e7260ba5f57bdd64030c9a4fcfbd99815d0d \
            ;; \
        arm64) \
            expected_ml_dtypes_wheel=ml_dtypes-0.5.4-cp313-cp313-manylinux_2_27_aarch64.manylinux_2_28_aarch64.whl; \
            expected_ml_dtypes_hash=ce756d3a10d0c4067172804c9cc276ba9cc0ff47af9078ad439b075d1abdc29b \
            ;; \
        *) exit 1 ;; \
    esac && \
    grep -Fq "$expected_ml_dtypes_wheel" uv.lock && \
    grep -Fq "hash = \"sha256:${expected_ml_dtypes_hash}\"" uv.lock

RUN uv --version | grep -Eq '^uv 0\.11\.26 ' && \
    uvx --version | grep -Eq '^uvx 0\.11\.26 '

# Install third-party dependencies (cached unless pyproject.toml/uv.lock change)
RUN uv sync --frozen --no-install-project --no-install-workspace --no-default-groups --no-editable \
    --extra proxy \
    --extra proxy-runtime \
    --group admin-mcp \
    --extra extra_proxy \
    --extra semantic-router \
    --extra saml \
    --extra bedrock-realtime \
    --python /usr/bin/python3.13

FROM builder-deps AS builder-deps-fips
RUN uv venv --system-site-packages --python python3.13 /app/.venv

RUN uv sync --frozen --no-install-project --no-install-workspace --no-default-groups --no-editable \
    --no-install-package cryptography --no-install-package grpcio --no-install-package psycopg-binary \
    --extra proxy \
    --extra proxy-runtime \
    --group admin-mcp \
    --extra extra_proxy \
    --extra semantic-router \
    --extra saml \
    --extra bedrock-realtime \
    --python python3.13

FROM builder-deps-${FLAVOR} AS builder-source
# Copy full source tree
COPY . .

# Clear any local UI export from the build context before copying the fresh build.
RUN rm -rf litellm/proxy/_experimental/out
COPY --from=ui-builder /ui/out/. litellm/proxy/_experimental/out/

# Build Admin UI before final sync (applies the enterprise color override when present)
RUN sed -i 's/\r$//' litellm/deploy/docker/build_admin_ui.sh && chmod +x litellm/deploy/docker/build_admin_ui.sh && ./litellm/deploy/docker/build_admin_ui.sh

FROM builder-source AS builder-app-standard
RUN PYTHONPATH=litellm/extensions/staticduo-litellm/src /app/.venv/bin/python litellm/scripts/generate_staticduo_catalog.py \
        --source model_prices_and_context_window.json --output-dir build/staticduo-catalog && \
    cp build/staticduo-catalog/model_prices_and_context_window.json model_prices_and_context_window.json && \
    cp build/staticduo-catalog/model_prices_and_context_window_backup.json litellm/model_prices_and_context_window_backup.json

# Install project and workspace packages (fast - deps already cached)
ARG MATURIN_PEP517_ARGS=""
RUN uv build --package litellm-proxy --wheel --out-dir /wheels
RUN uv sync --frozen --no-install-package litellm-proxy --no-default-groups --no-editable \
    --extra proxy \
    --extra proxy-runtime \
    --group admin-mcp \
    --extra extra_proxy \
    --extra semantic-router \
    --extra saml \
    --extra bedrock-realtime \
    --python /usr/bin/python3.13

RUN uv pip install --python /app/.venv/bin/python --no-deps /wheels/litellm_proxy-*.whl

FROM builder-source AS builder-app-fips
ENV AWS_LC_FIPS_SYS_CC=clang
ARG MATURIN_PEP517_ARGS="--features fips"
# On arm64, clang cannot assemble the AWS-LC FIPS module (out-of-range adr fixups), so it builds with gcc there
ARG TARGETARCH
RUN if [ "$TARGETARCH" = arm64 ]; then export AWS_LC_FIPS_SYS_CC=gcc; fi; \
    uv sync --frozen --no-install-package litellm-proxy --no-default-groups --no-editable \
    --no-install-package cryptography --no-install-package grpcio --no-install-package psycopg-binary \
    --extra proxy \
    --extra proxy-runtime \
    --group admin-mcp \
    --extra extra_proxy \
    --extra semantic-router \
    --extra saml \
    --extra bedrock-realtime \
    --python python3.13

FROM builder-app-${FLAVOR} AS builder
RUN chmod -R a+rX litellm/enterprise litellm/runtime && \
    cp -r litellm/enterprise litellm/runtime "$(.venv/bin/python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')/litellm/"

RUN HOME=/opt/prisma XDG_CACHE_HOME=/opt/prisma/.cache PRISMA_BINARY_CACHE_DIR=/opt/prisma/binaries \
    npm_config_cache=/root/.npm \
    prisma generate --schema=litellm/schema.prisma

RUN sed -i 's/\r$//' litellm/deploy/docker/docker-entrypoint.sh && chmod +x litellm/deploy/docker/docker-entrypoint.sh

RUN mkdir -p /var/lib/litellm/ui /var/lib/litellm/assets && \
    cp -r litellm/proxy/_experimental/out/. /var/lib/litellm/ui/ && \
    cp litellm/proxy/logo.png /var/lib/litellm/assets/logo.png && \
    touch /var/lib/litellm/ui/.litellm_ui_ready

RUN export PYTHONDONTWRITEBYTECODE=1 && \
    find /app/.venv -depth -type d -path "*/tornado/test" -exec rm -rf {} + && \
    python -m compileall -q -j0 --invalidation-mode checked-hash \
        "$(python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')" && \
    PRISMA_PATH="$(python -c 'import os, prisma; print(os.path.dirname(prisma.__file__))')" && \
    PROXY_EXTRAS_PATH="$(python -c 'import os, litellm_proxy_extras; print(os.path.dirname(litellm_proxy_extras.__file__))')" && \
    chmod -R g=u,g+w "$PRISMA_PATH" "$PROXY_EXTRAS_PATH" /var/lib/litellm && \
    chmod -R a+rX /opt/prisma

FROM builder AS builder-manifest
# The publisher adds frozen Git inputs to the context before the immutable build.
ARG STATICDUO_SOURCE_RECEIPT=staticduo-source.json
RUN /app/.venv/bin/python -I -m staticduo_litellm.compatibility.release_manifest \
    --source /app/${STATICDUO_SOURCE_RECEIPT} --catalog-dir /app/build/staticduo-catalog \
    --output /app/staticduo-release-manifest.json

RUN uv cache clean && test ! -d /root/.cache/uv/archive-v0 && test ! -d /root/.cache/uv/sdists-v9

FROM $LITELLM_BUILD_IMAGE AS liteadmin-builder
ARG WOLFI_PYTHON_VERSION
COPY --from=uvbin /uv /usr/local/bin/uv
RUN apk add --no-cache python-3.13=${WOLFI_PYTHON_VERSION}
ADD --checksum=sha256:4fb1847e28e2be30ba76dac94f02c4903291326516a0f4ba772f6ffb8b25d05c \
    https://github.com/BerriAI/litellm-admin-agent/archive/5661c805ce479a0cf11b842ea133cf8d22cd7e34.tar.gz /tmp/liteadmin.tar.gz
RUN mkdir /tmp/liteadmin && tar xzf /tmp/liteadmin.tar.gz --strip-components=1 -C /tmp/liteadmin && \
    uv venv /opt/liteadmin --python python3.13 && \
    uv pip install --python /opt/liteadmin/bin/python --require-hashes -r /tmp/liteadmin/requirements.txt && \
    uv pip install --python /opt/liteadmin/bin/python --no-deps /tmp/liteadmin

# Runtime stage
FROM $LITELLM_RUNTIME_IMAGE AS runtime-os-standard
ARG WOLFI_PYTHON_VERSION
ARG LITELLM_RELEASE_TAG=""
ENV LITELLM_RELEASE_TAG=${LITELLM_RELEASE_TAG}

USER root

# Use only the public Wolfi apk repo in the runtime image.
# https://github.com/BerriAI/litellm/issues/33518
RUN printf '%s\n' 'https://packages.wolfi.dev/os' > /etc/apk/repositories

RUN for i in 1 2 3; do \
      apk add --no-cache bash openssl-4.0 '!libssl3' '!libcrypto3' tzdata nodejs python-3.13=${WOLFI_PYTHON_VERSION} libsndfile libatomic libevent nginx && break; \
      [ "$i" = 3 ] && { echo "apk add failed after 3 retries" >&2; exit 1; }; \
      sleep 5; \
    done
COPY --from=prisma-openssl-builder /runtime/ /
RUN ldconfig

FROM $LITELLM_FIPS_RUNTIME_IMAGE AS runtime-os-fips
ARG LITELLM_RELEASE_TAG=""
ENV LITELLM_RELEASE_TAG=${LITELLM_RELEASE_TAG}

USER root

# No public Wolfi repo here, so apk only resolves FIPS packages from the pinned Chainguard repo
RUN --mount=type=secret,id=cgr-token \
    HTTP_AUTH="basic:virtualapk.cgr.dev:user:$(cat /run/secrets/cgr-token)" \
    apk add --no-cache bash openssl libssl3 openssl-fips-test tzdata nodejs python-3.13 libsndfile libatomic libevent nginx \
    py3.13-cryptography py3.13-grpcio-1.84 libpq-18

FROM runtime-os-${FLAVOR} AS runtime-venv
COPY --from=pgbouncer-builder /usr/local/bin/pgbouncer /usr/local/bin/pgbouncer

WORKDIR /app

ENV PATH="/app/.venv/bin:${PATH}" \
    RUST_MIN_STACK=8388608 \
    PYTHONPATH="/app" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/app \
    LITELLM_NON_ROOT=true \
    PRISMA_BINARY_CACHE_DIR=/opt/prisma/binaries \
    PRISMA_CLI_PATH=/opt/prisma/binaries/node_modules/.bin/prisma \
    PRISMA_CLI_QUERY_ENGINE_TYPE=binary \
    PRISMA_SKIP_POSTINSTALL_GENERATE=1 \
    PRISMA_HIDE_UPDATE_MESSAGE=1 \
    CHECKPOINT_DISABLE=1 \
    PRISMA_ENGINES_CHECKSUM_IGNORE_MISSING=1 \
    PRISMA_OFFLINE_MODE=true

RUN mkdir -p /app/.cache /app/litellm/proxy /app/ui/docker-entrypoint.d /var/run/litellm /var/lib/litellm && \
    chown -R 65532:0 /app /var/run/litellm /var/lib/litellm && \
    chmod 0775 /app/.cache /var/run/litellm /var/lib/litellm

COPY --chown=65532:0 --from=builder /app/.venv /app/.venv

FROM runtime-venv AS runtime-venv-standard
COPY --from=liteadmin-builder /opt/liteadmin /opt/liteadmin
COPY --from=builder-manifest /app/staticduo-release-manifest.json /app/staticduo-release-manifest.json
COPY --chmod=755 litellm/deploy/docker/prod_entrypoint.sh /app/docker/prod_entrypoint.sh

FROM runtime-venv AS runtime-venv-fips

FROM runtime-venv-${FLAVOR} AS runtime-app
COPY --chown=65532:0 --from=builder /app/litellm/deploy/docker/docker-entrypoint.sh /app/docker-entrypoint.sh
COPY --chown=65532:0 --from=builder /app/litellm/schema.prisma /app/litellm/schema.prisma
COPY --chown=65532:0 --from=builder /app/litellm/schema.prisma /app/schema.prisma
COPY --chown=65532:0 --from=builder /app/litellm/runtime/gateway /app/gateway
COPY --chown=65532:0 --from=builder /app/litellm/proxy/prisma_migration.py /app/litellm/proxy/prisma_migration.py
COPY --from=builder /opt/prisma /opt/prisma
COPY --chown=65532:0 --from=builder /var/lib/litellm /var/lib/litellm
COPY litellm/ui/nginx.conf /etc/nginx/nginx.conf
COPY --chown=65532:0 litellm/ui/docker-entrypoint.d/40-litellm-runtime-config.sh /app/ui/docker-entrypoint.d/40-litellm-runtime-config.sh

RUN test -x /opt/prisma/binaries/node_modules/.bin/prisma && \
    test -f /opt/prisma/binaries/node_modules/prisma/build/index.js && \
    ls /opt/prisma/binaries/node_modules/@prisma/engines/query-engine-* >/dev/null && \
    python -c "from prisma.client import BINARY_PATHS; paths = list(BINARY_PATHS.query_engine.values()); assert paths and all(p.startswith('/opt/prisma/') for p in paths), paths" && \
    python -c "from litellm.rust_bridge import _rust" && \
    python -c "import importlib.util, os, sysconfig; src = os.path.join(sysconfig.get_path('purelib'), 'litellm', 'proxy', 'proxy_server.py'); assert os.path.exists(importlib.util.cache_from_source(src)), src" && \
    python -c "import gateway.launch, litellm.runtime.backend.main"

USER 65532:65532

RUN nginx -t

FROM runtime-app AS runtime-standard
# The StaticDuo publisher selects this flavor and the runtime target for private UID 1000 bind mounts.
USER root

FROM $LITELLM_FIPS_BUILD_IMAGE AS fips-scan
RUN echo "FLAVOR=fips needs --build-context fips-scan=litellm/deploy/docker" >&2 && exit 1

FROM runtime-app AS fips-check
USER root
RUN --mount=type=secret,id=cgr-token \
    HTTP_AUTH="basic:virtualapk.cgr.dev:user:$(cat /run/secrets/cgr-token)" \
    apk add --no-cache binutils
RUN openssl-fips-test
RUN grep -aq 'AWS-LC FIPS ' "$(python -c 'from litellm.rust_bridge import _rust; print(_rust.__file__)')" \
    || { echo "the Rust bridge was built without its fips feature"; exit 1; }
RUN python -c "from cryptography.hazmat.bindings._rust import openssl; assert openssl.is_fips_enabled(), openssl.openssl_version_text()"
RUN for lib in "$(python -c 'import grpc._cython.cygrpc as m; print(m.__file__)')" \
        "$(python -c 'import psycopg; psycopg.pq.version(); print(next(l.split()[-1] for l in open("/proc/self/maps") if "/libpq." in l))')"; do \
      readelf -d "$lib" | grep -q 'NEEDED.*\[libssl\.so\.4\]' && ! nm -D --defined-only "$lib" | grep -qE ' (SSL|EVP|BIO)_' \
        || { echo "$lib does not use the image's FIPS OpenSSL"; exit 1; }; \
    done
COPY --from=fips-scan scan_bundled_crypto.sh fips_elf_inventory.txt /fips-scan/
RUN chmod +x /fips-scan/scan_bundled_crypto.sh && \
    /fips-scan/scan_bundled_crypto.sh /app/.venv /opt/prisma /usr/local/bin

FROM runtime-app AS runtime-fips

# Copying its report is what makes BuildKit run the fips-check stage
COPY --from=fips-check /fips-scan-report.txt /fips-scan-report.txt

FROM runtime-${FLAVOR} AS runtime

EXPOSE 4000/tcp 4001/tcp 3000/tcp

ENTRYPOINT ["/app/docker-entrypoint.sh"]

FROM runtime AS runtime-nonroot

USER 65532:65532
