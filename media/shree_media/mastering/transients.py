# ruff: noqa: E501
"""The owner-approved transient rule (Dec 2026): which events the distortion residual leaves out."""

from __future__ import annotations

import numpy as np

#: the owner-approved transient rule (Dec 2026): isolated events shorter than this, where the ORIGINAL itself
#: exceeds full scale (table knocks, card taps), are left out of the distortion residual, reported one by one,
#: and their gain reduction is capped
TRANSIENT_MAX_S = 0.100
TRANSIENT_ISOLATION_S = 0.250  # no other such event closer than this
TRANSIENT_MERGE_S = 0.010  # over-full-scale samples closer than this belong to one event
TRANSIENT_MARGIN_S = 0.005  # left out around each event: the limiter's 0.1 ms look-ahead and 1 ms release
TRANSIENT_MAX_REDUCTION_DB = 12.0


def transient_events(orig: np.ndarray, sr: int) -> tuple[list[dict[str, float]], list[tuple[int, int]]]:
    """Events where the original (samples x channels, its own level) exceeds full scale: each with its
    duration and peak; returns (all events, the sample spans that the approved rule leaves out)."""
    over = np.flatnonzero(np.max(np.abs(orig), axis=1) > 1.0)
    if not len(over):
        return [], []
    groups, start, prev = [], over[0], over[0]
    for i in over[1:]:
        if i - prev > TRANSIENT_MERGE_S * sr:
            groups.append((start, prev))
            start = i
        prev = i
    groups.append((start, prev))
    events, spans = [], []
    for k, (a, b) in enumerate(groups):
        gap_before = (a - groups[k - 1][1]) / sr if k else np.inf
        gap_after = (groups[k + 1][0] - b) / sr if k + 1 < len(groups) else np.inf
        dur = (b - a + 1) / sr
        excluded = dur < TRANSIENT_MAX_S and min(gap_before, gap_after) >= TRANSIENT_ISOLATION_S
        events.append({"i0": int(a), "i1": int(b), "seconds": round(dur, 4), "excluded": bool(excluded),
                       "peak_dbfs": round(float(20 * np.log10(np.max(np.abs(orig[a : b + 1])))), 1)})  # fmt: skip
        if excluded:
            m = round(TRANSIENT_MARGIN_S * sr)
            spans.append((max(0, a - m), min(len(orig), b + 1 + m)))
    return events, spans
