# shree-media: the one image every Cloud Run Job runs (intake, analyze, assets, render, qc).
# FFmpeg, MediaPipe (Shimmer), faster-whisper and both models are baked in, so a job never downloads
# anything at run time (HF_HUB_OFFLINE). Every downloaded file is pinned by SHA-256 (jobs/fetch_models.py).
# Budget: < 3.0 GB uncompressed (checked in CI, "docker build (shree-media)"); the Whisper medium
# weights alone are 1.53 GB, kept as-is because the golden Whisper data was made with them.

# ---- models: fetched once, verified, copied into the final image ----------------------------------
FROM python:3.12-slim-bookworm AS models

COPY jobs/fetch_models.py /tmp/fetch_models.py
RUN python /tmp/fetch_models.py /models \
    && chmod -R a=rX /models

# ---- build: the locked Python environment (no dev tools) ------------------------------------------
FROM python:3.12-slim-bookworm AS build

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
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
    && uv sync --frozen --no-dev --no-editable --package shree-jobs \
    && find .venv -type d -name tests -path "*/site-packages/*" -prune -exec rm -rf {} +

# ---- runtime ------------------------------------------------------------------------------------
FROM python:3.12-slim-bookworm

# ffmpeg; libfribidi0 = Pillow's Raqm text layout (cards measured like the approved ones);
# libegl1/libgles2/libgl1 = what MediaPipe's Face Landmarker loads, even on CPU.
# hadolint ignore=DL3008
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg libfribidi0 libegl1 libgles2 libgl1 ca-certificates \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:${PATH}" \
    HF_HUB_OFFLINE=1 \
    SHREE_WHISPER_MODEL_DIR=/opt/models/whisper-medium \
    SHREE_FACE_MODEL=/opt/models/face_landmarker.task

WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY --from=models /models /opt/models
RUN python -c "from PIL import features; assert features.check_feature('raqm'), 'Pillow Raqm text layout unavailable (libfribidi0)'" \
    && useradd --create-home --uid 10001 runner

USER runner
ENTRYPOINT ["python", "-m", "shree_jobs"]
