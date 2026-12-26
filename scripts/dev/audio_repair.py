# ruff: noqa: E501
"""DEV only: audio-only loudness repair of a delivered edit. The video stream is copied, never re-encoded.

    uv run python scripts/dev/audio_repair.py EDIT.mp4 OUT.mp4 --reading START END [--target -16] [--tp -1.5]

For an edit whose narration came out too quiet (Capricorn, Dec 2026: -22.3 LUFS against the -15 LUFS the
voice chain aims for). Only the reading's audio is brought to ``--target`` (integrated LUFS) with one static
gain, so the narration keeps its natural dynamics; the intro / welcome / DISCLAIMER and the THANK YOU end card
keep their recorded level. Short ramps (``--ramp`` s) at the reading's edges avoid a step. Then a limiter at
4x oversampling (a true-peak approximation) keeps every peak of the whole file at or below ``--tp`` dBTP,
which the recordings' own audio already exceeds (decoded float samples above full scale).

``--reading START END`` are EDIT-time seconds of the reading (for an edit with no cuts they equal the
original's: Capricorn 15.833 777.433).

Safety: OUT must not exist (create-only) and must differ from EDIT; nothing is overwritten. The result is
written to a temporary file next to OUT and kept only if it passes: the video packets are identical to the
edit's (SHA-256 of the copied stream), the audio duration equals the edit's (+-1 audio frame), the reading
measures ``--target`` +-0.5 LU, the whole file's true peak is <= ``--tp``, and the repaired audio lines up
with the edit's audio at lag 0 (cross-correlation over the reading). If the true peak is still too high after
the AAC encode, the limiter is lowered by 0.5 dB and the encode repeated (at most 4 tries). A JSON report is
written next to OUT.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np

SR = 48000
OVERSAMPLE = 4


class RepairError(RuntimeError):
    pass


def ffmpeg(*args: str) -> str:
    """Run ffmpeg; returns stderr (where ebur128/astats report). Raises with the tail of the log on failure."""
    p = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", *args], capture_output=True, text=True)  # noqa: S603,S607 - fixed tool
    if p.returncode:
        raise RepairError(f"ffmpeg failed: {' '.join(args[:6])} ...\n{p.stderr[-1500:]}")
    return p.stderr


def loudness(path: Path, start: float | None = None, end: float | None = None) -> dict[str, float]:
    """EBU R128 of the first audio stream (optionally a span): integrated LUFS, LRA, true peak dBTP."""
    span = (["-ss", f"{start}"] if start is not None else []) + (["-to", f"{end}"] if end is not None else [])
    err = ffmpeg(
        *span, "-i", str(path), "-map", "0:a:0", "-af", "ebur128=peak=true:framelog=quiet", "-f", "null", "-"
    )
    summary = err[err.rfind("Summary:") :]
    i = re.search(r"I:\s+(-?[\d.]+|-inf) LUFS", summary)
    lra = re.search(r"LRA:\s+([\d.]+) LU", summary)
    tp = re.search(r"True peak:\s+Peak:\s+(-?[\d.]+|-inf) dBFS", summary)
    if not (i and lra and tp):
        raise RepairError(f"could not read the loudness summary of {path}")
    return {"I": float(i.group(1)), "LRA": float(lra.group(1)), "TP": float(tp.group(1))}


def _stdout_hash(path: Path, spec: str) -> str:
    p = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-i", str(path), "-map", spec,  # noqa: S603,S607 - fixed tool
                        "-c", "copy", "-f", "streamhash", "-hash", "sha256", "-"], capture_output=True, text=True)  # fmt: skip
    if p.returncode:
        raise RepairError(f"could not hash {spec} of {path}: {p.stderr[-500:]}")
    return p.stdout.strip()


def duration(path: Path, stream: str) -> float:
    p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", stream, "-show_entries", "stream=duration",  # noqa: S603,S607 - fixed tool
                        "-of", "csv=p=0", str(path)], capture_output=True, text=True, check=True)  # fmt: skip
    return float(p.stdout.strip().splitlines()[0])


def pcm(path: Path, start: float, seconds: float) -> np.ndarray:
    p = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{start}", "-t", f"{seconds}", "-i", str(path),  # noqa: S603,S607 - fixed tool
                        "-map", "0:a:0", "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"], capture_output=True, check=True)  # fmt: skip
    return np.frombuffer(p.stdout, dtype=np.float32)


def lag_samples(a: np.ndarray, b: np.ndarray, max_lag: int = 2400) -> int:
    """Lag of b against a (samples), by normalised cross-correlation within +-max_lag."""
    n = min(len(a), len(b)) - 2 * max_lag
    if n <= SR // 2:
        raise RepairError("not enough audio to check the alignment")
    ref = a[max_lag : max_lag + n]
    best, lag = -np.inf, 0
    for k in range(-max_lag, max_lag + 1, 1):
        seg = b[max_lag + k : max_lag + k + n]
        c = float(np.dot(ref, seg))
        if c > best:
            best, lag = c, k
    return lag


def gain_filter(gain_db: float, r0: float, r1: float, ramp: float, limit_dbfs: float) -> str:
    """Static gain on the reading only (linear ramps of ``ramp`` s inside its edges), then a limiter at
    OVERSAMPLE x the rate so inter-sample peaks are limited too, back to 48 kHz. Float all the way."""
    g = 10 ** (gain_db / 20)
    a, b = r0, r1
    # piecewise: 1 before the reading, ramp up over [a, a+ramp], g, ramp down over [b-ramp, b], 1 after
    expr = (f"if(lt(t,{a}),1,if(lt(t,{a + ramp}),1+({g}-1)*(t-{a})/{ramp},"
            f"if(lt(t,{b - ramp}),{g},if(lt(t,{b}),{g}+(1-{g})*(t-({b - ramp}))/{ramp},1))))")  # fmt: skip
    lim = 10 ** (limit_dbfs / 20)
    hi = SR * OVERSAMPLE
    return (f"aresample={SR},aformat=sample_fmts=flt,volume='{expr}':eval=frame:precision=float,"
            f"aresample={hi}:resampler=soxr,alimiter=limit={lim:.6f}:level=false:attack=1:release=50:asc=1:latency=1,"
            f"aresample={SR}:resampler=soxr")  # fmt: skip


@dataclass
class Report:
    edit: str
    out: str
    reading: tuple[float, float]
    target_lufs: float
    max_tp_dbtp: float
    before_whole: dict[str, float] = field(default_factory=dict)
    before_reading: dict[str, float] = field(default_factory=dict)
    gain_db: float = 0.0
    tries: list[dict[str, object]] = field(default_factory=list)
    after_whole: dict[str, float] = field(default_factory=dict)
    after_reading: dict[str, float] = field(default_factory=dict)
    video_sha256_equal: bool = False
    audio_duration_s: tuple[float, float] = (0.0, 0.0)
    lag_samples: int | None = None
    passed: bool = False
    problems: list[str] = field(default_factory=list)


def repair(edit: Path, out: Path, r0: float, r1: float, *, target: float = -16.0, tp: float = -1.5,
           ramp: float = 0.25, bitrate: str = "256k", max_tries: int = 4) -> Report:  # fmt: skip
    edit, out = edit.resolve(), out.resolve()
    if out == edit:
        raise RepairError("OUT must be a new file, not the edit itself")
    if out.exists():
        raise RepairError(f"{out} already exists: nothing is overwritten; choose a new name")
    if not (0 <= r0 < r1):
        raise RepairError("--reading START END must satisfy 0 <= START < END")
    rep = Report(str(edit), str(out), (r0, r1), target, tp)
    rep.before_whole = loudness(edit)
    rep.before_reading = loudness(edit, r0, r1)
    rep.gain_db = round(target - rep.before_reading["I"], 2)
    v_in = _stdout_hash(edit, "0:v:0")
    limit = (
        tp - 1.0
    )  # headroom for the AAC encode's overshoot; lowered further if the result still peaks too high
    with tempfile.TemporaryDirectory(prefix=".audio-repair-", dir=out.parent) as tmpd:
        for k in range(1, max_tries + 1):
            tmp = Path(tmpd) / f"try{k}{out.suffix}"
            af = gain_filter(rep.gain_db, r0, r1, ramp, limit)
            ffmpeg("-v", "error", "-n", "-i", str(edit), "-map", "0:v:0", "-map", "0:a:0", "-map_metadata", "0",
                   "-c:v", "copy", "-af", af, "-c:a", "aac", "-b:a", bitrate, "-ar", str(SR),
                   "-movflags", "+faststart", str(tmp))  # fmt: skip
            whole = loudness(tmp)
            rep.tries.append({"try": k, "limiter_dbfs": round(limit, 2), "whole": whole})
            if whole["TP"] <= tp:
                break
            limit -= 0.5
        rep.after_whole = whole
        rep.after_reading = loudness(tmp, r0, r1)
        rep.video_sha256_equal = _stdout_hash(tmp, "0:v:0") == v_in
        rep.audio_duration_s = (duration(edit, "a:0"), duration(tmp, "a:0"))
        mid = (r0 + r1) / 2
        rep.lag_samples = lag_samples(pcm(edit, mid - 15, 30), pcm(tmp, mid - 15, 30))
        if not rep.video_sha256_equal:
            rep.problems.append("video stream differs from the edit's")
        if abs(rep.audio_duration_s[0] - rep.audio_duration_s[1]) > 1024 / SR + 1e-6:
            rep.problems.append(f"audio duration changed: {rep.audio_duration_s}")
        if abs(rep.after_reading["I"] - target) > 0.5:
            rep.problems.append(f"reading at {rep.after_reading['I']} LUFS, target {target}")
        if rep.after_whole["TP"] > tp:
            rep.problems.append(
                f"true peak {rep.after_whole['TP']} dBTP above {tp} after {len(rep.tries)} tries"
            )
        if rep.lag_samples != 0:
            rep.problems.append(f"audio shifted by {rep.lag_samples} samples")
        rep.passed = not rep.problems
        if rep.passed:
            tmp.rename(out)  # same folder; OUT was checked not to exist
    out.with_suffix(".audio-repair.json").write_text(json.dumps(asdict(rep), indent=2), encoding="utf-8")
    return rep


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("edit", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--reading", nargs=2, type=float, required=True, metavar=("START", "END"))
    ap.add_argument("--target", type=float, default=-16.0, help="reading integrated loudness, LUFS")
    ap.add_argument("--tp", type=float, default=-1.5, help="maximum true peak of the whole file, dBTP")
    ap.add_argument("--ramp", type=float, default=0.25)
    a = ap.parse_args(argv)
    rep = repair(a.edit, a.out, a.reading[0], a.reading[1], target=a.target, tp=a.tp, ramp=a.ramp)
    print(json.dumps({k: v for k, v in asdict(rep).items() if k != "tries"}, indent=2))
    print("PASS: wrote " + rep.out if rep.passed else "FAIL (nothing written): " + "; ".join(rep.problems))
    return 0 if rep.passed else 1


if __name__ == "__main__":
    sys.exit(main())
