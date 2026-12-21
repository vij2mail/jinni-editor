"""Keep ranges: pause trim + confirmed retakes, never touching protected sections.

Rule of the approved edits (reproduces all 18 Gemini v3 cuts within one frame):
pauses found by silencedetect at -38 dB lasting >= 0.9 s are shortened, leaving 0.3 s of natural
pause on each side; a pause overlapping a protected section (intro, welcome, DISCLAIMER, THANK YOU,
card drawing/shuffling) is kept in full; confirmed retakes are removed (the last take stays);
everything is snapped to the frame grid.
"""

from collections.abc import Sequence

from shree_media.plan.timing import Span, overlaps, snap

TRIM_NOISE_DB = -38.0
TRIM_MIN_PAUSE_S = 0.9
KEEP_EACH_SIDE_S = 0.3
MIN_KEEP_S = 0.1


def removals(trim_pauses: Sequence[Span], protected: Sequence[Span], retakes: Sequence[Span]) -> list[Span]:
    cuts: list[Span] = []
    for a, b in trim_pauses:
        a2, b2 = a + KEEP_EACH_SIDE_S, b - KEEP_EACH_SIDE_S
        if b - a >= TRIM_MIN_PAUSE_S and b2 > a2 and not overlaps(a2, b2, protected):
            cuts.append((a2, b2))
    for a, b in retakes:
        if overlaps(a, b, protected):
            raise ValueError(f"retake {a}-{b} overlaps a protected section")
        cuts.append((a, b))
    # merge overlapping removals
    merged: list[Span] = []
    for a, b in sorted(cuts):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def keep_ranges(duration: float, fps: float, cuts: Sequence[Span]) -> list[Span]:
    keeps: list[Span] = []
    pos = 0.0
    for a, b in cuts:
        sa, sb = snap(a, fps), snap(b, fps)
        if sa - pos >= MIN_KEEP_S:
            keeps.append((pos, sa))
        pos = max(pos, sb)
    end = round(duration, 6)
    if end - pos > 0:
        keeps.append((pos, end))
    return keeps
