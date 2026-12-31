# shree-media: the one image every Cloud Run Job runs (intake, analyze, assets, render, qc).
# FFmpeg (pinned, built from source), MediaPipe (Shimmer), faster-whisper and the Face Landmarker are baked in. The Whisper medium
# model (1.53 GB) is not: only analyze-job uses it, reading it from the library bucket through a
# read-only Cloud Storage volume mount at $SHREE_MODELS_DIR (checked against pinned SHA-256s before
# loading). Downloads are pinned in media/shree_media/data/models.json (jobs/fetch_models.py).
# Budget: < 1.0 GB as measured in CI ("docker build (shree-media)").

# ---- models: fetched once, verified, copied into the final image ----------------------------------
FROM python:3.15-slim-bookworm AS models

COPY media/shree_media/data/models.json /tmp/media/shree_media/data/models.json
COPY jobs/fetch_models.py /tmp/jobs/fetch_models.py
RUN python /tmp/jobs/fetch_models.py fetch face-landmarker /models \
    && chmod -R a=rX /models

# ---- ffmpeg: the pinned build (media/shree_media/data/ffmpeg.json, M2-14), from source, SHA-256 checked --
# Debian's package used to be taken as it came; the Dec 2026 batch rendered its narration at -35.4 LUFS with
# it. scripts/ffmpeg/build.sh is the same script CI's golden job runs, so tests and jobs use one ffmpeg.
FROM python:3.15-slim-bookworm AS ffmpeg

# hadolint ignore=DL3008
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential nasm pkg-config curl ca-certificates \
       libx264-dev libvpx-dev libsoxr-dev zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*
COPY media/shree_media/data/ffmpeg.json /tmp/ffmpeg.json
COPY scripts/ffmpeg/build.sh /tmp/build.sh
RUN /tmp/build.sh /opt/ffmpeg /tmp/ffmpeg.json

# ---- build: the locked Python environment (no dev tools) ------------------------------------------
FROM python:3.15-slim-bookworm AS build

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
FROM python:3.15-slim-bookworm

# libx264/libvpx/libsoxr = the pinned ffmpeg's runtime libraries (built in the ffmpeg stage);
# libfribidi0 = Pillow's Raqm text layout (cards measured like the approved ones);
# libegl1/libgles2/libgl1 = what MediaPipe's Face Landmarker loads, even on CPU.
# hadolint ignore=DL3008
RUN apt-get update \
    && apt-get install -y --no-install-recommends libx264-164 libvpx7 libsoxr0 zlib1g \
       libfribidi0 libegl1 libgles2 libgl1 ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ffmpeg /opt/ffmpeg/bin/ffmpeg /opt/ffmpeg/bin/ffprobe /usr/local/bin/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:${PATH}" \
    HF_HUB_OFFLINE=1 \
    SHREE_MODELS_DIR=/mnt/models \
    SHREE_FACE_MODEL=/opt/models/face-landmarker/face_landmarker.task

WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY --from=models /models /opt/models
RUN python -c "from PIL import features; assert features.check_feature('raqm'), 'Pillow Raqm text layout unavailable (libfribidi0)'" \
    && useradd --create-home --uid 10001 runner

USER 10001:10001
ENTRYPOINT ["python", "-m", "shree_jobs"]
