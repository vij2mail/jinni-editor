"""Real decoding, not a fake (Dec 28, 2026): faster-whisper with a pinned tiny model on real Hindi speech
from the audio regression package. One process vs three "tasks" (each starting from another generator
state, like separate processes) must give byte-identical words. The tiny model falls back to sampling
on many segments, which is exactly what made the 1-task and 4-task Gemini runs differ."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from shree_evals import golden_audio as ga

MODEL = os.environ.get("SHREE_WHISPER_TEST_MODEL")  # CI: Systran/faster-whisper-tiny @ the pinned revision
REQUIRED = os.environ.get("SHREE_REQUIRE_WHISPER_TEST") == "1"  # CI: must run, never skip
pytestmark = [
    pytest.mark.golden,
    pytest.mark.skipif((MODEL is None or ga.root() is None) and not REQUIRED, reason="no test model / audio"),
]
VID, SHA = "fd8bc9bdad744be4b90b29f5220e784a", "a" * 64


def test_real_decoding_is_byte_identical_across_processes_and_order(tmp_path: Path) -> None:
    import ctranslate2
    from shree_media.audio import load_wav
    from shree_media.pauses import detect_pauses
    from shree_media.whisper import (
        WhisperSettings,
        decode_chunks,
        load_model,
        plan_chunks,
        shard_indices,
        transcribe_words,
    )

    assert MODEL and ga.root(), "SHREE_WHISPER_TEST_MODEL and SHREE_GOLDEN_AUDIO_ROOT are required"
    wav = tmp_path / "a16.wav"  # 70 s of her narration (Capricorn, after the shared opening)
    src = str(ga.root() / "capricorn-opening.flac")
    cmd = ["ffmpeg", "-v", "error", "-ss", "80", "-t", "70", "-i", src]
    subprocess.run([*cmd, "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)], check=True)
    x, sr = load_wav(wav)
    pauses = detect_pauses(wav, duration=len(x) / sr)
    n = len(plan_chunks(len(x) / sr, pauses))
    assert n >= 3
    model = load_model(WhisperSettings(cpu_threads=2), MODEL, verify=False)
    timings: list[dict] = []
    ctranslate2.set_random_seed(424242)  # whatever state the process is in
    single = transcribe_words(wav, pauses, video_id=VID, source_sha256=SHA, cache_dir=tmp_path / "single",
                              model_factory=lambda s: model, timings=timings)  # fmt: skip
    assert sum(t.get("fallback_segments", 0) for t in timings if t["step"] == "chunk") > 0, (
        "no sampling: proves nothing"
    )

    shared = tmp_path / "shared"
    shared.mkdir()
    for i in reversed(range(3)):  # other order, other generator states
        ctranslate2.set_random_seed(1000 + i)
        own = tmp_path / f"task{i}"
        decode_chunks(x, pauses, cache_dir=own, model_factory=lambda s: model, only=shard_indices(n, i, 3))
        for f in own.glob("whisper_*.json"):
            (shared / f.name).write_bytes(f.read_bytes())

    def no_model(s: WhisperSettings) -> object:
        raise AssertionError("every chunk should come from the tasks")

    merged = transcribe_words(
        wav, pauses, video_id=VID, source_sha256=SHA, cache_dir=shared, model_factory=no_model
    )
    assert merged.model_dump_json(indent=2) == single.model_dump_json(indent=2)
