# ruff: noqa: E501
"""Diagnostic only (branch diag/whisper-xcpu, never merged): is Whisper decoding byte-identical across real
CPUs (AMD / Intel GitHub runners vs a local Intel Sapphire Rapids), unpinned vs pinned maths libraries?

A deterministic speech-like signal (no media, no private data: numpy PCG64, quantised to int16; its SHA-256
proves every machine decodes the same samples), fixed pauses (no ffmpeg), the SHA-pinned faster-whisper
medium and the production code path (shree_media.whisper: settings, per-chunk seed, retry). Each mode runs
in a fresh process.

    python scripts/diag/whisper_xcpu.py MODEL_DIR MODE   # int8 | int8-pinned | float32 | float32-pinned
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

PIN = {"CT2_USE_MKL": "1", "CT2_FORCE_CPU_ISA": "AVX2", "MKL_CBWR": "AVX2,STRICT"}
# mode -> (compute type, environment). float32 is a DIAGNOSTIC here only: production stays int8.
MODES = {
    "int8": ("int8", {}),
    "int8-pinned": ("int8", PIN),
    "float32": ("float32", {}),
    "float32-pinned": ("float32", PIN),
    # int16: exact integer accumulation on every ISA (no int16 saturation as in AVX2 int8 kernels); MKL only,
    # so AMD hosts are told to use MKL too (CTranslate2's default there is oneDNN, which has no int16)
    "int16": ("int16", {"CT2_USE_MKL": "1"}),
    "int8-mkl": ("int8", {"CT2_USE_MKL": "1"}),
    # one GEMM library on every vendor: oneDNN (CTranslate2's default on AMD), also on Intel
    "int8-onednn": ("int8", {"CT2_USE_MKL": "0"}),
    "int8-onednn-avx2": ("int8", {"CT2_USE_MKL": "0", "ONEDNN_MAX_CPU_ISA": "AVX2", "CT2_FORCE_CPU_ISA": "AVX2"}),
}
PAUSES = [(14.0, 14.7), (29.3, 30.0), (44.6, 45.4)]
VOWELS = [
    (730, 1090, 2440),
    (270, 2290, 3010),
    (300, 870, 2240),
    (530, 1840, 2480),
    (570, 840, 2410),
    (440, 1020, 2240),
]


def signal(seconds: float = 60.0, sr: int = 16_000) -> np.ndarray:
    rng = np.random.default_rng(2026)
    out = np.zeros(int(seconds * sr))
    t0 = 0.0
    while t0 < seconds - 0.4:
        if any(a <= t0 < b for a, b in PAUSES):
            t0 = next(b for a, b in PAUSES if a <= t0 < b)
            continue
        n = int(rng.uniform(0.07, 0.28) * sr)
        f0 = rng.uniform(110, 210)
        f1, f2, f3 = VOWELS[int(rng.integers(len(VOWELS)))]
        t = np.arange(n) / sr
        seg = sum(
            np.exp(-((((k * f0) - f) / 120.0) ** 2)) * np.sin(2 * np.pi * k * f0 * t)
            for k in range(1, 30)
            for f in (f1, f2, f3)
        )
        seg *= np.hanning(n)
        i = int(t0 * sr)
        if not any(a * sr <= i + n and i <= b * sr for a, b in PAUSES):
            out[i : i + n] += seg[: len(out) - i]
        t0 += n / sr + (rng.uniform(0.15, 0.45) if rng.random() < 0.15 else 0.0)
    out += rng.normal(0, 0.003, out.size)
    q = np.round(np.clip(out / (np.max(np.abs(out)) * 1.25), -1, 1) * 32767).astype(np.int16)
    return q


def cpu() -> dict:
    info = Path("/proc/cpuinfo").read_text() if Path("/proc/cpuinfo").exists() else ""
    model = next(
        (ln.split(":", 1)[1].strip() for ln in info.splitlines() if ln.startswith("model name")), "?"
    )
    flags = set(next((ln.split(":", 1)[1].split() for ln in info.splitlines() if ln.startswith("flags")), []))
    return {
        "model": model,
        "cores": os.cpu_count(),
        "isa": [f for f in ("avx2", "avx512f", "avx512_vnni", "avx512_bf16", "amx_int8") if f in flags],
    }


def one(model_dir: str, mode: str) -> dict:
    import resource
    import time

    import ctranslate2
    import shree_media.whisper as wh

    compute_type = MODES[mode][0]
    q = signal()
    x = q.astype(np.float32) / 32768
    settings = wh.WhisperSettings(compute_type=compute_type)  # everything else: production defaults
    t0 = time.monotonic()
    model = wh.load_model(settings, model_dir, verify=False)
    load_s = time.monotonic() - t0
    timings: list[dict] = []
    t1 = time.monotonic()
    with tempfile.TemporaryDirectory() as d:
        words = wh.decode_chunks(
            x, PAUSES, cache_dir=d, settings=settings, model_factory=lambda s: model, timings=timings
        )
        files = {
            f.name: hashlib.sha256(f.read_bytes()).hexdigest()[:12]
            for f in sorted(Path(d).glob("whisper_*.json"))
        }
    decode_s = time.monotonic() - t1
    allw = [w.model_dump() for i in sorted(words) for w in words[i]]
    text = " ".join(w["text"] for w in allw)
    return {
        "mode": mode,
        "compute_type": compute_type,
        "env": MODES[mode][1],
        "load_s": round(load_s, 1),
        "decode_s": round(decode_s, 1),
        "peak_rss_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024),
        "text": text,
        "text_sha": hashlib.sha256(text.encode()).hexdigest()[:16],
        "pcm_sha": hashlib.sha256(q.tobytes()).hexdigest()[:16],
        "ct2": ctranslate2.__version__,
        "chunks": files,
        "all_words_sha": hashlib.sha256(json.dumps(allw, ensure_ascii=False).encode()).hexdigest()[:16],
        "words": len(allw),
        "sampled": sum(t.get("fallback_segments", 0) for t in timings if t.get("step") == "chunk"),
        "retried": [t["index"] for t in timings if t.get("step") == "chunk" and t.get("retried")],
    }


def main() -> int:
    """python whisper_xcpu.py MODEL_DIR MODE: one mode per process, its environment set before ctranslate2 loads."""
    model_dir, mode = sys.argv[1], sys.argv[2]
    if "--child" in sys.argv:
        print("RESULT " + json.dumps(one(model_dir, mode), ensure_ascii=False), flush=True)
        return 0
    cmd = [sys.executable, __file__, model_dir, mode, "--child"]
    p = subprocess.run(cmd, env={**os.environ, **MODES[mode][1]}, capture_output=True, text=True)  # noqa: S603
    if p.returncode != 0:
        print(p.stdout[-2000:], p.stderr[-4000:], file=sys.stderr)
        return p.returncode
    res = json.loads(next(ln for ln in p.stdout.splitlines() if ln.startswith("RESULT "))[7:])
    print("XCPU " + json.dumps({"cpu": cpu(), **res}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
