# Build context: the repository root (the image needs data/ and eval/ next to backend/).
# The root .dockerignore is an allowlist, so .env files and .git never reach this build.
FROM ghcr.io/astral-sh/uv:0.8.4 AS uv

FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    MODEL_CACHE_DIR=/opt/models \
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
    LIBRARY_EMBEDDING_MODEL=BAAI/bge-small-en-v1.5 \
    LIBRARY_EMBEDDING_REVISION=aa8f8b060edb00e03bfdd08813a2949946c8ba55

COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app/backend

# Dependencies first, so code changes do not reinstall them. The uv cache is a build-time
# cache mount, so it never ends up in the image.
COPY backend/pyproject.toml backend/uv.lock backend/.python-version ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --no-install-project

# P3: fetch the embedding model weights at image build time into a cache dir readable by
# the non-root `app` user, then fail the build unless the fetched snapshot is the pinned
# revision (ADR-003). The runtime offline flags above keep fastembed from downloading (CC5).
RUN mkdir -p "${MODEL_CACHE_DIR}" && \
    HF_HUB_OFFLINE=0 TRANSFORMERS_OFFLINE=0 \
      python -c "import os; from fastembed import TextEmbedding; \
TextEmbedding(model_name=os.environ['LIBRARY_EMBEDDING_MODEL'], \
cache_dir=os.environ['MODEL_CACHE_DIR'])" && \
    test "$(cat "${MODEL_CACHE_DIR}"/models--*/refs/main)" = "${LIBRARY_EMBEDDING_REVISION}"

COPY backend/ ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev
COPY data/ /app/data/
COPY eval/ /app/eval/

RUN useradd --system --uid 10001 --no-create-home app && \
    chown -R app:app "${MODEL_CACHE_DIR}"
USER app

# The git SHA shown by GET /api/meta; set it at build time:
#   APP_GIT_SHA=$(git rev-parse --short HEAD) docker compose build
# Declared last so a new SHA does not invalidate the dependency and model layers.
ARG APP_GIT_SHA=dev
ENV APP_GIT_SHA=${APP_GIT_SHA}

EXPOSE 8000
CMD ["uvicorn", "proposal_agent.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
