# shree-media: the one image every Cloud Run Job runs (FFmpeg + Python workspace).
# M2-01 adds MediaPipe and faster-whisper models; this is the base that CI builds today.
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

# hadolint ignore=DL3008
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg libfribidi0 ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY contracts ./contracts
COPY media ./media
COPY jobs ./jobs
COPY orchestrator/pyproject.toml ./orchestrator/pyproject.toml
COPY services ./services
COPY evals/pyproject.toml ./evals/pyproject.toml
COPY tools ./tools
RUN mkdir -p orchestrator/shree_orchestrator evals/shree_evals \
    && touch orchestrator/shree_orchestrator/__init__.py evals/shree_evals/__init__.py \
    && uv sync --frozen --no-dev --package shree-jobs \
    && .venv/bin/python -c "from PIL import features; assert features.check_feature('raqm'), 'Pillow Raqm text layout unavailable (libfribidi0)'"

RUN useradd --create-home --uid 10001 runner
USER runner
ENV PATH="/app/.venv/bin:${PATH}"
ENTRYPOINT ["python", "-m", "shree_jobs"]
