# Modified by the Perspecular project; see NOTICE.
# The server: dashboard, webhook route and poller. Claude Code is not in this image.

# ── Stage 1: build the React UI ───────────────────────────────────
FROM node:20-slim@sha256:2cf067cfed83d5ea958367df9f966191a942351a2df77d6f0193e162b5febfc0 AS ui-builder
ARG CODEX_VERSION=0.145.0
WORKDIR /ui
COPY ui/mira/package.json ui/mira/package-lock.json ./
RUN npm ci --no-audit --no-fund
RUN npm install --global --no-audit --no-fund "@openai/codex@${CODEX_VERSION}"
COPY ui/mira/ ./
# The UI imports the branding file by its repo-relative path.
COPY src/mira/branding.json /src/mira/branding.json
RUN npm run build

# ── Stage 2: backend + bundled UI ─────────────────────────────────
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14
LABEL org.opencontainers.image.source="https://github.com/StevenTran0410/perspecular"
LABEL org.opencontainers.image.description="Self-hosted code review, documentation and audit of your repositories"
LABEL org.opencontainers.image.licenses="Apache-2.0"

WORKDIR /app
COPY pyproject.toml README.md LICENSE NOTICE /app/
COPY src /app/src
RUN pip install --no-cache-dir "/app[serve,bedrock,mcp]"

# Codex CLI is bundled for the optional codex-cli backend. Keep the version
# pinned above so image rebuilds do not silently change the review runtime.
COPY --from=ui-builder /usr/local/bin/node /usr/local/bin/node
COPY --from=ui-builder /usr/local/lib/node_modules/@openai/codex /usr/local/lib/node_modules/@openai/codex
RUN ln -s /usr/local/lib/node_modules/@openai/codex/bin/codex.js /usr/local/bin/codex

# Pull the built UI in from stage 1. webhooks.create_app() picks this up
# automatically and serves it at / with SPA fallback.
COPY --from=ui-builder /ui/dist /app/ui_dist

# The runner image uses the same uid, so either one may initialise the checkout volume.
RUN useradd --uid 10001 --user-group --no-create-home --home-dir /data app \
    && install -d -o app -g app /data /checkouts
ENV HOME=/data MIRA_INDEX_DIR=/data/indexes MIRA_CHECKOUT_DIR=/checkouts
USER 10001:10001

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('PORT', '8000'), timeout=4)"]
# ENTRYPOINT (not CMD) so `docker run … image --config /app/mira.yaml`
# appends the args to `mira serve` instead of replacing the command.
ENTRYPOINT ["mira", "serve"]
