# =============================================================================
# Build stage: Python wheels and the pinned `ob` CLI (npm obsidian-headless)
# =============================================================================
FROM python:3.14-slim AS builder

WORKDIR /build

# Node 22 (node + npm) from the official image; only the node binary reaches the runtime stage.
COPY --from=node:22-slim /usr/local/bin/node /usr/local/bin/node
COPY --from=node:22-slim /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm

# Build wheels for the project and its runtime dependencies (declared in pyproject.toml)
COPY pyproject.toml ./
COPY src/ ./src/
RUN pip install --upgrade pip && \
    pip wheel --no-cache-dir --wheel-dir /wheels .

# Install `ob` from the lockfile with the repo .npmrc in effect (ignore-scripts=true,
# release-age cooldown). better-sqlite3 is the one package whose install step runs
# (approved exception, DECISIONS.md "ob CLI findings" 9): its install script runs
# prebuild-install, which downloads the prebuilt addon for this Node ABI. Scripts are
# enabled for that single command only. The require() fails the build if the addon
# does not load.
WORKDIR /opt/ob
COPY package.json package-lock.json .npmrc ./
RUN npm ci --omit=dev --no-audit --no-fund && \
    npm rebuild better-sqlite3 --ignore-scripts=false --no-audit --no-fund && \
    node -e "require('better-sqlite3')(':memory:').close()" && \
    node node_modules/.bin/ob --version && \
    rm -rf /root/.npm

# =============================================================================
# Runtime stage: Python app, node binary, `ob`, tini
# =============================================================================
FROM python:3.14-slim

LABEL org.opencontainers.image.title="obsidian-mcp" \
      org.opencontainers.image.description="MCP server for an Obsidian vault kept in sync with Obsidian headless sync"

WORKDIR /app

# tini is PID 1 so the `ob` processes the sync supervisor kills are reaped (DECISIONS.md 8).
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    tini \
    && rm -rf /var/lib/apt/lists/* \
    && apt-get clean

COPY --from=node:22-slim /usr/local/bin/node /usr/local/bin/node

# Install the pre-built wheels from the builder stage (bind-mounted, so they do not
# add a layer). pip byte-compiles everything it installs, so nothing needs to be
# written at runtime.
RUN --mount=type=bind,from=builder,source=/wheels,target=/wheels \
    pip install --upgrade pip && \
    pip install --no-cache-dir --no-deps /wheels/*.whl

COPY --from=builder /opt/ob/node_modules /opt/ob/node_modules

# Non-root user (the Helm chart runs as uid/gid 1000). /data is the only writable
# path besides /tmp; creating it here gives a fresh named volume the right owner.
RUN groupadd -g 1000 mcp && \
    useradd -u 1000 -g 1000 -M -d /data/home -s /usr/sbin/nologin mcp && \
    mkdir -p /data/home /data/vault && \
    chown -R mcp:mcp /data
USER mcp

ENV PATH="/opt/ob/node_modules/.bin:${PATH}"
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1
# All interfaces, so the server requires MCP_API_KEY: without a key it refuses any
# non-loopback bind and exits 1 (DECISIONS.md 13).
ENV HOST=0.0.0.0
ENV PORT=8080
ENV HOME=/data/home
ENV XDG_CONFIG_HOME=/data/home/.config
ENV VAULT_PATH=/data/vault

EXPOSE 8080

# Lightweight health check that doesn't trigger service initialization
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '8080') + '/app/health', timeout=2).read()" || exit 1

ENTRYPOINT ["tini", "--"]
# server_remote.main() runs uvicorn with uvloop/httptools, no access log, no server
# header and a 10 s graceful shutdown (DECISIONS.md 9). It is the only start path
# that applies the auth and bind checks (no module-level app; DECISIONS.md 14).
CMD ["python", "-m", "src.server_remote"]
