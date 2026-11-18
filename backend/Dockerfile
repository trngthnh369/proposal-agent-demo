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
    PATH=/opt/venv/bin:$PATH

COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app/backend

# Dependencies first, so code changes do not reinstall them. The uv cache is a build-time
# cache mount, so it never ends up in the image.
COPY backend/pyproject.toml backend/uv.lock backend/.python-version ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --no-install-project

COPY backend/ ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev
COPY data/ /app/data/
COPY eval/ /app/eval/

RUN useradd --system --uid 10001 --no-create-home app
USER app

EXPOSE 8000
CMD ["uvicorn", "proposal_agent.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
