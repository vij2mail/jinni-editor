"""Pause detection: ffmpeg silencedetect at -35 dB, pauses of at least 0.18 s.

These pauses anchor the audio-based timeline (word alignment), and camera cuts and B-roll
fades may only fall inside them.
"""

import re
from pathlib import Path

from shree_contracts import Pauses
from shree_contracts.analysis import Pause

from shree_media.ffmpeg import run_stderr

NOISE_DB = -35.0
MIN_PAUSE = 0.18

_START = re.compile(r"silence_start:\s*(-?[\d.]+)")
_END = re.compile(r"silence_end:\s*(-?[\d.]+)")


def parse_silencedetect(stderr: str, duration: float | None = None) -> list[tuple[float, float]]:
    """(start, end) pairs from silencedetect's log; a silence still open at EOF ends at ``duration``."""
    out: list[tuple[float, float]] = []
    start: float | None = None
    for line in stderr.splitlines():
        if m := _START.search(line):
            start = max(0.0, float(m.group(1)))
        elif (m := _END.search(line)) and start is not None:
            out.append((start, float(m.group(1))))
            start = None
    if start is not None and duration is not None and duration > start:
        out.append((start, duration))
    return out


def merge_touching(pauses: list[tuple[float, float]], tolerance: float = 0.002) -> list[tuple[float, float]]:
    """silencedetect sometimes ends one silence and starts the next at the same instant (a split
    inside one pause, no sound between): join those into one pause."""
    out: list[tuple[float, float]] = []
    for a, b in sorted(pauses):
        if out and a - out[-1][1] <= tolerance:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def detect_pauses(
    wav: str | Path,
    *,
    noise_db: float = NOISE_DB,
    min_duration: float = MIN_PAUSE,
    duration: float | None = None,
) -> list[tuple[float, float]]:
    """Run silencedetect on an analysis WAV (from ``audio.extract_speech``)."""
    err = run_stderr([
        "ffmpeg", "-v", "info", "-nostdin", "-i", str(wav),
        "-af", f"silencedetect=noise={noise_db}dB:d={min_duration}", "-f", "null", "-",
    ])  # fmt: skip
    pauses = merge_touching(parse_silencedetect(err, duration))
    return [(round(a, 4), round(b, 4)) for a, b in pauses if b - a >= min_duration]


def to_contract(
    pauses: list[tuple[float, float]],
    *,
    video_id: str,
    source_sha256: str,
    noise_db: float = NOISE_DB,
    min_duration: float = MIN_PAUSE,
) -> Pauses:
    return Pauses(
        videoId=video_id,
        sourceSha256=source_sha256,
        noise_db=noise_db,
        min_duration=min_duration,
        pauses=[Pause(start=a, end=b) for a, b in pauses],
    )
