"""Frame grid and source <-> edit time on a list of keep ranges."""

import math
from collections.abc import Sequence

Span = tuple[float, float]


def snap(t: float, fps: float) -> float:
    return round(round(t * fps) / fps, 4)


def snap_down(t: float, fps: float) -> float:
    return round(math.floor(t * fps + 1e-6) / fps, 4)


def to_edit(t: float, keeps: Sequence[Span]) -> float | None:
    """Edit time of source time ``t``; None if ``t`` was cut out."""
    done = 0.0
    for a, b in keeps:
        if a <= t <= b:
            return round(done + t - a, 3)
        done += b - a
    return None


def edited_duration(keeps: Sequence[Span]) -> float:
    return round(sum(b - a for a, b in keeps), 4)


def overlaps(a: float, b: float, spans: Sequence[Span]) -> bool:
    return any(a < y and x < b for x, y in spans)


def inside(t: float, spans: Sequence[Span]) -> bool:
    return any(a <= t <= b for a, b in spans)
