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
ARG VCS_REF=""
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock README.md LICENSE NOTICE ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN if [ -n "$VCS_REF" ]; then \
      python -c 'import json, re, sys; rev = sys.argv[1].strip().lower(); assert re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", rev), f"invalid VCS_REF: {rev!r}"; open("src/signal_briefs/build_identity.json", "w", encoding="utf-8").write(json.dumps({"source_revision": rev}) + "\n")' "$VCS_REF"; \
    fi \
    && uv sync --locked --no-dev --no-editable

FROM base AS serve
COPY --from=dependencies /app/.venv /app/.venv
USER 1000:1000
VOLUME /data
HEALTHCHECK --interval=60s --timeout=10s CMD ["signal-briefs", "health", "--json"]
ENTRYPOINT ["signal-briefs"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8080"]

FROM serve AS worker
CMD ["worker"]
