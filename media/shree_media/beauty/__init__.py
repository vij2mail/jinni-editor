"""Shimmer beauty engine (port of the laptop's tools/beauty) with a chunked, resumable runner.
Needs the ``beauty`` extra (opencv-python-headless, mediapipe)."""

from shree_media.beauty.presets import load_preset, needs_face, preset_hash
from shree_media.beauty.runner import Chunk, Job, chunk_done, concat, plan_chunks, run, run_chunk

__all__ = [
    "Chunk",
    "Job",
    "chunk_done",
    "concat",
    "load_preset",
    "needs_face",
    "plan_chunks",
    "preset_hash",
    "run",
    "run_chunk",
]
