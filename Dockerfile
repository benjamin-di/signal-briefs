FROM ghcr.io/astral-sh/uv:0.13.5 AS uv

FROM python:3.12-slim-bookworm AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/home/briefs \
    SIGNAL_BRIEFS_DATA_DIR=/data \
    PATH=/app/.venv/bin:$PATH
RUN useradd --uid 1000 --create-home briefs && mkdir /data && chown briefs /data
WORKDIR /app

FROM base AS dependencies
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock README.md LICENSE NOTICE ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev --no-editable

FROM base AS serve
COPY --from=dependencies /app/.venv /app/.venv
USER 1000:1000
VOLUME /data
HEALTHCHECK --interval=60s --timeout=10s CMD ["signal-briefs", "health", "--json"]
ENTRYPOINT ["signal-briefs"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8080"]

FROM serve AS worker
CMD ["worker"]
