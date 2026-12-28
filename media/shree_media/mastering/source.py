# ruff: noqa: E501
"""Source-faithful audio for an ``HQ_1080`` render (M2-13, Dec 2026), the permanent form of the batch repair
(PRs #139-#144): the ORIGINAL's audio, cut exactly like the picture, with one static gain per segment of the
reading (the shared opening, her narration) to the target, owner-approved gain rides, the protected sections
at their recorded level through a smooth limiter, and a fast 4x-oversampled peak limiter on the whole edit.
No EQ, noise reduction or compressor: the recording's voice and speech-to-noise are kept.

``master`` writes the delivered audio track (AAC, the bytes the render muxes with ``-c:a copy``); ``check``
is the audio QC on an encoded file (the render's output, or qc-job's final stage): it never changes audio.
Everything runs on the video clock; source seconds map to edit seconds through the render's frame ranges.
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from shree_media.mastering.curve import RIDE_FADE_S, RIDE_MAX_DB, piecewise_expr, segment_points, with_rides
from shree_media.mastering.measure import (
    MasteringError,
    align_filter,
    audio_info,
    compare_span,
    ffmpeg,
    lag_samples,
    loudness,
    noise_floor_db,
    pcm_channels,
    pcm_exact,
    residual_db,
)
from shree_media.mastering.peaks import (
    LIMITER_HEADROOM_DB,
    PROTECTED_ATTACK_MS,
    PROTECTED_RELEASE_MS,
    peak_limiter,
)
from shree_media.mastering.transients import TRANSIENT_MAX_REDUCTION_DB, transient_events

SR = 48_000
GAIN_FRAME = 64  # samples per audio frame through the gain stage
RAMP_S = 0.25  # gain ramps inside the reading's edges; crossfade between segments
BITRATE = "320k"
#: QC (the batch's thresholds, unchanged): each segment at the target +- this
SEGMENT_TOLERANCE_LU = 0.5
GAIN_LOOP_LU = 0.2  # closed loop: stop when every segment is this close
RESIDUAL_MAX_DB = -25.0  # the reading differs from the original at its intended gain by less than this
NOISE_MAX_LIFT_DB = 3.0  # speech-to-noise at most this far below the original's, per segment
PROTECTED_MIN_CORR = 0.98
PROTECTED_MAX_RISE_DB = 0.5
PROBE_S = 20.0  # check windows
MAX_TRIES = 4  # limiter ceiling lowered 0.5 dB per try while the AAC encode peaks too high
#: a held window lists the moments that make it fail (``_suggest``); never applied, the owner decides
SUGGEST_PAD_S = 0.05  # each side of a suggested ride (its 40 ms fades sit outside this)
SUGGEST_MERGE_S = 0.25


# ----------------------------------------------------------------------------------------- the clock
class Cuts:
    """The render's kept frame ranges: source seconds <-> edit seconds (frame-exact, like the picture)."""

    def __init__(self, franges: list[tuple[int, int]], fps: float) -> None:
        self.franges, self.fps = [(int(a), int(b)) for a, b in franges], fps
        self.offsets, acc = [], 0
        for a, b in self.franges:
            self.offsets.append(acc)
            acc += b - a
        self.frames = acc

    @property
    def total_samples(self) -> int:
        return sum(round(b * SR / self.fps) - round(a * SR / self.fps) for a, b in self.franges)

    def edit_time(self, t: float, after: bool = True) -> float | None:
        """Edit seconds of source second ``t``; a cut-out ``t`` maps to the next (``after``) or previous
        kept moment, None if there is none."""
        f = t * self.fps
        prev = None
        for (a, b), o in zip(self.franges, self.offsets, strict=True):
            if a <= f <= b:
                return (o + f - a) / self.fps
            if f < a:
                return (o / self.fps) if after else prev
            prev = (o + b - a) / self.fps
        return None if after else prev

    def edit_span(self, s: float, e: float) -> tuple[float, float] | None:
        a, b = self.edit_time(s, True), self.edit_time(e, False)
        return None if a is None or b is None or b <= a else (a, b)

    def source_time(self, te: float) -> np.ndarray | float:
        fe = np.asarray(te, dtype=np.float64) * self.fps
        out = np.full(fe.shape, np.nan)
        for (a, b), o in zip(self.franges, self.offsets, strict=True):
            m = (fe >= o) & (fe < o + b - a)
            out[m] = (a + fe[m] - o) / self.fps
        return out if out.shape else float(out)

    def kept_whole(self, s: float, e: float) -> bool:
        """True when the source span ``s``-``e`` lies inside one kept range (no cut inside it)."""
        return any(a / self.fps <= s and e <= b / self.fps for a, b in self.franges)


# ----------------------------------------------------------------------------------------- the plan
@dataclass
class Segment:
    kind: str
    start: float
    end: float
    gain_db: float = 0.0


@dataclass
class Spec:
    reading: tuple[float, float]
    segments: list[Segment]
    rides: list[tuple[float, float, float]] = field(default_factory=list)
    target: float = -16.0
    tp: float = -1.5
    accepts: list[tuple[float, float]] = field(default_factory=list)  # owner-accepted peak moments (source s)

    @classmethod
    def from_plan(cls, plan: dict[str, Any]) -> Spec:
        src = ((plan.get("pro") or {}).get("audio") or {}).get("source")
        if not src:
            raise MasteringError("the plan has no pro.audio.source block (audio_segments.json missing?)")
        segs = [Segment(s["kind"], float(s["start"]), float(s["end"])) for s in src["segments"]]
        rides = [(float(r["start"]), float(r["end"]), float(r["gain_db"])) for r in src.get("rides", [])]
        accepts = [(float(r["start"]), float(r["end"])) for r in src.get("accepts", [])]
        return cls((segs[0].start, segs[-1].end), segs, rides, float(src.get("target_lufs", -16.0)),
                   float(src.get("max_true_peak_dbtp", -1.5)), accepts)  # fmt: skip

    def points(self) -> list[tuple[float, float]]:
        r0, r1 = self.reading
        for a, b, db in self.rides:
            if not (r0 + RAMP_S < a < b < r1 - RAMP_S) or not (-RIDE_MAX_DB <= db < 0) or b - a > 5.0:
                raise MasteringError(
                    f"approved ride {a}-{b} s {db} dB: must lie in the reading, last <= 5 s, -{RIDE_MAX_DB}..0 dB"
                )
        pts = segment_points(r0, r1, RAMP_S, [(s.start, s.end, s.gain_db) for s in self.segments])
        return with_rides(pts, self.rides)

    def measure_spans(self) -> list[tuple[str, float, float]]:
        """Each segment without its ramps (source seconds): where its level is measured."""
        out = []
        for k, s in enumerate(self.segments):
            lo = RAMP_S if k == 0 else RAMP_S / 2
            hi = RAMP_S if k == len(self.segments) - 1 else RAMP_S / 2
            out.append((s.kind, s.start + lo, s.end - hi))
        return out


def _weight_outside(r0: float, r1: float) -> str:
    """1 in the protected sections, 0 in the reading (crossfaded over RAMP_S just outside it)."""
    return piecewise_expr([(r0 - RAMP_S, 1.0), (r0, 0.0), (r1, 0.0), (r1 + RAMP_S, 1.0)])


def cut_graph(cuts: Cuts, a_offset: float, points: list[tuple[float, float]] | None, reading: tuple[float, float],
              limit_dbfs: float | None, declick_s: float = 0.0) -> str:  # fmt: skip
    """Audio-only graph (input 0 = the original): on the video clock, the gain curve (None: unity, the QC
    reference), the protected sections through the smooth limiter (``limit_dbfs``; None: none), then the
    render's cuts, sample-exact, with its de-click fades."""
    if a_offset > 0:
        pre = f"adelay=delays={round(a_offset * SR)}S:all=1,"
    elif a_offset < 0:
        pre = f"atrim=start_sample={round(-a_offset * SR)},"
    else:
        pre = ""
    n = len(cuts.franges)
    fc = [
        f"[0:a:0]aresample={SR}:resampler=soxr,asetpts=N/SR/TB,{pre}asetpts=N/SR/TB,apad,aformat=sample_fmts=flt[afull]"
    ]
    if points is None:
        src = "afull"
    else:
        we = _weight_outside(*reading)
        go = piecewise_expr(points)
        smooth = (
            "," + peak_limiter(limit_dbfs, SR, PROTECTED_ATTACK_MS, PROTECTED_RELEASE_MS)
            if limit_dbfs is not None
            else ""
        )
        fc += [
            # the gain curve is evaluated once per audio frame: 64-sample frames (1.3 ms) so short rides and
            # the 0.25 s ramps are applied as QC's per-sample reference expects (1024-sample frames were not)
            f"[afull]asetnsamples=n={GAIN_FRAME}:p=0,asplit=2[ap][ar]",
            f"[ap]volume='{we}':eval=frame:precision=float{smooth},aformat=sample_fmts=flt[pe]",
            f"[ar]volume='({go})*(1-({we}))':eval=frame:precision=float[re]",
            "[pe][re]amix=inputs=2:normalize=0:duration=longest[amx]",
        ]
        src = "amx"
    fc.append(f"[{src}]asplit={n}" + "".join(f"[c{i}]" for i in range(n)))
    cat = []
    for i, (a, b) in enumerate(cuts.franges):
        s0, s1 = round(a * SR / cuts.fps), round(b * SR / cuts.fps)
        fx = ""
        if declick_s and (b - a) / cuts.fps > 4 * declick_s:
            fx = f",afade=t=in:d={declick_s}:curve=qsin,afade=t=out:st={(s1 - s0) / SR - declick_s:.6f}:d={declick_s}:curve=qsin"
        fc.append(f"[c{i}]atrim=start_sample={s0}:end_sample={s1},asetpts=PTS-STARTPTS{fx}[k{i}]")
        cat.append(f"[k{i}]")
    fc.append("".join(cat) + f"concat=n={n}:v=0:a=1,aformat=sample_fmts=flt[aout]")
    return ";".join(fc)


def _render_wav(original: Path, graph: str, out: Path) -> None:
    ffmpeg("-v", "error", "-y", "-i", str(original), "-filter_complex", graph, "-map", "[aout]",
           "-c:a", "pcm_f32le", "-ar", str(SR), str(out))  # fmt: skip


# ----------------------------------------------------------------------------------------- mastering
@dataclass
class Master:
    track: str  # the delivered AAC (m4a)
    reference: str  # the original, cut like the edit, unity gain (float wav): the QC reference
    gains_db: dict[str, float]
    limiter_dbfs: float
    processing_delay_samples: int
    gain_passes: list[dict[str, Any]] = field(default_factory=list)
    tries: list[dict[str, Any]] = field(default_factory=list)


def _edit_windows(spec: Spec, cuts: Cuts) -> list[tuple[str, float, float]]:
    out = []
    for kind, s, e in spec.measure_spans():
        span = cuts.edit_span(s, e)
        if span is None:
            raise MasteringError(f"the edit keeps nothing of the {kind} segment {s}-{e} s")
        out.append((kind, *span))
    return out


def reference(
    original: Path, spec: Spec, cuts: Cuts, a_offset: float, work: Path, declick_s: float = 0.0
) -> Path:
    """The QC reference: the original, cut like the edit, unity gain, float (``audio-reference.wav``)."""
    ref = work / "audio-reference.wav"
    if not ref.exists():
        _render_wav(original, cut_graph(cuts, a_offset, None, spec.reading, None, declick_s), ref)
    return ref


def master(original: Path, spec: Spec, cuts: Cuts, a_offset: float, work: Path, *, declick_s: float = 0.0,
           bitrate: str = BITRATE) -> Master:  # fmt: skip
    """Closed loop per segment (the limiter takes a little off the peaks), then the whole-edit fast limiter,
    its delay measured on the result and removed, the AAC encode checked for true peak (the ceiling lowered
    0.5 dB per try). Writes ``work/audio.m4a`` (create-only) and ``work/audio-reference.wav``."""
    work.mkdir(parents=True, exist_ok=True)
    total = cuts.total_samples
    ref_wav = reference(original, spec, cuts, a_offset, work, declick_s)
    windows = _edit_windows(spec, cuts)
    for seg, (_, a, b) in zip(spec.segments, windows, strict=True):
        seg.gain_db = round(spec.target - loudness(ref_wav, a, b)["I"], 2)
    limit = spec.tp - LIMITER_HEADROOM_DB
    passes: list[dict[str, Any]] = []
    tries: list[dict[str, Any]] = []
    track = work / "audio.m4a"
    if track.exists():
        raise FileExistsError(f"{track} exists: not overwriting")
    probe = _probe_windows(spec, cuts)
    with tempfile.TemporaryDirectory(prefix=".master-", dir=work) as tmpd:
        t = Path(tmpd)
        for k in range(1, MAX_TRIES + 1):
            pre, lim, enc = t / f"pre{k}.wav", t / f"lim{k}.wav", t / f"try{k}.m4a"
            for _ in range(5):
                _render_wav(
                    original, cut_graph(cuts, a_offset, spec.points(), spec.reading, limit, declick_s), pre
                )
                ffmpeg("-v", "error", "-y", "-i", str(pre), "-af", "aformat=sample_fmts=flt," + peak_limiter(limit, SR),
                       "-c:a", "pcm_f32le", str(lim))  # fmt: skip
                levels = {f"{i}:{kind}": loudness(lim, a, b)["I"] for i, (kind, a, b) in enumerate(windows)}
                passes.append(
                    {"limiter_dbfs": limit, "gains_db": [s.gain_db for s in spec.segments], "lufs": levels}
                )
                if all(abs(v - spec.target) <= GAIN_LOOP_LU for v in levels.values()):
                    break
                for seg, v in zip(spec.segments, levels.values(), strict=True):
                    seg.gain_db = round(seg.gain_db + spec.target - v, 2)
            lags = {lag_samples(pcm_exact(pre, p, n, SR), pcm_exact(lim, p, n, SR), SR) for p, n in probe}
            if len(lags) != 1:
                raise MasteringError(f"inconsistent limiter delay {sorted(lags)}: not aligning by guess")
            delay = lags.pop()
            ffmpeg("-v", "error", "-y", "-i", str(lim), "-af", align_filter(delay, total), "-c:a", "aac",
                   "-b:a", bitrate, "-ar", str(SR), str(enc))  # fmt: skip
            whole = loudness(enc)
            tries.append({"try": k, "limiter_dbfs": round(limit, 2), "whole": whole, "delay_samples": delay})
            if whole["TP"] <= spec.tp:
                break
            limit -= 0.5
        enc.rename(track)
    return Master(str(track), str(ref_wav), {f"{s.kind}@{s.start:g}": s.gain_db for s in spec.segments},
                  round(limit, 2), delay, passes, tries)  # fmt: skip


# ----------------------------------------------------------------------------------------- QC
def _probe_windows(spec: Spec, cuts: Cuts) -> list[tuple[float, float]]:
    """Check windows (edit seconds, length) tiling every segment's constant-gain part, never across a cut:
    the whole reading is checked, not samples of it."""
    out = []
    for _, s, e in spec.measure_spans():
        s, e = s + 0.1, e - 0.1
        for fa, fb in cuts.franges:
            a, b = max(s, fa / cuts.fps + 0.05), min(e, fb / cuts.fps - 0.05)
            t = a
            while b - t >= 3.0:
                n = min(PROBE_S, b - t)
                if b - (t + n) < 3.0:
                    n = b - t
                te = cuts.edit_time(t)
                if te is not None:
                    out.append((round(te, 4), round(n, 4)))
                t += n
    if not out:
        raise MasteringError("the edit keeps too little of the reading to check its audio")
    return out


def _curve_edit(points: list[tuple[float, float]], cuts: Cuts, at: float, n: int) -> np.ndarray:
    ts, vs = zip(*points, strict=True)
    src = cuts.source_time(at + np.arange(n) / SR)
    return np.interp(src, ts, vs, left=1.0, right=1.0)


@dataclass
class Check:
    passed: bool = False
    problems: list[str] = field(default_factory=list)
    target_lufs: float = -16.0
    max_tp_dbtp: float = -1.5
    whole: dict[str, float] = field(default_factory=dict)
    segments: list[dict[str, Any]] = field(default_factory=list)
    windows: list[dict[str, Any]] = field(default_factory=list)
    protected: list[dict[str, Any]] = field(default_factory=list)
    noise: list[dict[str, Any]] = field(default_factory=list)
    rides: list[dict[str, Any]] = field(default_factory=list)
    suggested_rides: list[dict[str, Any]] = field(default_factory=list)
    accepted: list[dict[str, Any]] = field(default_factory=list)
    duration_s: tuple[float, float] = (0.0, 0.0)

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


def _suggest(ref: np.ndarray, out: np.ndarray, keep: np.ndarray, limit: float, at: float,
             cuts: Cuts) -> list[dict[str, Any]]:  # fmt: skip
    """The moments that make a window fail, in source seconds: 10 ms blocks taken by their share of the
    residual, largest first, until the rest of the window (what is still ``keep``) meets RESIDUAL_MAX_DB;
    blocks within SUGGEST_MERGE_S are merged and padded by SUGGEST_PAD_S. So a held window always lists
    what to decide on, and accepting exactly these moments makes it pass. Never applied here."""
    hop = SR // 100
    n = min(len(ref), len(out)) // hop
    if n == 0:
        return []
    r, o, k = ref[: n * hop].reshape(n, hop), out[: n * hop].reshape(n, hop), keep[: n * hop].reshape(n, hop)
    err = np.sum(((o - r) ** 2) * k, axis=1)
    sig = float(np.sum((r**2) * k))
    limit_err = sig * 10 ** (RESIDUAL_MAX_DB / 10)
    total, picked = float(err.sum()), []
    for i in np.argsort(err)[::-1]:
        if total <= limit_err or len(picked) >= 200:
            break
        picked.append(int(i))
        total -= float(err[i])
        sig -= float(np.sum((r[i] ** 2) * k[i]))
        limit_err = max(sig, 0.0) * 10 ** (RESIDUAL_MAX_DB / 10)
    spans: list[list[int]] = []
    for i in sorted(picked):
        if spans and (i - spans[-1][1]) * hop / SR <= SUGGEST_MERGE_S:
            spans[-1][1] = i + 1
        else:
            spans.append([i, i + 1])
    out_list = []
    for i0, i1 in spans:
        seg_r, seg_o = r[i0:i1].ravel(), o[i0:i1].ravel()
        over = float(20 * np.log10(np.max(np.abs(seg_r)) + 1e-12) - limit)
        local = residual_db(seg_r, seg_o, 0.0)
        a0, b0 = i0 * hop / SR, i1 * hop / SR
        s = float(cuts.source_time(at + max(0.0, a0 - SUGGEST_PAD_S)))
        e = float(cuts.source_time(at + min(len(ref) / SR - 1 / SR, b0 + SUGGEST_PAD_S)))
        out_list.append({"start": round(s - 0.005, 3), "end": round(e + 0.005, 3), "seconds": round(b0 - a0, 3),
                         "over_ceiling_db": round(over, 1), "local_residual_db": round(local, 1),
                         "gain_db": -round(max(over, 0.0) + 1.0, 1),
                         "why": "limiting reshapes this moment: listen, then add an audio_ride (gain_db) or an audio_accept to the decisions"})  # fmt: skip
    return out_list


def check(out: Path, reference: Path, spec: Spec, cuts: Cuts, limiter_dbfs: float,
          duration_s: float | None = None) -> Check:  # fmt: skip
    """The audio gate on the ENCODED file ``out`` (an mp4 or the m4a track): every segment at the target,
    true peak, distortion (residual against the original at its intended gain, with the approved transient
    rule), alignment (0 samples), speech-to-noise per segment, protected sections untouched but for safe
    peak handling, length. Suggests rides; never applies them."""
    rep = Check(target_lufs=spec.target, max_tp_dbtp=spec.tp)
    sr, dur = audio_info(out)
    expect = cuts.total_samples / SR if duration_s is None else duration_s
    rep.duration_s = (round(expect, 4), round(dur, 4))
    if sr != SR:
        rep.problems.append(f"sample rate {sr}, expected {SR}")
    if abs(dur - expect) > 2048 / SR:
        rep.problems.append(f"audio lasts {dur:.4f} s, the edit {expect:.4f} s")
    rep.whole = loudness(out)
    if rep.whole["TP"] > spec.tp:
        rep.problems.append(f"true peak {rep.whole['TP']} dBTP above {spec.tp}")
    points = spec.points()
    for (kind, a, b), seg in zip(_edit_windows(spec, cuts), spec.segments, strict=True):
        o, r = loudness(out, a, b), loudness(reference, a, b)
        rep.segments.append({"kind": kind, "source_s": [seg.start, seg.end], "edit_s": [round(a, 3), round(b, 3)],
                             "gain_db": seg.gain_db, "original": r, "delivered": o})  # fmt: skip
        if abs(o["I"] - spec.target) > SEGMENT_TOLERANCE_LU:
            rep.problems.append(
                f"{kind} segment at {o['I']} LUFS, target {spec.target} +-{SEGMENT_TOLERANCE_LU}"
            )
        if b - a >= 5.0:
            on, dn = noise_floor_db(reference, a, b), noise_floor_db(out, a, b)
            snr_o, snr_d = r["I"] - on, o["I"] - dn
            rep.noise.append(
                {"kind": kind, "snr_original_db": round(snr_o, 1), "snr_delivered_db": round(snr_d, 1)}
            )
            if snr_d < snr_o - NOISE_MAX_LIFT_DB:
                rep.problems.append(
                    f"{kind}: speech-to-noise {snr_d:.1f} dB, the original's {snr_o:.1f} (max -{NOISE_MAX_LIFT_DB})"
                )
    for at, n in _probe_windows(spec, cuts):
        a, b = pcm_exact(reference, at, n, SR), pcm_exact(out, at, n, SR)
        try:
            lag = lag_samples(a, b, SR)
        except MasteringError:  # a silent window: nothing to align (its residual is ~0 anyway)
            lag = 0
        a_s = a.astype(np.float64) * _curve_edit(points, cuts, at, len(a))
        m = min(len(a_s), len(b))
        keep = np.ones(m, dtype=bool)
        evs, spans = transient_events(pcm_channels(reference, at, n, SR), SR)
        events = []
        for ev in evs:
            i0, i1 = int(ev["i0"]), min(int(ev["i1"]) + 1, m)
            red = float(
                20 * np.log10((np.max(np.abs(a_s[i0:i1])) + 1e-12) / (np.max(np.abs(b[i0:i1])) + 1e-12))
            )
            events.append({"at_s": round(at + i0 / SR, 3), "ms": round(float(ev["seconds"]) * 1000, 1),
                           "original_peak_dbfs": ev["peak_dbfs"], "reduction_db": round(red, 1), "left_out": ev["excluded"]})  # fmt: skip
            if ev["excluded"] and red > TRANSIENT_MAX_REDUCTION_DB:
                rep.problems.append(
                    f"transient at {at + i0 / SR:.3f} s reduced {red:.1f} dB (max {TRANSIENT_MAX_REDUCTION_DB})"
                )
        for x0, x1 in spans:
            keep[x0 : min(x1, m)] = False
        accepted = []
        if spec.accepts:  # owner-accepted moments leave the residual, nothing else does
            src_t = cuts.source_time(at + np.arange(m) / SR)
            for s0, s1 in spec.accepts:
                hit = (src_t >= s0) & (src_t <= s1)
                if hit.any():
                    keep &= ~hit
                    accepted.append({"start": s0, "end": s1})
        res = residual_db(a_s[:m][keep], b[:m][keep], 0.0) if keep.any() else residual_db(a_s[:m], b[:m], 0.0)
        rep.windows.append({"edit_s": at, "seconds": round(n, 3), "lag_samples": lag, "residual_db": round(res, 1),
                            "residual_all_samples_db": round(residual_db(a_s[:m], b[:m], 0.0), 1),
                            "transients": events[:50], "transients_left_out": sum(1 for e in events if e["left_out"]),
                            "accepted_moments": accepted})  # fmt: skip
        if lag != 0:
            rep.problems.append(f"audio shifted by {lag} samples at {at} s")
        if res > RESIDUAL_MAX_DB:
            rep.problems.append(f"distortion at {at} s: residual {res:.1f} dB (max {RESIDUAL_MAX_DB})")
            rep.suggested_rides += _suggest(a_s[:m], b[:m], keep, limiter_dbfs, at, cuts)
    r0, r1 = spec.reading
    for s, e in ((0.0, r0 - RAMP_S - 0.1), (r1 + RAMP_S + 0.1, cuts.franges[-1][1] / cuts.fps - 0.05)):
        span = cuts.edit_span(s, e) if e - s >= 0.5 else None
        if span is None or span[1] - span[0] < 0.5:
            continue
        a, b = span
        c = compare_span(pcm_exact(reference, a, b - a, SR), pcm_exact(out, a, b - a, SR))
        peak = loudness(reference, a, b)["TP"]
        allowed = max(0.0, peak - limiter_dbfs) + 0.5
        rep.protected.append({"edit_s": [round(a, 3), round(b, 3)], "original_tp_dbtp": peak,
                              "allowed_reduction_db": round(allowed, 2), **c})  # fmt: skip
        if (
            c["correlation"] < PROTECTED_MIN_CORR
            or c["rms_change_db"] > PROTECTED_MAX_RISE_DB
            or c["rms_change_db"] < -allowed
        ):
            rep.problems.append(f"protected section {a:.2f}-{b:.2f} s changed: {c['rms_change_db']:+.2f} dB RMS "
                                f"(allowed -{allowed:.2f}..+{PROTECTED_MAX_RISE_DB}), correlation {c['correlation']}")  # fmt: skip
    rep.rides = [{"start": a, "end": b, "gain_db": db, "fade_s": RIDE_FADE_S} for a, b, db in spec.rides]
    rep.accepted = [{"start": a, "end": b} for a, b in spec.accepts]
    if any(w["residual_db"] > RESIDUAL_MAX_DB for w in rep.windows) and not rep.suggested_rides:
        rep.problems.append(
            "held: distortion over the limit but no moment could be isolated (look at the whole window)"
        )
    if rep.suggested_rides:
        rep.problems.append(
            f"held for a decision: {len(rep.suggested_rides)} suggested gain ride(s), none applied"
        )
    rep.passed = not rep.problems
    return rep


def write_report(path: Path, data: dict[str, Any]) -> None:
    with path.open("x", encoding="utf-8") as f:  # create-only
        f.write(json.dumps(data, indent=2))
