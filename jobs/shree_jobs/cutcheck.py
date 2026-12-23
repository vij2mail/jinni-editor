"""Check every cut of an edit against the audio it ships with: no narration clipped, natural joins.

The audio decides; word timestamps only help explain. Aligned words can stretch across a pause
(transcribe.so and Whisper both do: a word "lasting" 2-4 s over silence), so a word overlapping a
removed span is not by itself a clipped word.

Room tone is measured per recording (10th percentile of 50 ms RMS); speech energy is anything
``SPEECH_ABOVE_FLOOR_DB`` above it. For each join between keep range i and i+1 (the span
[end_i, start_i+1) is removed):

* FAIL, clipped: the removed span contains speech energy (with or without an overlapping word);
* FAIL, cut in sound: the audio within 25 ms of a cut point peaks at or above the trim threshold;
* timestamp overlap (reported, not a failure): a word's timestamps overlap the removed span but the
  removed audio is room tone, so the word was not spoken there;
* margins: from the last speech energy to the out-point and from the in-point to the next speech
  energy (the trim leaves 0.3 s each side); under 0.1 s -> WARN, a hard-sounding join. Margins to the
  word timestamps are reported next to them;
* heard pause: speech end -> speech start across the join, as the viewer hears it.

Speech-energy times resolve to the 50 ms analysis window and err towards less margin (a window that
only partly overlaps speech counts as speech), never towards more.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any

import numpy as np

THRESHOLD_DBFS = -38.0  # shree_media.plan.cut.TRIM_NOISE_DB
EDGE_S = 0.025
MIN_MARGIN_S = 0.1
WIN_S, HOP_S = 0.05, 0.01
SPEECH_ABOVE_FLOOR_DB = 12.0
SEARCH_S = 5.0


@dataclass(frozen=True)
class Join:
    index: int  # between keep[index] and keep[index + 1]
    out_point: float
    in_point: float
    status: str  # PASS | WARN | FAIL
    reason: str
    clipped_words: list[str]  # overlapping words where the removed audio holds speech
    timestamp_overlaps: list[str]  # overlapping words over room tone: timestamps, not speech
    removed_max_rms_db: float
    out_peak_dbfs: float
    in_peak_dbfs: float
    margin_out_s: float | None  # last speech energy -> out-point
    margin_in_s: float | None  # in-point -> next speech energy
    heard_pause_s: float | None
    word_margin_out_s: float | None  # last word end -> out-point (timestamps)
    word_margin_in_s: float | None  # in-point -> next word start (timestamps)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class _Audio:
    def __init__(self, x: np.ndarray, sr: int) -> None:
        y = x.astype(np.float64)
        if x.dtype.kind == "i":
            y /= 32768.0
        self.y, self.sr = y, sr
        win, hop = int(WIN_S * sr), int(HOP_S * sr)
        c = np.concatenate([[0.0], np.cumsum(y * y)])
        starts = np.arange(0, max(1, y.size - win), hop)
        ms = (c[starts + win] - c[starts]) / win
        self.rms_db = 10 * np.log10(ms + 1e-12)
        self.t = starts / sr  # window start times
        self.floor_db = float(np.percentile(self.rms_db, 10))
        self.speech_db = self.floor_db + SPEECH_ABOVE_FLOOR_DB
        self.speech = self.rms_db > self.speech_db

    def peak_dbfs(self, t0: float, t1: float) -> float:
        a = max(0, int(t0 * self.sr))
        seg = np.abs(self.y[a : max(a + 1, int(t1 * self.sr))])
        return float(20 * np.log10(seg.max() + 1e-12)) if seg.size else -120.0

    def windows(self, t0: float, t1: float) -> np.ndarray:
        """Indexes of the windows lying wholly inside [t0, t1]."""
        return np.nonzero((self.t >= t0) & (self.t + WIN_S <= t1))[0]

    def speech_end_before(self, t: float) -> float | None:
        idx = self.windows(t - SEARCH_S, t)
        hits = idx[self.speech[idx]]
        return float(self.t[hits[-1]] + WIN_S) if hits.size else None

    def speech_start_after(self, t: float) -> float | None:
        idx = self.windows(t, t + SEARCH_S)
        hits = idx[self.speech[idx]]
        return float(self.t[hits[0]]) if hits.size else None


def check_joins(
    keeps: Sequence[tuple[float, float]],
    audio: np.ndarray,
    sr: int,
    words: Sequence[tuple[str, float, float]],
) -> list[Join]:
    au = _Audio(audio, sr)
    ws = sorted(words, key=lambda w: w[1])
    joins = []
    for i in range(len(keeps) - 1):
        out_p, in_p = keeps[i][1], keeps[i + 1][0]
        idx = au.windows(out_p, in_p)
        removed_max = float(au.rms_db[idx].max()) if idx.size else -120.0
        speech_removed = bool(idx.size and au.speech[idx].any())
        overlapping = [t for t, s, e in ws if s < in_p and e > out_p]
        clipped = overlapping if speech_removed else []
        ts_only = [] if speech_removed else overlapping
        end, start = au.speech_end_before(out_p), au.speech_start_after(in_p)
        m_out = round(out_p - end, 3) if end is not None else None
        m_in = round(start - in_p, 3) if start is not None else None
        heard = round(m_out + m_in, 3) if m_out is not None and m_in is not None else None
        before = [e for _, s, e in ws if e <= out_p + 1e-6]
        after = [s for _, s, e in ws if s >= in_p - 1e-6]
        w_out = round(out_p - max(before), 3) if before else None
        w_in = round(min(after) - in_p, 3) if after else None
        pk_out = au.peak_dbfs(out_p - EDGE_S, out_p + EDGE_S)
        pk_in = au.peak_dbfs(in_p - EDGE_S, in_p + EDGE_S)
        if speech_removed:
            status, reason = "FAIL", f"speech energy in the removed span (up to {removed_max:.1f} dB RMS)"
        elif max(pk_out, pk_in) >= THRESHOLD_DBFS:
            status, reason = "FAIL", "a cut point lands in sound"
        elif (m_out is not None and m_out < MIN_MARGIN_S) or (m_in is not None and m_in < MIN_MARGIN_S):
            status, reason = "WARN", "speech within 0.1 s of a cut point (hard join)"
        else:
            status = "PASS"
            reason = "removed span is room tone" + ("; word timestamps overlap it" if ts_only else "")
        joins.append(
            Join(
                i,
                out_p,
                in_p,
                status,
                reason,
                clipped,
                ts_only,
                round(removed_max, 1),
                round(pk_out, 1),
                round(pk_in, 1),
                m_out,
                m_in,
                heard,
                w_out,
                w_in,
            )
        )
    return joins


def room_tone(audio: np.ndarray, sr: int) -> tuple[float, float]:
    """(room-tone floor, speech threshold) in dB RMS, as used by check_joins."""
    au = _Audio(audio, sr)
    return au.floor_db, au.speech_db
