"""``python -m shree_jobs.smoke``: prove the image has everything a job needs, offline.

Run by CI on the built image with ``--network none`` and the Whisper model mounted read-only at
``$SHREE_MODELS_DIR`` (as the library bucket is on Cloud Run): checks the model's SHA-256s, loads and
runs it, opens the baked-in Face Landmarker on a frame, checks OpenCV, Pillow's Raqm layout and ffmpeg.
"""

import os
import sys
import time
from pathlib import Path

import numpy as np


def _assert_read_only(folder: Path) -> None:
    """The job must not be able to write the model folder (read-only volume on Cloud Run, :ro in CI)."""
    probe = folder / ".smoke-write-test"
    try:
        probe.write_bytes(b"")
    except OSError:
        return
    probe.unlink(missing_ok=True)
    raise AssertionError(f"{folder} is writable: the models mount must be read-only")


def main() -> int:
    t = time.monotonic()
    from shree_media.models import mounted_dir
    from shree_media.whisper import WhisperSettings, load_model

    settings = WhisperSettings()
    folder = mounted_dir("whisper-medium")
    model = load_model(settings, folder)  # SHA-256s checked first
    segments, _ = model.transcribe(np.zeros(2 * 16_000, np.float32), **settings.kwargs())
    list(segments)
    _assert_read_only(folder)
    took = time.monotonic() - t
    print(f"whisper: {folder} not writable, SHA-256 ok")
    print(f"whisper: {settings.model_size} {settings.compute_type} loaded and ran in {took:.1f} s")

    import mediapipe as mp
    from mediapipe.tasks import python as mpt
    from mediapipe.tasks.python import vision

    opts = vision.FaceLandmarkerOptions(
        base_options=mpt.BaseOptions(
            model_asset_path=os.environ["SHREE_FACE_MODEL"], delegate=mpt.BaseOptions.Delegate.CPU
        ),
        running_mode=vision.RunningMode.IMAGE,
    )
    with vision.FaceLandmarker.create_from_options(opts) as landmarker:
        frame = mp.Image(image_format=mp.ImageFormat.SRGB, data=np.zeros((360, 640, 3), np.uint8))
        landmarker.detect(frame)
    print("mediapipe: face landmarker ok")

    import cv2
    from PIL import features

    assert features.check_feature("raqm"), "Pillow Raqm text layout unavailable (libfribidi0)"
    from shree_media.ffmpeg import run_tool

    version = run_tool(["ffmpeg", "-hide_banner", "-version"]).splitlines()[0]
    print(f"opencv {cv2.__version__}; raqm ok; {version}")
    from shree_media.ffmpeg_pin import problems

    assert not (bad := problems()), f"ffmpeg is not the pinned build: {bad}"
    print("ffmpeg: pinned build ok (encoders, decoders, filters, libraries)")

    # Job runtime clients import (no network: the smoke test runs with --network none).
    import google.cloud.firestore
    import google.cloud.pubsub_v1
    import google.cloud.storage  # noqa: F401

    print("runtime: storage, firestore, pubsub clients ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
