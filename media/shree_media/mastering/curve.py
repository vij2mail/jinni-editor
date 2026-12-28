"""The intended gain of the original's audio as a piecewise-linear curve: 1 in the protected sections, one
static gain per segment of the reading (the shared opening, her narration), short ramps, and owner-approved
gain rides. The same curve drives the ffmpeg ``volume`` expression and scales the QC reference.
"""

from __future__ import annotations

import itertools

import numpy as np

from shree_media.mastering.measure import MasteringError


def gain_points(r0: float, r1: float, ramp: float, g_reading: float, opening_end: float | None = None,
                g_opening: float | None = None) -> list[tuple[float, float]]:  # fmt: skip
    """Breakpoints (seconds, linear gain) of the original's gain: 1 outside the reading, ramps of ``ramp`` s
    inside its edges; with a shared opening, its own gain until ``opening_end`` (a ``ramp``-long crossfade
    centred on it), her reading's after."""
    gr = 10 ** (g_reading / 20)
    if opening_end is None or g_opening is None:
        return [(r0, 1.0), (r0 + ramp, gr), (r1 - ramp, gr), (r1, 1.0)]
    go = 10 ** (g_opening / 20)
    b = opening_end
    return [(r0, 1.0), (r0 + ramp, go), (b - ramp / 2, go), (b + ramp / 2, gr), (r1 - ramp, gr), (r1, 1.0)]


#: owner-approved gain rides (Dec 2026): a span of the reading lowered by a fixed amount with short fades, for
#: one emphasised word far louder than the rest of the narration (Scorpio, "obstacle" at 420.3 s). Part of the
#: intended gain: the distortion check compares with the original at this gain, so it still measures only
#: what the limiter does; each ride is recorded in the QC report
RIDE_FADE_S = 0.040
RIDE_MAX_DB = 12.0


def with_rides(
    points: list[tuple[float, float]], rides: list[tuple[float, float, float]]
) -> list[tuple[float, float]]:
    """``points`` (``gain_points``) with each approved ride (start s, end s, dB <= 0) applied: the gain there
    times the ride, ``RIDE_FADE_S`` fades outside the span. A ride must sit where the gain is constant."""
    if not rides:
        return points
    ts, vs = zip(*points, strict=True)
    base = lambda t: float(np.interp(t, ts, vs, left=1.0, right=1.0))  # noqa: E731
    out = list(points)
    for a, b, db in rides:
        lo, hi = a - RIDE_FADE_S, b + RIDE_FADE_S
        if abs(base(lo) - base(hi)) > 1e-9 or any(lo <= t <= hi for t in ts):
            raise MasteringError(
                f"approved ride {a}-{b} s overlaps a gain change: rides must sit inside one segment"
            )
        r = 10 ** (db / 20)
        g = base(a)
        out += [(lo, g), (a, g * r), (b, g * r), (hi, g)]
    return sorted(out)


def piecewise_expr(points: list[tuple[float, float]], outside: float = 1.0) -> str:
    """ffmpeg expression of t for a piecewise-linear curve through ``points`` (``outside`` before / after)."""
    expr = f"{outside}"
    for (t0, v0), (t1, v1) in reversed(list(itertools.pairwise(points))):
        expr = f"if(lt(t,{t1}),{v0}+({v1}-{v0})*(t-{t0})/{t1 - t0},{expr})"
    return f"if(lt(t,{points[0][0]}),{outside},{expr})"


def curve_at(
    points: list[tuple[float, float]], start: float, n: int, sr: int, outside: float = 1.0
) -> np.ndarray:
    t = start + np.arange(n) / sr
    ts, vs = zip(*points, strict=True)
    return np.interp(t, ts, vs, left=outside, right=outside)


def segment_points(r0: float, r1: float, ramp: float,
                   segments: list[tuple[float, float, float]]) -> list[tuple[float, float]]:  # fmt: skip
    """``gain_points`` for any number of segments ``(start s, end s, gain dB)`` covering the reading
    ``r0``-``r1`` in order: ramps of ``ramp`` s inside the reading's edges, a ``ramp``-long crossfade centred
    on each boundary between segments."""
    if not segments:
        raise MasteringError("no audio segments")
    if abs(segments[0][0] - r0) > 1e-6 or abs(segments[-1][1] - r1) > 1e-6:
        raise MasteringError(
            f"segments {segments[0][0]}-{segments[-1][1]} s do not cover the reading {r0}-{r1}"
        )
    gs = [10 ** (g / 20) for _, _, g in segments]
    out = [(r0, 1.0), (r0 + ramp, gs[0])]
    for k in range(1, len(segments)):
        b = segments[k][0]
        if b - ramp / 2 <= out[-1][0] + 1e-9 or b + ramp / 2 >= segments[k][1] - ramp:
            raise MasteringError(f"audio segment boundary at {b} s too close to another gain change")
        out += [(b - ramp / 2, gs[k - 1]), (b + ramp / 2, gs[k])]
    out += [(r1 - ramp, gs[-1]), (r1, 1.0)]
    return out
