# ruff: noqa: E501
"""DEV only: audio-only loudness repair of delivered edits. The video stream is copied, never re-encoded.

All six urgent-batch videos (each measured, repaired only if needed):

    uv run python scripts/dev/audio_repair.py --batch

One edit:

    uv run python scripts/dev/audio_repair.py EDIT.mp4 OUT.mp4 --reading START END --original REC.mov [--mode source|edit|rebuild|auto]

Why: the cloud renders of Dec 2026 delivered the reading at about -35 LUFS (target -15): the render predicted
the voice gain on another path than the one it applied, with an unpinned ffmpeg (fixed in
``shree_media.render.audio.calibrate_voice_gain`` + the render's audio gate). This tool fixes the delivered
files without touching their pictures.

Three ways to make the new audio (``--mode``):

- ``source`` (default): the reading from the ORIGINAL recording's audio, resampled to the edit's rate, one
  static gain (closed loop to ``--target``; ramps of ``--ramp`` s at its edges); the intro / welcome /
  DISCLAIMER / THANK YOU card from the delivered EDIT's audio, the approved level (crossfaded over ``--ramp``
  s just outside the reading, where both are the same unprocessed recording), peak-limited only. No EQ, compression or noise reduction, so the
  recording's own speech-to-noise ratio is kept (the render's voice chain cost 4-6 dB of it: its compressor
  lifts the pauses). Needs ``--original`` and an edit without cuts (edit time = source time);
- ``edit``: the edit's own audio, one static gain on the reading only;
- ``rebuild``: the original through the render's voice branch (voice chain, latency undone, limiter);
- ``auto``: ``source``, then ``edit``, then ``rebuild``, the first that passes every check.

All end with a 4x-oversampled peak-only limiter on the whole file (0.5 ms look-ahead, 3 ms release; true peak
<= ``--tp``; the recordings' own audio exceeds full scale), are written as float WAV first, ALIGNED by
measurement (the processing delay differs between ffmpeg builds: 0 samples on one, 48 on Vijay's laptop)
against the timing reference (the original in ``source`` mode, decoded sample-exactly; else the edit), cut /
padded to the edit's exact sample count, then encoded to AAC with the video stream copied.

Safety: OUT must not exist (create-only) and must differ from EDIT; nothing is overwritten. The result is
written to a temporary file next to OUT and kept only if it passes every check:

- the video packets are identical to the edit's (SHA-256 of the copied stream);
- sample rate and duration (+-1 AAC frame) as the edit's; lag 0 against the timing reference at three places
  in the reading and, in ``source`` mode, lag 0 against the delivered edit's unprocessed intro;
- the reading measures ``--target`` +-0.5 LU; the whole file's true peak <= ``--tp``;
- no distortion: the reading matches the reference's waveform scaled by the applied gain (residual <= -25 dB),
  i.e. the limiter only shaved peaks;
- the protected sections keep their waveform (correlation >= 0.98) and level: never louder (+0.5 dB) and
  quieter only by what limiting their peaks to the ceiling implies;
- with ``--original``: no background-noise amplification: the reading's speech-to-noise ratio (integrated
  loudness minus the quietest moments' level, 10th percentile of 400 ms RMS) is at most 3 dB below the
  original recording's.

Each check window's QC entry (``reading_windows``) says where a residual comes from: before the encode
(gain + limiter) or the AAC encode itself, how far the reference goes above full scale, the worst second.

A JSON QC report is written next to OUT either way (``OUT.audio-repair.json``, create-only: a timestamped
name if an earlier attempt's report is there), and ``--batch`` a summary ``audio-repair-batch-<time>.json``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

import numpy as np

OVERSAMPLE = 4
MAX_LAG_S = 0.05
PROBE_S = 20.0
NOISE_SR = 16000
RESIDUAL_MAX_DB = -25.0
NOISE_MAX_LIFT_DB = 3.0


class RepairError(RuntimeError):
    pass


def ffmpeg(*args: str) -> str:
    """Run ffmpeg; returns stderr (where ebur128 reports). Raises with the tail of the log on failure."""
    p = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", *args], capture_output=True, text=True)  # noqa: S603,S607 - fixed tool
    if p.returncode:
        raise RepairError(f"ffmpeg failed: {' '.join(args[:6])} ...\n{p.stderr[-1500:]}")
    return p.stderr


def loudness(path: Path, start: float | None = None, end: float | None = None) -> dict[str, float]:
    """EBU R128 of the first audio stream (optionally a span): integrated LUFS, LRA, true peak dBTP."""
    span = (["-ss", f"{start}"] if start is not None else []) + (["-to", f"{end}"] if end is not None else [])
    err = ffmpeg(*span, "-i", str(path), "-map", "0:a:0", "-af", "ebur128=peak=true:framelog=quiet", "-f", "null", "-")  # fmt: skip
    summary = err[err.rfind("Summary:") :]
    i = re.search(r"I:\s+(-?[\d.]+|-inf) LUFS", summary)
    lra = re.search(r"LRA:\s+([\d.]+) LU", summary)
    tp = re.search(r"True peak:\s+Peak:\s+(-?[\d.]+|-inf) dBFS", summary)
    if not (i and lra and tp):
        raise RepairError(f"could not read the loudness summary of {path}")
    return {"I": float(i.group(1)), "LRA": float(lra.group(1)), "TP": float(tp.group(1))}


def stream_sha256(path: Path, spec: str) -> str:
    p = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-i", str(path), "-map", spec,  # noqa: S603,S607 - fixed tool
                        "-c", "copy", "-f", "streamhash", "-hash", "sha256", "-"], capture_output=True, text=True)  # fmt: skip
    if p.returncode:
        raise RepairError(f"could not hash {spec} of {path}: {p.stderr[-500:]}")
    return p.stdout.strip()


def audio_info(path: Path) -> tuple[int, float]:
    """(sample rate, duration s) of the first audio stream."""
    p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=sample_rate,duration",  # noqa: S603,S607 - fixed tool
                        "-of", "json", str(path)], capture_output=True, text=True, check=True)  # fmt: skip
    s = json.loads(p.stdout)["streams"][0]
    return int(s["sample_rate"]), float(s["duration"])


def pcm(path: Path, start: float, seconds: float, sr: int) -> np.ndarray:
    """Mono float samples at ``sr``."""
    p = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{start}", "-t", f"{seconds}", "-i", str(path),  # noqa: S603,S607 - fixed tool
                        "-map", "0:a:0", "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"], capture_output=True)  # fmt: skip
    if p.returncode:
        raise RepairError(f"could not decode {path}: {p.stderr[-500:]!r}")
    return np.frombuffer(p.stdout, dtype=np.float32)


def pcm_exact(path: Path, start: float, seconds: float, sr: int) -> np.ndarray:
    """Mono float samples at ``sr``, resampled from t=0 (soxr, as the repair does) and cut by sample index:
    sample-exact for a source at another rate, where ``-ss`` lands on a different sub-sample per point."""
    s0 = round(start * sr)
    af = f"aresample={sr}:resampler=soxr,asetpts=N/SR/TB,atrim=start_sample={s0}:end_sample={s0 + round(seconds * sr)}"
    p = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(path), "-map", "0:a:0", "-af", af, "-ac", "1",  # noqa: S603,S607 - fixed tool
                        "-f", "f32le", "-"], capture_output=True)  # fmt: skip
    if p.returncode:
        raise RepairError(f"could not decode {path}: {p.stderr[-500:]!r}")
    return np.frombuffer(p.stdout, dtype=np.float32)


def lag_samples(a: np.ndarray, b: np.ndarray, sr: int) -> int:
    """Lag of b against a (samples; positive = b late), by FFT cross-correlation within +-MAX_LAG_S."""
    max_lag = int(MAX_LAG_S * sr)
    n = min(len(a), len(b))
    if n <= 4 * max_lag or n < sr:
        raise RepairError("not enough audio to check the alignment")
    a, b = a[:n].astype(np.float64), b[:n].astype(np.float64)
    if not (np.any(a) and np.any(b)):
        raise RepairError("silent excerpt: cannot check the alignment")
    size = 1 << (2 * n - 1).bit_length()
    xc = np.fft.irfft(np.fft.rfft(b, size) * np.conj(np.fft.rfft(a, size)), size)
    lags = np.concatenate([xc[: max_lag + 1], xc[-max_lag:]])  # 0..max_lag, -max_lag..-1
    k = int(np.argmax(lags))
    return k if k <= max_lag else k - len(lags)


#: peak-only limiting (measured on Capricorn's densest passage, Dec 2026): a 0.5 ms look-ahead and a 3 ms
#: release touch each peak alone (0.7% of 10 ms windows reduced > 1 dB, at most 2.1 dB), where a 50 ms release
#: rode the gain after every syllable peak and changed the waveform more than the -25 dB residual allows
LIMITER_ATTACK_MS = 0.5
LIMITER_RELEASE_MS = 3
LIMITER_HEADROOM_DB = 0.5  # first try: ceiling this far below --tp (lowered by 0.5 dB if the AAC overshoots)


def peak_limiter(limit_dbfs: float, sr: int) -> str:
    lim = 10 ** (limit_dbfs / 20)
    return (f"aresample={sr * OVERSAMPLE}:resampler=soxr,alimiter=limit={lim:.6f}:level=false:"
            f"attack={LIMITER_ATTACK_MS}:release={LIMITER_RELEASE_MS}:asc=1:latency=1,aresample={sr}:resampler=soxr")  # fmt: skip


def gain_filter(gain_db: float, r0: float, r1: float, ramp: float, limit_dbfs: float, sr: int) -> str:
    """``edit`` mode: static gain on the reading only (linear ramps of ``ramp`` s inside its edges), then the
    whole-file limiter at OVERSAMPLE x the rate. Float throughout."""
    g = 10 ** (gain_db / 20)
    a, b = r0, r1
    expr = (f"if(lt(t,{a}),1,if(lt(t,{a + ramp}),1+({g}-1)*(t-{a})/{ramp},"
            f"if(lt(t,{b - ramp}),{g},if(lt(t,{b}),{g}+(1-{g})*(t-({b - ramp}))/{ramp},1))))")  # fmt: skip
    return f"aformat=sample_fmts=flt,volume='{expr}':eval=frame:precision=float," + peak_limiter(
        limit_dbfs, sr
    )


def source_filter(gain_db: float, r0: float, r1: float, ramp: float, limit_dbfs: float, sr: int) -> str:
    """``source`` mode (input 0 = the delivered edit, input 1 = the original recording):

    - the reading: the ORIGINAL's audio, resampled to the edit's rate, one static gain (ramps of ``ramp`` s
      inside its edges). No EQ, compression or noise reduction: the recording's speech-to-noise is kept;
    - the protected sections (intro / welcome / DISCLAIMER, THANK YOU card): the EDIT's own audio, the level
      that was approved. Crossfaded to the original over ``ramp`` s just outside the reading, where both are
      the same unprocessed recording;
    - then the whole-file true-peak limiter, the only processing the protected sections get."""
    a, b = r0, r1
    # weight of the edit: 1 in the protected sections, 0 in the reading, linear crossfades outside its edges
    we = (f"if(lt(t,{a - ramp}),1,if(lt(t,{a}),({a}-t)/{ramp},"
          f"if(lt(t,{b}),0,if(lt(t,{b + ramp}),(t-{b})/{ramp},1))))")  # fmt: skip
    g = 10 ** (gain_db / 20)
    go = (f"if(lt(t,{a}),1,if(lt(t,{a + ramp}),1+({g}-1)*(t-{a})/{ramp},"
          f"if(lt(t,{b - ramp}),{g},if(lt(t,{b}),{g}+(1-{g})*(t-({b - ramp}))/{ramp},1))))")  # fmt: skip
    return ";".join([
        f"[0:a:0]aformat=sample_fmts=flt,asetpts=N/SR/TB,volume='{we}':eval=frame:precision=float[e]",
        f"[1:a:0]aresample={sr}:resampler=soxr,asetpts=N/SR/TB,aformat=sample_fmts=flt,"
        f"volume='({go})*(1-({we}))':eval=frame:precision=float[o]",
        f"[e][o]amix=inputs=2:normalize=0:duration=first,aformat=sample_fmts=flt,{peak_limiter(limit_dbfs, sr)}[aout]",
    ])  # fmt: skip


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


def rebuild_graph(r0: float, r1: float, total: int, fps: float, voice_gain_db: float, voice_lat: int,
                  limit_dbfs: float, params: dict[str, object], extra: str = "") -> str:  # fmt: skip
    """``rebuild`` mode (input 1 = original): the render's own audio graph for an edit without cuts (raw
    sections, the voice branch on the reading, the render's 6 ms de-click fades at its edges), then the
    whole-file limiter."""
    from shree_media.render.graph import SR, voice_chain

    s0, s1 = round(round(r0 * fps) * SR / fps), round(round(r1 * fps) * SR / fps)
    xf = 0.006

    def fades(n: int) -> str:
        return f",afade=t=in:d={xf}:curve=qsin,afade=t=out:st={n / SR - xf:.6f}:d={xf}:curve=qsin"

    return ";".join([
        f"[1:a]aresample={SR},asetpts=N/SR/TB,apad,asplit=2[raw][vin]",
        f"[vin]{voice_chain(params)},atrim=start_sample={voice_lat},asetpts=N/SR/TB,volume={voice_gain_db:.2f}dB,"
        f"alimiter=limit={params['limiter']}:level=false:latency=1,asetpts=N/SR/TB,apad[voice]",
        "[raw]asplit=2[ra][rb]",
        f"[ra]atrim=end_sample={s0},asetpts=PTS-STARTPTS{fades(s0)}[a0]",
        f"[voice]atrim=start_sample={s0}:end_sample={s1},asetpts=PTS-STARTPTS{fades(s1 - s0)}[a1]",
        f"[rb]atrim=start_sample={s1}:end_sample={total},asetpts=PTS-STARTPTS{fades(total - s1)}[a2]",
        f"[a0][a1][a2]concat=n=3:v=0:a=1,aformat=sample_fmts=flt,{peak_limiter(limit_dbfs, SR)}{extra}[aout]",
    ])  # fmt: skip


def noise_floor_db(path: Path, r0: float, r1: float) -> float:
    """10th percentile of 400 ms RMS over the reading (its quietest moments: pauses, room tone)."""
    x = pcm(path, r0, r1 - r0, NOISE_SR)
    w = int(0.4 * NOISE_SR)
    n = len(x) // w
    if n < 10:
        raise RepairError("reading too short for a noise estimate")
    rms = np.sqrt(np.mean(np.square(x[: n * w].reshape(n, w).astype(np.float64)), axis=1))
    return float(20 * np.log10(np.percentile(rms, 10) + 1e-9))


def protected_spans(r0: float, r1: float, ramp: float, end: float) -> list[tuple[float, float]]:
    margin = ramp + 0.1
    return [(s, e) for s, e in ((0.0, r0 - margin), (r1 + margin, end - 0.05)) if e - s >= 0.5]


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


@dataclass
class Report:
    edit: str
    out: str
    reading: tuple[float, float]
    target_lufs: float
    max_tp_dbtp: float
    mode: str = ""
    sample_rate: int = 0
    before_whole: dict[str, float] = field(default_factory=dict)
    before_reading: dict[str, float] = field(default_factory=dict)
    gain_db: float = 0.0
    rebuild: dict[str, object] = field(default_factory=dict)
    processing_delay_samples: int = 0
    tries: list[dict[str, object]] = field(default_factory=list)
    after_whole: dict[str, float] = field(default_factory=dict)
    after_reading: dict[str, float] = field(default_factory=dict)
    video_sha256_equal: bool = False
    audio_duration_s: tuple[float, float] = (0.0, 0.0)
    lag_samples: list[int] = field(
        default_factory=list
    )  # against the timing reference (edit; original in source mode)
    lag_vs_edit_samples: list[int] = field(default_factory=list)  # source mode: the edit's unprocessed intro
    reading_lag_vs_edit_info: list[int] = field(default_factory=list)  # source mode, informative only
    reading_residual_db: list[float] = field(default_factory=list)
    reading_windows: list[dict[str, object]] = field(
        default_factory=list
    )  # per check window: where the residual comes from
    protected: list[dict[str, object]] = field(default_factory=list)
    noise_floor_db: dict[str, float] = field(default_factory=dict)
    qc_report: str = ""
    earlier_attempts: list[dict[str, object]] = field(
        default_factory=list
    )  # auto: the modes tried before this one
    passed: bool = False
    problems: list[str] = field(default_factory=list)


def _check_points(r0: float, r1: float, ramp: float) -> tuple[list[float], float]:
    """Three excerpts inside the reading's constant-gain part (fewer, shorter ones in a short reading)."""
    inner = r1 - r0 - 2 * ramp - 0.2
    length = min(PROBE_S, inner)
    if length < 2.0:
        raise RepairError("reading too short to check")
    span = inner - length
    return [r0 + ramp + 0.1 + span * f for f in (0.1, 0.5, 0.9)], length


def _attempt(edit: Path, out: Path, mode: str, r0: float, r1: float, *, target: float, tp: float, ramp: float,
             original: Path | None, bitrate: str, max_tries: int, extra_filter: str) -> Report:  # fmt: skip
    rep = Report(str(edit), str(out), (r0, r1), target, tp, mode)
    sr, dur = audio_info(edit)
    rep.sample_rate = sr
    total = round(dur * sr)
    rep.before_whole = loudness(edit)
    rep.before_reading = loudness(edit, r0, r1)
    rep.gain_db = round(target - rep.before_reading["I"], 2)
    v_in = stream_sha256(edit, "0:v:0")
    extra = f",{extra_filter}" if extra_filter else ""
    points, probe = _check_points(r0, r1, ramp)
    if mode == "rebuild":
        from shree_media.render import audio as raudio
        from shree_media.render.graph import SR

        if original is None:
            raise RepairError("rebuild needs --original")
        if sr != SR:
            raise RepairError(f"rebuild writes {SR} Hz like the render; the edit has {sr} Hz")
        preset = json.loads(
            (Path(raudio.__file__).parents[1] / "data" / "preset_pro.json").read_text(encoding="utf-8")
        )
        params = {**preset["audio"], "loudness": {**preset["audio"]["loudness"], "I": target}}
        plan = {"pro": {"audio": {"params": params}, "camera": {"range": [r0, r1]}}}
        vl = raudio.chain_latency_samples(plan)
        vg, passes = raudio.calibrate_voice_gain(str(original), plan, 30.0, 0.0, vl)
        rep.rebuild = {
            "original": str(original),
            "voice_gain_db": vg,
            "voice_latency_samples": vl,
            "calibration": passes,
        }
    if mode == "source":
        if original is None:
            raise RepairError("source mode needs --original")
        if abs(off := audio_offset(original)) > 0.0005:
            raise RepairError(
                f"the original's audio starts {off * 1000:.1f} ms off its video: source mode needs 0"
            )
        src_reading = loudness(original, r0, r1)
        gain = round(target - src_reading["I"], 2)
        rep.rebuild = {"original": str(original), "original_reading": src_reading, "gain_passes": []}
    limit = tp - LIMITER_HEADROOM_DB  # lowered by 0.5 dB per try while the AAC encode still peaks too high
    # the timing reference: the original itself in source mode (the edit's reading went through the voice chain)
    ref = original if mode == "source" else edit

    def ref_pcm(at: float, seconds: float) -> np.ndarray:
        return pcm_exact(ref, at, seconds, sr) if mode == "source" else pcm(ref, at, seconds, sr)  # type: ignore[arg-type]

    with tempfile.TemporaryDirectory(prefix=".audio-repair-", dir=out.parent) as tmpd:
        for k in range(1, max_tries + 1):
            wav, tmp = Path(tmpd) / f"try{k}.wav", Path(tmpd) / f"try{k}{out.suffix}"
            if mode == "source":
                for _ in range(4):  # closed loop: the limiter takes a little loudness off the peaks
                    ffmpeg("-v", "error", "-y", "-i", str(edit), "-i", str(original),
                           "-filter_complex", source_filter(gain, r0, r1, ramp, limit, sr) .replace("[aout]", f"{extra}[aout]"),
                           "-map", "[aout]", "-c:a", "pcm_f32le", str(wav))  # fmt: skip
                    level = loudness(wav, r0, r1)["I"]
                    rep.rebuild["gain_passes"].append({"gain_db": gain, "reading_lufs": level})  # type: ignore[union-attr]
                    if abs(level - target) <= 0.2:
                        break
                    gain = round(gain + target - level, 2)
                rep.gain_db = gain
            elif mode == "rebuild":
                ffmpeg("-v", "error", "-n", "-i", str(edit), "-i", str(original),
                       "-filter_complex", rebuild_graph(r0, r1, total, 30.0, vg, vl, limit, params, extra),
                       "-map", "[aout]", "-c:a", "pcm_f32le", str(wav))  # fmt: skip
            else:
                ffmpeg("-v", "error", "-n", "-i", str(edit), "-map", "0:a:0",
                       "-af", gain_filter(rep.gain_db, r0, r1, ramp, limit, sr) + extra,
                       "-c:a", "pcm_f32le", "-ar", str(sr), str(wav))  # fmt: skip
            # the processing delay, measured on the result itself (differs between ffmpeg builds)
            lags = {lag_samples(ref_pcm(p, probe), pcm_exact(wav, p, probe, sr), sr) for p in points}
            if len(lags) != 1:
                raise RepairError(f"inconsistent processing delay {sorted(lags)}: not aligning by guess")
            rep.processing_delay_samples = lags.pop()
            ffmpeg("-v", "error", "-n", "-i", str(edit), "-i", str(wav), "-map", "0:v:0", "-map", "1:a:0",
                   "-map_metadata", "0", "-c:v", "copy", "-af", align_filter(rep.processing_delay_samples, total),
                   "-c:a", "aac", "-b:a", bitrate, "-ar", str(sr), "-movflags", "+faststart", str(tmp))  # fmt: skip
            if k > 1:
                (Path(tmpd) / f"try{k - 1}.wav").unlink(
                    missing_ok=True
                )  # the last one stays for the diagnostics
            whole = loudness(tmp)
            rep.tries.append({"try": k, "limiter_dbfs": round(limit, 2), "whole": whole})
            if whole["TP"] <= tp:
                break
            limit -= 0.5
        rep.after_whole = whole
        rep.after_reading = loudness(tmp, r0, r1)
        rep.video_sha256_equal = stream_sha256(tmp, "0:v:0") == v_in
        out_sr, out_dur = audio_info(tmp)
        rep.audio_duration_s = (round(dur, 4), round(out_dur, 4))
        # the gain actually applied (the limiter lowers integrated loudness a little, so a gain estimated
        # from the loudness change would leave a level mismatch in the residual); rebuild: re-processed, measured
        gain_now = (
            rep.gain_db if mode in ("source", "edit") else rep.after_reading["I"] - rep.before_reading["I"]
        )
        delay = rep.processing_delay_samples
        for p in points:
            a, b = ref_pcm(p, probe), pcm_exact(tmp, p, probe, sr)
            rep.lag_samples.append(lag_samples(a, b, sr))
            rep.reading_residual_db.append(round(residual_db(a, b, gain_now), 1))
            # diagnostics: where the change comes from (processing before the encode vs the AAC encode) and
            # how far the reference itself goes above full scale (no deliverable file can keep that)
            w = pcm_exact(wav, p + delay / sr, probe, sr)
            g = 10 ** (gain_now / 20)
            res_1s = [
                round(residual_db(a[i : i + sr], b[i : i + sr], gain_now), 1)
                for i in range(0, len(b) - sr + 1, sr)
            ]
            worst = int(np.argmax(res_1s)) if res_1s else 0
            rep.reading_windows.append({
                "start_s": round(p, 3), "seconds": round(probe, 3), "residual_db": rep.reading_residual_db[-1],
                "residual_before_encode_db": round(residual_db(a, w, gain_now), 1),
                "encode_residual_db": round(residual_db(w, b, 0.0), 1),
                "reference_peak_dbfs": round(float(20 * np.log10(np.max(np.abs(a)) * g + 1e-12)), 1),
                "reference_samples_over_full_scale": int(np.sum(np.abs(a) * g > 1.0)),
                "reference_samples_over_ceiling": int(np.sum(np.abs(a) * g > 10 ** (float(rep.tries[-1]["limiter_dbfs"]) / 20))),  # type: ignore[arg-type]
                "worst_second_at_s": round(p + worst, 1), "worst_second_residual_db": res_1s[worst] if res_1s else None,
            })  # fmt: skip
            if mode == "source":  # informative: the edit's reading went through EQ / compression (phase)
                rep.reading_lag_vs_edit_info.append(lag_samples(pcm_exact(edit, p, probe, sr), b, sr))
        if mode == "source":  # strict: the delivered edit's protected intro is the unprocessed recording
            intro = min(r0 - ramp - 0.1, 15.0)
            if intro >= 2.0:
                rep.lag_vs_edit_samples.append(
                    lag_samples(pcm_exact(edit, 0.0, intro, sr), pcm_exact(tmp, 0.0, intro, sr), sr)
                )
            else:
                rep.problems.append("no unprocessed intro to check the alignment against the delivered edit")
        for s, e in protected_spans(r0, r1, ramp, dur):
            c = compare_span(pcm(edit, s, e - s, sr), pcm(tmp, s, e - s, sr))
            peak = loudness(edit, s, e)["TP"]
            allowed = max(0.0, peak - limit) + 0.5  # what limiting the peaks to the ceiling may take away
            rep.protected.append(
                {
                    "span": [round(s, 3), round(e, 3)],
                    "edit_tp_dbtp": peak,
                    "allowed_reduction_db": round(allowed, 2),
                    **c,
                }
            )
        if (
            original is not None
        ):  # speech over background, level-independent: did noise rise more than speech?
            o_i, o_n = loudness(original, r0, r1)["I"], noise_floor_db(original, r0, r1)
            e_n, r_n = noise_floor_db(edit, r0, r1), noise_floor_db(tmp, r0, r1)
            rep.noise_floor_db = {"original": round(o_n, 1), "edit": round(e_n, 1), "repaired": round(r_n, 1),
                                  "snr_original_db": round(o_i - o_n, 1),
                                  "snr_edit_db": round(rep.before_reading["I"] - e_n, 1),
                                  "snr_repaired_db": round(rep.after_reading["I"] - r_n, 1)}  # fmt: skip

        if not rep.video_sha256_equal:
            rep.problems.append("video stream differs from the edit's")
        if out_sr != sr:
            rep.problems.append(f"sample rate changed: {sr} -> {out_sr}")
        if abs(dur - out_dur) > 1024 / sr + 1e-6:
            rep.problems.append(f"audio duration changed: {rep.audio_duration_s}")
        if any(lag != 0 for lag in rep.lag_samples):
            rep.problems.append(f"audio shifted by {rep.lag_samples} samples")
        if any(lag != 0 for lag in rep.lag_vs_edit_samples):
            rep.problems.append(
                f"audio shifted against the delivered edit by {rep.lag_vs_edit_samples} samples"
            )
        if abs(rep.after_reading["I"] - target) > 0.5:
            rep.problems.append(f"reading at {rep.after_reading['I']} LUFS, target {target}")
        if rep.after_whole["TP"] > tp:
            rep.problems.append(
                f"true peak {rep.after_whole['TP']} dBTP above {tp} after {len(rep.tries)} tries"
            )
        if max(rep.reading_residual_db) > RESIDUAL_MAX_DB:
            rep.problems.append(
                f"distortion: reading differs from the {'aligned original' if mode == 'source' else 'edit'} beyond the gain ({rep.reading_residual_db} dB, max {RESIDUAL_MAX_DB})"
            )
        for p in rep.protected:
            change, corr, allowed = (
                float(p["rms_change_db"]),
                float(p["correlation"]),
                float(p["allowed_reduction_db"]),
            )  # type: ignore[arg-type]
            if corr < 0.98 or change > 0.5 or change < -allowed:
                rep.problems.append(
                    f"protected section {p['span']} changed: {change:+.2f} dB RMS (allowed -{allowed}..+0.5), correlation {corr}"
                )
        if (
            rep.noise_floor_db
            and rep.noise_floor_db["snr_repaired_db"]
            < rep.noise_floor_db["snr_original_db"] - NOISE_MAX_LIFT_DB
        ):
            rep.problems.append(
                f"background noise raised: {rep.noise_floor_db} (speech-to-noise more than {NOISE_MAX_LIFT_DB} dB below the original)"
            )
        rep.passed = not rep.problems
        if rep.passed:
            if out.exists():
                raise RepairError(f"{out} appeared meanwhile: not overwriting")
            tmp.rename(out)  # same folder
    return rep


def repair(edit: Path, out: Path, r0: float, r1: float, *, target: float = -16.0, tp: float = -1.5,
           ramp: float = 0.25, original: Path | None = None, mode: str = "source", bitrate: str = "320k",
           max_tries: int = 4, extra_filter: str = "") -> Report:  # fmt: skip
    """``extra_filter`` is only for tests (it simulates an ffmpeg build whose processing adds a delay).
    ``auto``: ``edit`` first; ``rebuild`` (with ``original``) when that fails a check."""
    edit, out = edit.resolve(), out.resolve()
    if out == edit:
        raise RepairError("OUT must be a new file, not the edit itself")
    if out.exists():
        raise RepairError(f"{out} already exists: nothing is overwritten; choose a new name")
    if not (0 <= r0 < r1):
        raise RepairError("--reading START END must satisfy 0 <= START < END")
    if mode not in MODES:
        raise RepairError(f"unknown mode {mode}")
    kw = {"target": target, "tp": tp, "ramp": ramp, "original": original, "bitrate": bitrate,
          "max_tries": max_tries, "extra_filter": extra_filter}  # fmt: skip
    order = ["source", "edit", "rebuild"] if mode == "auto" else [mode]
    if original is None:
        order = [m for m in order if m == "edit"] or order
    attempts: list[dict[str, object]] = []
    for m in order:
        rep = _attempt(edit, out, m, r0, r1, **kw)  # type: ignore[arg-type]
        if rep.passed:
            break
        attempts.append({"mode": m, "problems": rep.problems, "after_reading": rep.after_reading,
                         "noise_floor_db": rep.noise_floor_db})  # fmt: skip
    rep.earlier_attempts = attempts[:-1] if not rep.passed else attempts
    qc = out.with_suffix(".audio-repair.json")
    if qc.exists():  # an earlier attempt's report: kept, this one gets its own name
        qc = out.with_name(f"{out.stem}.audio-repair-{datetime.now():%Y%m%d-%H%M%S}.json")
    rep.qc_report = str(qc)
    with qc.open("x", encoding="utf-8") as f:  # create-only
        f.write(json.dumps(asdict(rep), indent=2))
    return rep


# ---- the urgent batch --------------------------------------------------------------------------------
HQ_DIR = Path(r"C:\SRC\SEEMA VIJAY\videos\HQ1080")
ORIG_DIR = Path(r"C:\SRC\SEEMA VIJAY\videos")
REVIEW_DIR = Path(r"C:\SRC\SEEMA VIJAY\Jinni-Editor-DEV-Intake\Review")
BATCH = ("Capricorn", "Aquarius", "Libra", "Sagittarius", "Pisces", "Scorpio")
SUFFIX = "-audiofix"
DONE = ("repaired", "ok, no repair needed", "already repaired")
MODES = ("auto", "source", "edit", "rebuild")


def find_edit(hq: Path, name: str) -> Path | None:
    """The finished HQ1080 render of ``name`` (its render report, written after the move, marks it complete)."""
    for p in sorted(hq.glob(f"{name}-*HQ1080.mp4")):
        if SUFFIX not in p.stem and p.with_name(p.stem + "_render_report.json").exists():
            return p
    return None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 22), b""):
            h.update(block)
    return h.hexdigest()


def reading_from_sections(review: Path, source_sha: str, edit_frames: int) -> tuple[float, float, Path]:
    """The reading's [start, end) seconds from the run's section manifest (``sections.json``, matched by
    the original's SHA-256). Only for an edit without cuts (its frame count = the original's)."""
    for p in sorted(review.glob("*/*/sections.json")):
        s = json.loads(p.read_text(encoding="utf-8"))
        if s.get("sourceSha256") != source_sha:
            continue
        if int(s["total_frames"]) != edit_frames:
            raise RepairError(f"{p}: the edit has {edit_frames} frames, the original {s['total_frames']}: "
                              "it has cuts, so section times are not edit times")  # fmt: skip
        reading = [x for x in s["sections"] if x["kind"] == "reading"]
        if len(reading) != 1:
            raise RepairError(f"{p}: expected one reading section")
        fps = float(s["fps"])
        return reading[0]["start_frame"] / fps, reading[0]["end_frame"] / fps, p
    raise RepairError(f"no sections.json for source {source_sha[:12]} under {review}")


def find_original(orig: Path, name: str, source_sha: str) -> Path:
    """The original recording whose SHA-256 is ``source_sha`` (name-matching files first)."""
    files = [
        p for p in orig.iterdir() if p.is_file() and p.suffix.lower() in (".mov", ".mp4", ".mkv", ".m4v")
    ]
    files.sort(key=lambda p: p.stem.lower() != name.lower())
    for p in files:
        if sha256_file(p) == source_sha:
            return p
    raise RepairError(f"no original with SHA-256 {source_sha[:12]} in {orig}")


def _reading_of(edit: Path, review: Path) -> tuple[float, float, Path, str]:
    report = json.loads(edit.with_name(edit.stem + "_render_report.json").read_text(encoding="utf-8"))
    r0, r1, p = reading_from_sections(review, report["sourceSha256"], int(report["nb_frames"]))
    return r0, r1, p, report["sourceSha256"]


def batch(hq: Path, orig: Path, review: Path, *, target: float, tp: float, names: tuple[str, ...] = BATCH,
          mode: str = "source", tolerance_lu: float = 1.0, wait_s: float = 0, poll_s: float = 600,
          sleep: Callable[[float], None] = time.sleep) -> dict[str, dict[str, object]]:  # fmt: skip
    """Measure every finished render; repair the ones whose reading is off target or peaks too high, into
    ``<stem>-audiofix.mp4`` (never overwriting). Waits up to ``wait_s`` for renders still missing."""
    log = hq / f"audio-repair-batch-{datetime.now():%Y%m%d-%H%M%S}.json"
    results: dict[str, dict[str, object]] = {}
    waited = 0.0
    while True:
        for name in names:
            if name in results and results[name]["status"] != "not rendered yet":
                continue
            edit = find_edit(hq, name)
            if edit is None:
                results[name] = {"status": "not rendered yet"}
                continue
            out = edit.with_name(edit.stem + SUFFIX + edit.suffix)
            try:
                r0, r1, sections, src_sha = _reading_of(edit, review)
                base: dict[str, object] = {
                    "edit": str(edit),
                    "sections": str(sections),
                    "reading_s": [round(r0, 3), round(r1, 3)],
                }
                if out.exists():
                    results[name] = {"status": "already repaired", **base, "out": str(out),
                                     "after_reading": loudness(out, r0, r1), "after_whole": loudness(out)}  # fmt: skip
                else:
                    reading, whole = loudness(edit, r0, r1), loudness(edit)
                    base.update({"before_reading": reading, "before_whole": whole})
                    if abs(reading["I"] - target) <= tolerance_lu and whole["TP"] <= tp:
                        results[name] = {"status": "ok, no repair needed", **base}
                    else:
                        original = find_original(orig, name, src_sha)
                        print(
                            f"{name}: reading {reading['I']} LUFS, true peak {whole['TP']} dBTP -> repairing",
                            flush=True,
                        )
                        rep = repair(edit, out, r0, r1, target=target, tp=tp, original=original, mode=mode)
                        results[name] = {"status": "repaired" if rep.passed else "repair FAILED (nothing written)", **base,
                                         "out": str(out) if rep.passed else None, "mode": rep.mode, "original": str(original),
                                         "after_reading": rep.after_reading, "after_whole": rep.after_whole,
                                         "noise_floor_db": rep.noise_floor_db, "lag_samples": rep.lag_samples,
                                         "problems": rep.problems, "qc_report": rep.qc_report}  # fmt: skip
            except (RepairError, OSError, KeyError, RuntimeError, subprocess.CalledProcessError) as e:
                results[name] = {"status": "error", "error": str(e)[:800]}
            print(f"{name}: {results[name]['status']}", flush=True)
            log.write_text(json.dumps(results, indent=2), encoding="utf-8")
        missing = [n for n, r in results.items() if r["status"] == "not rendered yet"]
        if not missing or waited >= wait_s:
            break
        print(f"waiting for {', '.join(missing)} ({poll_s / 60:.0f} min)", flush=True)
        sleep(poll_s)
        waited += poll_s
    log.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"summary written to {log}", flush=True)
    return results


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("edit", type=Path, nargs="?")
    ap.add_argument("out", type=Path, nargs="?")
    ap.add_argument("--reading", nargs=2, type=float, metavar=("START", "END"))
    ap.add_argument("--original", type=Path, help="the original recording (noise check; rebuild mode)")
    ap.add_argument("--mode", choices=MODES, default="source",
                    help="source (default): the original's audio, static gain + peak limiter; auto: source, then edit, then rebuild")  # fmt: skip
    ap.add_argument("--target", type=float, default=-16.0, help="reading integrated loudness, LUFS")
    ap.add_argument("--tp", type=float, default=-1.5, help="maximum true peak of the whole file, dBTP")
    ap.add_argument("--ramp", type=float, default=0.25)
    ap.add_argument(
        "--batch", action="store_true", help="measure and, where needed, repair the six urgent-batch renders"
    )
    ap.add_argument("--hq-dir", type=Path, default=HQ_DIR)
    ap.add_argument("--originals", type=Path, default=ORIG_DIR)
    ap.add_argument("--review", type=Path, default=REVIEW_DIR, help="where the runs' sections.json are")
    ap.add_argument("--videos", nargs="+", metavar="NAME", default=list(BATCH), choices=list(BATCH),
                    help="with --batch: only these videos (default: all six)")  # fmt: skip
    ap.add_argument(
        "--wait-hours", type=float, default=0, help="with --batch: keep waiting for renders still missing"
    )
    a = ap.parse_args(argv)
    if a.batch:
        res = batch(
            a.hq_dir, a.originals, a.review, target=a.target, tp=a.tp, mode=a.mode, names=tuple(a.videos),
            wait_s=a.wait_hours * 3600,
        )  # fmt: skip
        for n, r in res.items():
            print(
                f"  {n:12s} {r['status']}"
                + (f": {r.get('problems') or r.get('error')}" if r["status"] not in DONE else "")
            )
        return 0 if all(r["status"] in DONE for r in res.values()) else 1
    if not (a.edit and a.out and a.reading):
        ap.error("EDIT, OUT and --reading are required (or use --batch)")
    rep = repair(a.edit, a.out, a.reading[0], a.reading[1], target=a.target, tp=a.tp, ramp=a.ramp,
                 original=a.original, mode=a.mode)  # fmt: skip
    print(json.dumps({k: v for k, v in asdict(rep).items() if k != "tries"}, indent=2))
    print("PASS: wrote " + rep.out if rep.passed else "FAIL (nothing written): " + "; ".join(rep.problems))
    return 0 if rep.passed else 1


if __name__ == "__main__":
    sys.exit(main())
