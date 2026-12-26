# upload-api (M4-06): phone batch upload page + API, behind IAP. Contracts + uploader + media (probe
# parsing only) and ffprobe; no Whisper, MediaPipe or orchestrator.
FROM python:3.12-slim-bookworm AS build

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY contracts ./contracts
COPY media ./media
COPY tools/jinni_uploader ./tools/jinni_uploader
COPY services/upload_api ./services/upload_api
# the other workspace members only need their pyproject files for uv to resolve the workspace
COPY orchestrator/pyproject.toml ./orchestrator/pyproject.toml
COPY jobs/pyproject.toml ./jobs/pyproject.toml
COPY services/intake_api/pyproject.toml ./services/intake_api/pyproject.toml
COPY services/callback_api/pyproject.toml ./services/callback_api/pyproject.toml
COPY services/review_ui/pyproject.toml ./services/review_ui/pyproject.toml
COPY evals/pyproject.toml ./evals/pyproject.toml
RUN uv sync --frozen --no-dev --no-editable --package upload-api \
    && find .venv -type d -name tests -path "*/site-packages/*" -prune -exec rm -rf {} +

FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:${PATH}"
# ffprobe reads the stored original from Cloud Storage over HTTPS (server-side probe for phone uploads)
# hadolint ignore=DL3008
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
RUN useradd --create-home --uid 10001 runner
USER runner
EXPOSE 8080
CMD ["sh", "-c", "exec uvicorn upload_api.app:app --host 0.0.0.0 --port ${PORT:-8080} --no-access-log --proxy-headers"]
