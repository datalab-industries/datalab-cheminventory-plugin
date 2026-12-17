# Named as a stage so that dependabot can bump it
FROM ghcr.io/astral-sh/uv:0.13.17@sha256:8378047194bd6f361220fb1a9af9cebb3f348ae967f2c7d5997d47fc3dd64fe9 AS uv

FROM debian:stable-slim@sha256:a64d9dbf633e2a2503afac76be521dc25d9b5765150b30d31a3914d4ae969cab AS base

LABEL org.opencontainers.image.source=https://github.com/datalab-industries/datalab-cheminventory-plugin
LABEL org.opencontainers.image.description="datalab-cheminventory plugin: for two-way sync between datalab and cheminventory.net"
LABEL org.opencontainers.image.licenses=MIT

COPY --from=uv /uv /usr/local/bin/uv
ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/opt/.venv \
    UV_PYTHON=python3.11

# datalab-api verifies TLS against the system CA store (httpx2/truststore),
# which debian:slim does not ship
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt
COPY ./pyproject.toml .
COPY ./uv.lock .
RUN uv python install 3.11 && uv sync --locked --no-dev

COPY ./src/ /opt/src/

CMD ["uv", "run", "datalab-cheminventory-sync"]
