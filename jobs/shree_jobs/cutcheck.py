"""Check every cut of an edit against the audio it ships with: no narration clipped, natural joins.

For each join between keep range i and i+1 (the span [end_i, start_i+1) is removed):

* clipped: a spoken word (aligned words.json) overlaps the removed span -> FAIL;
* quiet join: the audio within 25 ms of each cut point peaks below the trim threshold (-38 dBFS),
  so the cut lands in a pause, not in sound -> FAIL otherwise;
* margins: time from the last word to the out-point and from the in-point to the next word
  (the trim leaves 0.3 s each side); under 0.1 s -> WARN (a hard-sounding join);
* heard pause: last word -> next word across the join, as the viewer hears it (reported).

Pure function: the audio (16 kHz analysis WAV, the same one the cut was computed from), the keep
ranges and the words come in, a list of joins goes out.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any

import numpy as np

THRESHOLD_DBFS = -38.0  # shree_media.plan.cut.TRIM_NOISE_DB
EDGE_S = 0.025
MIN_MARGIN_S = 0.1


@dataclass(frozen=True)
class Join:
    index: int  # between keep[index] and keep[index + 1]
    out_point: float
    in_point: float
    status: str  # PASS | WARN | FAIL
    clipped_words: list[str]
    out_peak_dbfs: float
    in_peak_dbfs: float
    margin_out_s: float | None  # last word end -> out-point
    margin_in_s: float | None  # in-point -> next word start
    heard_pause_s: float | None  # last word end -> next word start, after the cut

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _peak_dbfs(x: np.ndarray, sr: int, t0: float, t1: float) -> float:
    a, b = max(0, int(t0 * sr)), max(int(t0 * sr) + 1, int(t1 * sr))
    seg = np.abs(x[a:b].astype(np.float64))
    if x.dtype.kind == "i":
        seg = seg / 32768.0
    return float(20 * np.log10(seg.max() + 1e-12)) if seg.size else -120.0


def check_joins(
    keeps: Sequence[tuple[float, float]],
    audio: np.ndarray,
    sr: int,
    words: Sequence[tuple[str, float, float]],
) -> list[Join]:
    joins = []
    ws = sorted(words, key=lambda w: w[1])
    for i in range(len(keeps) - 1):
        out_p, in_p = keeps[i][1], keeps[i + 1][0]
        clipped = [t for t, s, e in ws if s < in_p and e > out_p]
        before = [e for _, s, e in ws if e <= out_p + 1e-6]
        after = [s for _, s, e in ws if s >= in_p - 1e-6]
        m_out = round(out_p - max(before), 3) if before else None
        m_in = round(min(after) - in_p, 3) if after else None
        heard = round(m_out + m_in, 3) if m_out is not None and m_in is not None else None
        pk_out = _peak_dbfs(audio, sr, out_p - EDGE_S, out_p + EDGE_S)
        pk_in = _peak_dbfs(audio, sr, in_p - EDGE_S, in_p + EDGE_S)
        if clipped or max(pk_out, pk_in) >= THRESHOLD_DBFS:
            status = "FAIL"
        elif (m_out is not None and m_out < MIN_MARGIN_S) or (m_in is not None and m_in < MIN_MARGIN_S):
            status = "WARN"
        else:
            status = "PASS"
        joins.append(
            Join(i, out_p, in_p, status, clipped, round(pk_out, 1), round(pk_in, 1), m_out, m_in, heard)
        )
    return joins
