# ruff: noqa: E501
"""Measuring delivered audio with the running ffmpeg: loudness (EBU R128), sample-exact decoding, lag,
residual against a reference, noise floor. Moved unchanged from ``scripts/dev/audio_repair.py``, where it
repaired the Dec 2026 batch (PRs #139-#144); render-job, qc-job and the repair tool share it.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import numpy as np

MAX_LAG_S = 0.05
NOISE_SR = 16000


class MasteringError(RuntimeError):
    pass


def ffmpeg(*args: str) -> str:
    """Run ffmpeg; returns stderr (where ebur128 reports). Raises with the tail of the log on failure."""
    p = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", *args], capture_output=True, text=True)  # noqa: S603,S607 - fixed tool
    if p.returncode:
        raise MasteringError(f"ffmpeg failed: {' '.join(args[:6])} ...\n{p.stderr[-1500:]}")
    return p.stderr


def loudness(path: Path, start: float | None = None, end: float | None = None) -> dict[str, float]:
    """EBU R128 of the first audio stream (optionally a span): integrated LUFS, LRA, true peak dBTP."""
    span = (["-ss", f"{start}"] if start is not None else []) + (["-to", f"{end}"] if end is not None else [])
    err = ffmpeg(*span, "-i", str(path), "-map", "0:a:0", "-af", "ebur128=peak=true:framelog=verbose", "-f", "null", "-")  # fmt: skip
    summary = err[err.rfind("Summary:") :]
    i = re.search(r"I:\s+(-?[\d.]+|-inf) LUFS", summary)
    lra = re.search(r"LRA:\s+([\d.]+) LU", summary)
    tp = re.search(r"True peak:\s+Peak:\s+(-?[\d.]+|-inf) dBFS", summary)
    if not (i and lra and tp):
        raise MasteringError(f"could not read the loudness summary of {path}")
    return {"I": float(i.group(1)), "LRA": float(lra.group(1)), "TP": float(tp.group(1))}


def stream_sha256(path: Path, spec: str) -> str:
    p = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-i", str(path), "-map", spec,  # noqa: S603,S607 - fixed tool
                        "-c", "copy", "-f", "streamhash", "-hash", "sha256", "-"], capture_output=True, text=True)  # fmt: skip
    if p.returncode:
        raise MasteringError(f"could not hash {spec} of {path}: {p.stderr[-500:]}")
    return p.stdout.strip()


def audio_info(path: Path) -> tuple[int, float]:
    """(sample rate, duration s) of the first audio stream."""
    p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=sample_rate,duration",  # noqa: S603,S607 - fixed tool
                        "-of", "json", str(path)], capture_output=True, text=True, check=True)  # fmt: skip
    s = json.loads(p.stdout)["streams"][0]
    return int(s["sample_rate"]), float(s["duration"])


def channels(path: Path) -> int:
    p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=channels",  # noqa: S603,S607 - fixed tool
                        "-of", "csv=p=0", str(path)], capture_output=True, text=True, check=True)  # fmt: skip
    return int(p.stdout.strip())


def _mono(raw: bytes, path: Path) -> np.ndarray:
    """The true average of the channels, decoded interleaved (ffmpeg's ``-ac 1`` sums stereo at 0.707 each:
    +3 dB on these recordings' identical channels, which inflated the 'above full scale' counts; residual and
    lag ratios were unaffected)."""
    ch = channels(path)
    x = np.frombuffer(raw, dtype=np.float32)
    return x[: len(x) // ch * ch].reshape(-1, ch).mean(axis=1, dtype=np.float32) if ch > 1 else x


def pcm(path: Path, start: float, seconds: float, sr: int) -> np.ndarray:
    """Mono float samples at ``sr``."""
    p = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{start}", "-t", f"{seconds}", "-i", str(path),  # noqa: S603,S607 - fixed tool
                        "-map", "0:a:0", "-ar", str(sr), "-f", "f32le", "-"], capture_output=True)  # fmt: skip
    if p.returncode:
        raise MasteringError(f"could not decode {path}: {p.stderr[-500:]!r}")
    return _mono(p.stdout, path)


def pcm_exact(path: Path, start: float, seconds: float, sr: int) -> np.ndarray:
    """Mono float samples at ``sr``, resampled from t=0 (soxr, as the repair does) and cut by sample index:
    sample-exact for a source at another rate, where ``-ss`` lands on a different sub-sample per point."""
    s0 = round(start * sr)
    af = f"aresample={sr}:resampler=soxr,asetpts=N/SR/TB,atrim=start_sample={s0}:end_sample={s0 + round(seconds * sr)}"
    p = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(path), "-map", "0:a:0", "-af", af,  # noqa: S603,S607 - fixed tool
                        "-f", "f32le", "-"], capture_output=True)  # fmt: skip
    if p.returncode:
        raise MasteringError(f"could not decode {path}: {p.stderr[-500:]!r}")
    return _mono(p.stdout, path)


def lag_samples(a: np.ndarray, b: np.ndarray, sr: int) -> int:
    """Lag of b against a (samples; positive = b late), by FFT cross-correlation within +-MAX_LAG_S."""
    max_lag = int(MAX_LAG_S * sr)
    n = min(len(a), len(b))
    if n <= 4 * max_lag or n < sr:
        raise MasteringError("not enough audio to check the alignment")
    a, b = a[:n].astype(np.float64), b[:n].astype(np.float64)
    if not (np.any(a) and np.any(b)):
        raise MasteringError("silent excerpt: cannot check the alignment")
    size = 1 << (2 * n - 1).bit_length()
    xc = np.fft.irfft(np.fft.rfft(b, size) * np.conj(np.fft.rfft(a, size)), size)
    lags = np.concatenate([xc[: max_lag + 1], xc[-max_lag:]])  # 0..max_lag, -max_lag..-1
    k = int(np.argmax(lags))
    return k if k <= max_lag else k - len(lags)


def pcm_channels(path: Path, start: float, seconds: float, sr: int) -> np.ndarray:
    """(samples, channels) at ``sr``, sample-exact like ``pcm_exact``."""
    s0 = round(start * sr)
    af = f"aresample={sr}:resampler=soxr,asetpts=N/SR/TB,atrim=start_sample={s0}:end_sample={s0 + round(seconds * sr)}"
    p = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(path), "-map", "0:a:0", "-af", af,  # noqa: S603,S607 - fixed tool
                        "-f", "f32le", "-"], capture_output=True)  # fmt: skip
    if p.returncode:
        raise MasteringError(f"could not decode {path}: {p.stderr[-500:]!r}")
    ch = channels(path)
    x = np.frombuffer(p.stdout, dtype=np.float32)
    return x[: len(x) // ch * ch].reshape(-1, ch)


def audio_offset(path: Path) -> float:
    """Audio start minus video start of a recording (s); the render puts the audio on the video clock."""
    p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,start_time", "-of", "json", str(path)],  # noqa: S603,S607 - fixed tool
                       capture_output=True, text=True, check=True)  # fmt: skip
    starts = {
        s["codec_type"]: float(s.get("start_time") or 0) for s in reversed(json.loads(p.stdout)["streams"])
    }
    return starts.get("audio", 0.0) - starts.get("video", 0.0)


def align_filter(lag: int, total: int) -> str:
    """Remove a measured delay of ``lag`` samples (negative: add one) and end at exactly ``total`` samples."""
    if lag > 0:
        head = f"atrim=start_sample={lag},asetpts=N/SR/TB,"
    elif lag < 0:
        head = f"adelay=delays={-lag}S:all=1,"
    else:
        head = ""
    return f"{head}apad,atrim=end_sample={total},asetpts=N/SR/TB"


def noise_floor_db(path: Path, r0: float, r1: float) -> float:
    """10th percentile of 400 ms RMS over the reading (its quietest moments: pauses, room tone)."""
    x = pcm(path, r0, r1 - r0, NOISE_SR)
    w = int(0.4 * NOISE_SR)
    n = len(x) // w
    if n < 10:
        raise MasteringError("reading too short for a noise estimate")
    rms = np.sqrt(np.mean(np.square(x[: n * w].reshape(n, w).astype(np.float64)), axis=1))
    return float(20 * np.log10(np.percentile(rms, 10) + 1e-9))


def compare_span(a: np.ndarray, b: np.ndarray) -> dict[str, float]:
    n = min(len(a), len(b))
    a, b = a[:n].astype(np.float64), b[:n].astype(np.float64)
    ra, rb = np.sqrt(np.mean(a * a)), np.sqrt(np.mean(b * b))
    if ra < 1e-6 and rb < 1e-6:
        return {"rms_change_db": 0.0, "correlation": 1.0}
    corr = float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-12))
    return {
        "rms_change_db": round(float(20 * np.log10((rb + 1e-12) / (ra + 1e-12))), 2),
        "correlation": round(corr, 4),
    }


def residual_db(ref: np.ndarray, out: np.ndarray, gain_db: float) -> float:
    """Energy of ``out - ref * gain`` relative to ``out`` (dB): what the processing added beyond the gain."""
    n = min(len(ref), len(out))
    ref, out = ref[:n].astype(np.float64) * 10 ** (gain_db / 20), out[:n].astype(np.float64)
    return float(10 * np.log10(np.sum((out - ref) ** 2) / (np.sum(out**2) + 1e-12) + 1e-12))
