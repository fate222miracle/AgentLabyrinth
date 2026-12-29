ARG BASE_REPO=public.ecr.aws/docker/library
FROM ${BASE_REPO}/node:22.21.1-bookworm-slim AS web
WORKDIR /app/apps/web
RUN chown node:node .
USER node
COPY apps/web/package*.json ./
RUN --mount=type=cache,target=/home/node/.npm,uid=1000,gid=1000 npm ci --prefer-offline --maxsockets=4 --no-audit --no-fund
COPY apps/web/ ./
RUN npm run build
CMD ["node", "node_modules/vite/bin/vite.js", "preview", "--host", "0.0.0.0", "--port", "4173", "--strictPort"]

FROM ${BASE_REPO}/python:3.12-slim-bookworm AS backend
COPY --from=ghcr.io/astral-sh/uv:0.11.18 /uv /usr/local/bin/uv
WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY pyproject.toml uv.lock ./
ARG WORKER_EXTRA
ARG POSTGRES_EXTRA
RUN --mount=type=cache,target=/root/.cache/uv UV_LINK_MODE=copy UV_CONCURRENT_DOWNLOADS=4 UV_HTTP_TIMEOUT=120 uv sync --locked --no-dev ${WORKER_EXTRA:+--extra worker} ${POSTGRES_EXTRA:+--extra postgres}
COPY benchmarks/ benchmarks/
COPY scripts/import_bfcl_subset.py scripts/
RUN --mount=type=bind,target=/src \
    if [ -d /src/.cache/bfcl ]; then mkdir -p .cache/bfcl && cp /src/.cache/bfcl/BFCL_v4_simple_*.json .cache/bfcl/; fi && \
    python -m scripts.import_bfcl_subset --suite python && \
    python -m scripts.import_bfcl_subset --suite java
COPY packages/ packages/
COPY apps/api/ apps/api/
COPY docs/design/fog-harbor.html docs/design/
RUN install -d -o 10001 -g 10001 /app/artifacts
USER 10001:10001
CMD ["python", "-m", "uvicorn", "apps.api.main:app", "--host", "127.0.0.1", "--port", "8000"]
