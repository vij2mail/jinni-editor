"""Easing curves (t and results in 0..1)."""


def clamp(x: float) -> float:
    return 0.0 if x < 0 else 1.0 if x > 1 else x


def ease_out_back(p: float, s: float = 1.70158) -> float:
    p = clamp(p) - 1
    return 1 + (s + 1) * p**3 + s * p**2


def ease_out_cubic(p: float) -> float:
    return 1 - (1 - clamp(p)) ** 3


def ease_in_quad(p: float) -> float:
    return clamp(p) ** 2


def progress(t: float, start: float, length: float) -> float:
    return clamp((t - start) / length) if length > 0 else float(t >= start)
