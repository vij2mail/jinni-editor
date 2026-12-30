# review-ui (M5-02): the owner's approval page behind IAP. Small image: contracts + orchestrator (layout,
# Cloud Storage reads; + ADK, a dependency) + FastAPI/Jinja2; no media stack.
FROM python:3.12-slim-bookworm AS build

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY contracts ./contracts
COPY orchestrator ./orchestrator
COPY services/review_ui ./services/review_ui
# the other workspace members only need their pyproject files for uv to resolve the workspace
COPY services/intake_api/pyproject.toml ./services/intake_api/pyproject.toml
COPY services/callback_api/pyproject.toml ./services/callback_api/pyproject.toml
COPY media/pyproject.toml ./media/pyproject.toml
COPY jobs/pyproject.toml ./jobs/pyproject.toml
COPY evals/pyproject.toml ./evals/pyproject.toml
COPY tools/jinni_uploader/pyproject.toml ./tools/jinni_uploader/pyproject.toml
RUN uv sync --frozen --no-dev --no-editable --package review-ui \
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
CMD ["sh", "-c", "exec uvicorn review_ui.app:app --host 0.0.0.0 --port ${PORT:-8080} --no-access-log"]
