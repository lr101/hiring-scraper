FROM mirror.gcr.io/library/node:26-alpine@sha256:c6ad9e9c1d80f6eb607c26b4b0a132ff7a2344fad1c78ea3baa2a7d4c8de6d94 AS codex-build
WORKDIR /codex-build
COPY runtime/codex/package.json runtime/codex/package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --ignore-scripts
COPY runtime/codex/export-runtime.mjs ./
RUN node export-runtime.mjs /codex-runtime

FROM mirror.gcr.io/library/node:26-bookworm-slim@sha256:bc0a2afd3b74ce12222fc8bab99271e66257f021078f5f4a5d687a77d280c1d9 AS claude-build
WORKDIR /claude-build
COPY runtime/claude/package.json runtime/claude/package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --ignore-scripts
COPY runtime/claude/export-runtime.mjs ./
RUN node export-runtime.mjs /claude-runtime

FROM mirror.gcr.io/library/node:26-bookworm-slim@sha256:bc0a2afd3b74ce12222fc8bab99271e66257f021078f5f4a5d687a77d280c1d9 AS antigravity-build
WORKDIR /antigravity-build
COPY runtime/antigravity/manifest.json runtime/antigravity/export-runtime.mjs ./
RUN node export-runtime.mjs /antigravity-runtime

FROM mirror.gcr.io/library/node:26-bookworm-slim@sha256:bc0a2afd3b74ce12222fc8bab99271e66257f021078f5f4a5d687a77d280c1d9 AS agent-browser-build
WORKDIR /agent-browser-build
COPY runtime/agent-browser/package.json runtime/agent-browser/package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --ignore-scripts
COPY runtime/agent-browser/export-runtime.mjs ./
RUN node export-runtime.mjs /agent-browser-runtime

FROM mirror.gcr.io/library/python:3.14-slim-bookworm@sha256:48b13b003dda20b16f9442b8475aa05fe21bf6579a8c881db92ffb4d8fd20f83 AS semantic-model-build
WORKDIR /semantic-model-build
COPY runtime/semantic-model/manifest.json runtime/semantic-model/fetch.py ./
RUN python fetch.py /opt/models/multilingual-e5-small

FROM mirror.gcr.io/library/node:26-alpine@sha256:c6ad9e9c1d80f6eb607c26b4b0a132ff7a2344fad1c78ea3baa2a7d4c8de6d94 AS frontend-build
WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci
COPY frontend/ ./
RUN npm run build

FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

# Keep Python within the wheel support of the locked onnxruntime dependency.
# Install Playwright Chromium + OS deps in its own stage so app code and unrelated
# Python or AI runtime updates do not invalidate the Chromium layer.
FROM mirror.gcr.io/library/python:3.14-slim-bookworm@sha256:48b13b003dda20b16f9442b8475aa05fe21bf6579a8c881db92ffb4d8fd20f83 AS chromium-runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    SEMANTIC_MODEL_DIR=/opt/models/multilingual-e5-small \
    HF_HUB_DISABLE_TELEMETRY=1
WORKDIR /app
# Playwright ships its own Node runtime, which links against libatomic.
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 fonts-liberation fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*
COPY --from=uv /uv /uvx /bin/
COPY runtime/playwright/requirements.txt /tmp/playwright-requirements.txt
RUN --mount=type=cache,target=/root/.cache/uv \
    uv venv /tmp/pw-venv \
    && uv pip install --python /tmp/pw-venv/bin/python --no-cache -r /tmp/playwright-requirements.txt \
    && /tmp/pw-venv/bin/python -m playwright install --with-deps --only-shell chromium \
    && mkdir -p /opt/radius-chromium \
    && ln -sf "$(find /ms-playwright -maxdepth 3 -type f -name chrome-headless-shell | head -n 1)" /opt/radius-chromium/chrome-headless-shell \
    && test -x /opt/radius-chromium/chrome-headless-shell \
    && rm -rf /tmp/pw-venv /tmp/playwright-requirements.txt /var/lib/apt/lists/*
ENV AGENT_BROWSER_EXECUTABLE_PATH=/opt/radius-chromium/chrome-headless-shell \
    AGENT_BROWSER_NO_VERSION_CHECK=1

# Heavy, infrequently updated runtime layers (semantic model + AI CLI binaries).
# Each component is copied from its own build stage so updating one does not rebuild the others.
FROM chromium-runtime AS runtime-base
COPY --from=semantic-model-build /opt/models/multilingual-e5-small /opt/models/multilingual-e5-small
COPY --from=codex-build /codex-runtime /opt/radius-codex
COPY --from=claude-build /claude-runtime /opt/radius-claude
COPY --from=antigravity-build /antigravity-runtime /opt/radius-antigravity
COPY --from=agent-browser-build /agent-browser-runtime /opt/radius-agent-browser
ENV RADIUS_CODEX_BIN=/opt/radius-codex/bin/codex \
    RADIUS_CLAUDE_BIN=/opt/radius-claude/bin/claude \
    RADIUS_ANTIGRAVITY_BIN=/opt/radius-antigravity/bin/agy \
    RADIUS_AGENT_BROWSER_BIN=/opt/radius-agent-browser/bin/agent-browser \
    RADIUS_CODEX_STATE_DIR=/var/lib/radius/codex
RUN /opt/radius-codex/bin/codex --version \
    && test -x /opt/radius-codex/bin/codex-code-mode-host \
    && /opt/radius-claude/bin/claude --version \
    && /opt/radius-antigravity/bin/agy --version \
    && /opt/radius-agent-browser/bin/agent-browser --version

FROM runtime-base AS app
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --no-install-project
COPY alembic.ini ./
COPY hiring_scraper ./hiring_scraper
COPY fixtures ./fixtures
COPY scripts/ci/browser_sandbox_smoke.py /usr/local/bin/hiring-browser-sandbox-smoke.py
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev
COPY --from=frontend-build /frontend/dist ./frontend/dist
COPY extensions/application-companion ./extensions/application-companion
COPY scripts/build_extension.py ./scripts/build_extension.py
RUN .venv/bin/python scripts/build_extension.py --output frontend/dist/downloads
COPY docker/entrypoint.py /usr/local/bin/hiring-entrypoint.py
ENV PATH="/app/.venv/bin:$PATH"
EXPOSE 8000
ENTRYPOINT ["python", "/usr/local/bin/hiring-entrypoint.py"]
