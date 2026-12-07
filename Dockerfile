# syntax=docker/dockerfile:1
FROM python:3.12-slim AS base

# ── System packages ─────────────────────────────────────────────────────────
# Cache mount keeps downloaded .deb files between rebuilds.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
    curl \
    ca-certificates \
    libxml2 \
    libxslt1.1 \
    libnss3 libnspr4 libatk1.0-0 libatk-bridge2.0-0 \
    libcups2 libdrm2 libxkbcommon0 libxcomposite1 libxdamage1 \
    libxfixes3 libxrandr2 libgbm1 libasound2 libpango-1.0-0 \
    libcairo2 libpangocairo-1.0-0 libx11-6 libx11-xcb1 libxcb1 \
    libxext6 fonts-liberation

# ── uv (pinned minor — avoids surprise cache invalidation from upstream) ─────
COPY --from=ghcr.io/astral-sh/uv:0.7 /uv /usr/local/bin/uv

# Tune uv for Docker Desktop NAT: avoid 50-way TLS download stalls on large
# wheels (playwright 50.7MiB, litellm 38.5MiB) and cross-mount hardlink retries.
# Store Playwright browsers in a shared path readable by the non-root worker user
# so Chromium can run with its OS sandbox enabled (chromium_sandbox=True).
ENV UV_LINK_MODE=copy \
    UV_HTTP_TIMEOUT=300 \
    UV_CONCURRENT_DOWNLOADS=4 \
    UV_NATIVE_TLS=true \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

ARG UID=1000
ARG GID=1000
RUN groupadd -g ${GID} -o gotham && \
    useradd -m -u ${UID} -g ${GID} -o -s /bin/bash gotham

WORKDIR /app

# ── Dependency layer (rebuilt only when pyproject.toml / uv.lock change) ─────
# normalization/ is a local editable dep; copy it alongside the lockfile so
# this layer is only invalidated when deps or normalization code changes.
COPY pyproject.toml uv.lock ./
COPY normalization/ ./normalization/

# Install all third-party packages WITHOUT the project itself.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

RUN uv run playwright install --only-shell chromium && \
    chmod -R a+rX /ms-playwright

# ── Worker 1: 10-K / 10-Q / 20-F XBRL worker ───────────────────────────────
FROM base AS worker-10kq

COPY . .

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev && \
    mkdir -p /app/logs /app/sec_html_filings /app/uploads/ir-filings && \
    chown -R gotham:gotham /app /home/gotham

USER gotham

CMD ["/app/.venv/bin/sec-scraper-worker"]

# ── Worker 2: 8-K / 6-K / IR PDF earnings worker (includes Playwright/Chromium)
FROM base AS worker-8k

# CRITICAL: placed BEFORE "COPY . ." so a code-only edit never re-downloads Chromium.
RUN uv run playwright install chromium && \
    chmod -R a+rX /ms-playwright

COPY . .

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev && \
    mkdir -p /app/logs /app/sec_html_filings /app/uploads/ir-filings && \
    chown -R gotham:gotham /app /home/gotham

USER gotham

CMD ["/app/.venv/bin/earnings-8k-worker"]

# ── Combined worker: 10-K/10-Q/20-F + 8-K/6-K/IR PDF in one container ───────
FROM worker-8k AS worker

USER gotham

CMD ["/app/.venv/bin/python", "-m", "gotham.interface.workers.run_all"]
