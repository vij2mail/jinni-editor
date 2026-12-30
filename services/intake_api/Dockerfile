# intake-api (M4-01): turns a finished upload into one cloud run. Small image: contracts +
# orchestrator (+ ADK, a dependency); no media stack (ffmpeg, Whisper, MediaPipe live only in shree-media).
FROM python:3.12-slim-bookworm AS build

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY contracts ./contracts
COPY orchestrator ./orchestrator
COPY services/intake_api ./services/intake_api
COPY services/callback_api/pyproject.toml ./services/callback_api/pyproject.toml
# the other workspace members only need their pyproject files for uv to resolve the workspace
COPY media/pyproject.toml ./media/pyproject.toml
COPY jobs/pyproject.toml ./jobs/pyproject.toml
COPY services/review_ui/pyproject.toml ./services/review_ui/pyproject.toml
COPY evals/pyproject.toml ./evals/pyproject.toml
COPY tools/jinni_uploader/pyproject.toml ./tools/jinni_uploader/pyproject.toml
RUN uv sync --frozen --no-dev --no-editable --package intake-api \
    && find .venv -type d -name tests -path "*/site-packages/*" -prune -exec rm -rf {} +

FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:${PATH}"
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
RUN useradd --create-home --uid 10001 runner
USER 10001:10001
EXPOSE 8080
CMD ["sh", "-c", "exec uvicorn intake_api.app:app --host 0.0.0.0 --port ${PORT:-8080} --no-access-log"]
