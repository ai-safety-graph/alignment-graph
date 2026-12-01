# Base image pinned by patch tag AND digest so a rebuild can't silently pick
# up a different Python/Debian; Dependabot (.github/dependabot.yml) opens PRs
# to bump the digest. Keep it identical to Dockerfile.pipeline's.
ARG PYTHON_IMAGE=python:3.12.16-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

# --- build stage: resolve deps from uv.lock into /app/.venv ------------------
FROM ${PYTHON_IMAGE} AS build

COPY --from=ghcr.io/astral-sh/uv:0.8.14 /uv /bin/uv

# Compile bytecode at build time (faster cold start), copy rather than
# hardlink from uv's cache (the cache is a separate mount), and never let uv
# download its own Python: the venv must use the base image's interpreter.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0

WORKDIR /app

# Dependencies first, project second, so code-only changes reuse the deps
# layer. --frozen installs exactly what uv.lock pins (the versions CI tests)
# and fails rather than re-resolving if the lock is out of date.
#
# Base deps only (psycopg2-binary, pgvector, fastapi, uvicorn, slowapi). The
# "pipeline" and "llm" extras (transformers, torch, umap...) are intentionally
# NOT installed -- see pyproject.toml. numpy still comes in via pgvector, but
# anything the API imports must lazy-import the pipeline-only heavy deps.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project

COPY README.md ./
COPY src ./src
# --no-editable: install the package into the venv so the runtime stage needs
# only /app/.venv, not the source tree.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-editable

# --- runtime stage -----------------------------------------------------------
FROM ${PYTHON_IMAGE}

RUN useradd --create-home --uid 10001 app
WORKDIR /app
COPY --from=build --chown=app:app /app/.venv /app/.venv
RUN chown app:app /app

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    API_HOST=0.0.0.0

USER app

EXPOSE 8000

# Railway injects $PORT at runtime; fall back to 8000 for local `docker run`.
CMD ["sh", "-c", "uvicorn aisafety_pipeline.api.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
