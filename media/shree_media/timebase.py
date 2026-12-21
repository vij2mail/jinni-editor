"""Frame and sample arithmetic.

Video is timed by frame index and audio by sample count, never by PTS: intermediates from
chunked runs have irregular PTS, and using them caused 6-18 ms of drift per cut. All maths is
exact (``Fraction``), so 29.97 fps sources work too.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from fractions import Fraction

SAMPLE_RATE = 48_000


def as_fraction(fps: Fraction | float | int | str) -> Fraction:
    """30, 29.97, "30000/1001" or a Fraction -> Fraction."""
    if isinstance(fps, Fraction):
        return fps
    if isinstance(fps, str) and "/" in fps:
        n, d = fps.split("/")
        return Fraction(int(n), int(d))
    f = Fraction(str(fps))
    if f.denominator != 1:
        # 23.976 / 29.97 / 59.94 written as decimals mean the NTSC rates n*1000/1001
        ntsc = Fraction(round(f * Fraction(1001, 1000)) * 1000, 1001)
        if abs(f - ntsc) < Fraction(1, 100):
            return ntsc
    return f


def seconds_to_frame(t: float, fps: Fraction) -> int:
    """Nearest frame boundary to ``t`` seconds."""
    return round(Fraction(str(t)) * fps)


def frame_to_seconds(frame: int, fps: Fraction) -> Fraction:
    return frame / fps


def frame_to_sample(frame: int, fps: Fraction, sample_rate: int = SAMPLE_RATE) -> int:
    """First audio sample of ``frame`` (1600 samples per frame at 30 fps / 48 kHz)."""
    return round(frame * sample_rate / fps)


@dataclass(frozen=True, order=True)
class FrameRange:
    """Frames ``start`` .. ``end - 1`` of the source (end exclusive)."""

    start: int
    end: int

    def __post_init__(self) -> None:
        if self.start < 0 or self.end <= self.start:
            raise ValueError(f"bad frame range {self.start}..{self.end}")

    def __len__(self) -> int:
        return self.end - self.start

    def samples(self, fps: Fraction, sample_rate: int = SAMPLE_RATE) -> tuple[int, int]:
        return frame_to_sample(self.start, fps, sample_rate), frame_to_sample(self.end, fps, sample_rate)


def frame_ranges(
    keep: Iterable[tuple[float, float]], fps: Fraction, total_frames: int | None = None
) -> list[FrameRange]:
    """Snap keep ranges (seconds) to the frame grid; drop empties; clip to the recording."""
    out: list[FrameRange] = []
    for start, end in keep:
        a = seconds_to_frame(start, fps)
        b = seconds_to_frame(end, fps)
        if total_frames is not None:
            b = min(b, total_frames)
        if b > a:
            if out and a < out[-1].end:
                raise ValueError(f"keep ranges overlap at frame {a}")
            out.append(FrameRange(a, b))
    return out


def edited_frames(ranges: Iterable[FrameRange]) -> int:
    return sum(len(r) for r in ranges)
