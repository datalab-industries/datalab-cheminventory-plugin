# Named as a stage so that dependabot can bump it
FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

FROM debian:stable-slim@sha256:09afc6087a444deec19abd798c3329eb75ced50e45e37455e4fe638ef4bc84db AS base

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
