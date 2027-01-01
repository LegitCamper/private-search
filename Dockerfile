# syntax=docker/dockerfile:1
FROM docker.io/rust:1.100.0-slim-bookworm AS rust-toolchain
FROM docker.io/python:3.13.12-slim-bookworm AS dependencies

COPY vendor/searxng/requirements.txt vendor/searxng/requirements-server.txt /requirements/
RUN pip install --no-cache-dir --prefix=/install \
    -r /requirements/requirements.txt -r /requirements/requirements-server.txt

FROM dependencies AS builder
COPY --from=rust-toolchain /usr/local/cargo /usr/local/cargo
COPY --from=rust-toolchain /usr/local/rustup /usr/local/rustup
ENV PATH=/usr/local/cargo/bin:$PATH RUSTUP_HOME=/usr/local/rustup CARGO_HOME=/usr/local/cargo
RUN apt-get update && apt-get install -y --no-install-recommends pkg-config libssl-dev build-essential \
    && rm -rf /var/lib/apt/lists/*
COPY --from=dependencies /install /usr/local
WORKDIR /source
COPY . .
ARG SEARXNG_REVISION
RUN python -c 'import os, pathlib; revision = os.environ["SEARXNG_REVISION"]; assert len(revision) == 40 and all(char in "0123456789abcdef" for char in revision); values = dict(VERSION_STRING="upstream+" + revision, VERSION_TAG=revision, DOCKER_TAG=revision, GIT_URL="https://github.com/searxng/searxng", GIT_BRANCH=revision); pathlib.Path("vendor/searxng/searx/version_frozen.py").write_text("".join(f"{key} = {value!r}\n" for key, value in values.items()))'
RUN --mount=type=cache,target=/source/target \
    --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/usr/local/cargo/git \
    cargo build --locked --release --package private-search \
    && mkdir -p /build/native && cp target/release/private-search /build/main \
    && PYO3_PYTHON=/usr/local/bin/python CARGO_TARGET_DIR=/source/target/native \
       cargo build --locked --release --features extension-module --manifest-path searxng/native/Cargo.toml \
    && cp target/native/release/libsearxng_native.so /build/native/searxng_native.so
RUN PYTHONPATH=/source/vendor/searxng GITHUB_REPOSITORY=searxng/searxng GITHUB_REF_NAME=build \
    python benchmarks/searxng/test_native.py --native-dir /build/native
RUN python searxng/test_config.py && python searxng/test_source_update.py && python searxng/test_supervisor.py \
    && PRIVATE_SEARCH_BINARY=/build/main PYTHONPATH=/build/native python searxng/test_runtime.py
RUN tar -czf /build/source.tar.gz Cargo.toml Cargo.lock search-engines cache engines \
    private-search private-search.toml searxng benchmarks vendor/searxng Dockerfile .dockerignore .github .gitmodules README.md LICENSE \
    && python -m pip freeze > /build/python-packages.txt

FROM docker.io/python:3.13.12-slim-bookworm AS runtime
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates libssl3 libstdc++6 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home search \
    && mkdir -p /data && chown search:search /data
COPY --from=dependencies /install /usr/local
COPY --from=builder /build/main /app/main
COPY --from=builder /build/native/searxng_native.so /app/searxng/searxng_native.so
COPY --from=builder /build/python-packages.txt /app/python-packages.txt
COPY searxng /app/searxng
COPY private-search.toml /app/private-search.toml
COPY vendor/searxng /app/vendor/searxng
COPY --from=builder /source/vendor/searxng/searx/version_frozen.py /app/vendor/searxng/searx/version_frozen.py
COPY private-search/static /app/static
COPY private-search/templates /app/templates
COPY --from=builder /build/source.tar.gz /app/static/source.tar.gz
ARG APP_REVISION=development
ARG SEARXNG_REVISION
RUN test -n "$SEARXNG_REVISION"
LABEL org.opencontainers.image.source="https://github.com/LegitCamper/private-search" \
    org.opencontainers.image.revision=$APP_REVISION \
    io.private-search.searxng.revision=$SEARXNG_REVISION
ENV SEARXNG_REVISION=$SEARXNG_REVISION \
    PRIVATE_SEARCH_BINARY=/app/main \
    SEARXNG_STATE_DIR=/data/searxng \
    CACHE_DB_PATH=/data/cache.db \
    ROCKET_ADDRESS=0.0.0.0 ROCKET_PORT=8080 \
    STATIC_DIR=/app/static TEMPLATE_DIR=/app/templates \
    SOURCE_ARCHIVE_URL=/static/source.tar.gz?v=${APP_REVISION}-${SEARXNG_REVISION} \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER search
WORKDIR /data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=100s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.build_opener(urllib.request.ProxyHandler({})).open('http://127.0.0.1:8080/health', timeout=3)"
ENTRYPOINT ["python", "/app/searxng/run.py"]
