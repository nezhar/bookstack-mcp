# bookstack-mcp over streamable HTTP with OAuth through Keycloak: MCP at /mcp, GET /health.
# It still needs BOOKSTACK_URL, the BookStack token (BOOKSTACK_TOKEN_ID_FILE and
# BOOKSTACK_TOKEN_SECRET_FILE for Docker secrets), BOOKSTACK_MCP_PUBLIC_URL and
# BOOKSTACK_MCP_OAUTH_ISSUER; see "Deploy with Docker" in the README and deploy/compose.yml.
#
# Base images are pinned by digest: change a tag and its digest together (Dependabot does).

FROM ghcr.io/astral-sh/uv:0.13.16@sha256:492bbd8e3e2c99944a4c1d7b27710e89394d969552b744997797029223094c09 AS uv

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS build

COPY --from=uv /uv /usr/local/bin/uv

# Byte-compile while installing, as the runtime's read-only filesystem keeps Python from writing
# .pyc files; use the image's Python, never a downloaded one; copy out of the cache mount, which
# is on another filesystem, instead of hard-linking.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

# The dependencies first, in a layer that only a change to uv.lock or pyproject.toml rebuilds.
# --locked: fail if uv.lock does not match pyproject.toml.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-dev --no-install-project

# Then the project, installed as a package rather than editable, so /app/.venv is all the
# runtime needs. uv leaves a world-writable lock file in the environment; it is not needed.
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable \
    && rm -f /app/.venv/.lock


FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

LABEL org.opencontainers.image.title="bookstack-mcp" \
      org.opencontainers.image.description="MCP server for BookStack, over streamable HTTP with OAuth through Keycloak" \
      org.opencontainers.image.source="https://github.com/nezhar/bookstack-mcp" \
      org.opencontainers.image.licenses="MIT"

# The base image ships the standard library without .pyc files, and the read-only root keeps
# Python from writing them, so every start would compile it again: compile it once here.
RUN stdlib="$(python -c 'import sysconfig; print(sysconfig.get_path("stdlib"))')" \
    && python -m compileall -q -j 0 "$stdlib" \
    && groupadd --gid 10001 bookstack-mcp \
    && useradd --no-log-init --uid 10001 --gid 10001 \
       --home-dir /nonexistent --no-create-home --shell /usr/sbin/nologin bookstack-mcp \
    && mkdir -m 0700 /data && chown 10001:10001 /data

# The accounts store's directory (BOOKSTACK_MCP_DB_PATH=/data/...): mount a volume here; a new
# named volume takes this owner and mode. The setting is not set in the image: the web UI stays
# opt-in.

# Owned by root: the server cannot change its own code, even on a writable filesystem.
COPY --from=build /app/.venv /app/.venv

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    BOOKSTACK_MCP_TRANSPORT=http \
    BOOKSTACK_MCP_HOST=0.0.0.0 \
    BOOKSTACK_MCP_PORT=8000

WORKDIR /app
USER 10001:10001
EXPOSE 8000

# Asks the server on 127.0.0.1, so BOOKSTACK_MCP_HOST must include it (0.0.0.0 does), and past
# any HTTP_PROXY. Its timeout leaves room for /health's own 5 s check of BookStack.
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request as r; r.build_opener(r.ProxyHandler({})).open('http://127.0.0.1:%s/health' % os.environ.get('BOOKSTACK_MCP_PORT', '8000'), timeout=8)"]

ENTRYPOINT ["bookstack-mcp"]
