# ruff: noqa: E501
"""Frame continuity and encode checks for the final QC (#25, integrity).

* **No duplicated or dropped frames** around every cut and every render chunk join (Shimmer/pro chunks
  are cut from the source every ``CHUNK_S``): for each delivered frame near a join, its own source frame
  (keep ranges: edit -> source) must match it at least as well as the source frames next to it. Frames
  are compared as small grey thumbnails, zero-mean and unit-norm, so the grade and Shimmer (global
  tone, fine skin texture) do not matter but one frame of motion does. The grade, Shimmer and encoding
  lower every score alike, so the test is the order: a neighbour must beat the frame's own source by
  more than ``MARGIN`` (one frame of motion: ~0.01; a still scene, where every neighbour matches:
  < 0.001). Windows under B-roll, graphics or a zoomed camera shot are skipped: there the
  delivered picture is not the source's on purpose.
* **Encode**: H.264 High profile (the HQ_1080 x264 settings), and the average video bitrate above a floor
  for its pixel rate (a starved encode: wrong CRF, a bitrate cap).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from shree_jobs.compare import Check

RADIUS = 3  # delivered frames checked on each side of a join
SEARCH = 2  # source neighbours each one is compared with
MARGIN = 0.003  # correlation by which a neighbour must beat the frame's own source
THUMB = (64, 36)
#: bits per pixel per frame; HQ_1080 (CRF 16, slow) on these recordings is far above both
BPP_FAIL = 0.04  # 1080p30: ~2.5 Mbit/s
BPP_WARN = 0.065  # 1080p30: ~4 Mbit/s
SKIP_MARGIN_S = 0.6


def thumb(img: np.ndarray) -> np.ndarray:
    import cv2

    g = cv2.cvtColor(img.astype(np.uint8), cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img.astype(np.uint8)
    t = cv2.resize(g, THUMB, interpolation=cv2.INTER_AREA).astype(np.float64).ravel()
    t -= t.mean()
    n = float(np.linalg.norm(t))
    return t / n if n > 1e-9 else t


@dataclass
class Window:
    edit_frame: int
    kind: str  # "cut" | "chunk join"
    bad: list[dict[str, Any]] = field(default_factory=list)


def edit_ranges(keeps: Sequence[tuple[float, float]], fps: float) -> list[tuple[int, int, int]]:
    """(first edit frame, source start frame, source end frame) per keep range, snapped to the frame grid
    exactly as the renderer does (``timebase.frame_ranges``). Keep times are stored to 4 decimals
    (139.2667 s x 30 = 4178.001): mapping by seconds lands one range early at every cut."""
    from shree_media.timebase import as_fraction, frame_ranges

    out, acc = [], 0
    for r in frame_ranges(keeps, as_fraction(fps)):
        out.append((acc, r.start, r.end))
        acc += r.end - r.start
    return out


def edit_to_source(keeps: Sequence[tuple[float, float]], fps: float) -> Callable[[int], int]:
    """Edit frame -> source frame, frame-exact (``edit_ranges``)."""
    import bisect

    ranges = edit_ranges(keeps, fps)
    starts = [e0 for e0, _, _ in ranges]

    def to_source(e: int) -> int:
        i = max(0, bisect.bisect_right(starts, e) - 1)
        e0, s0, s1 = ranges[i]
        return min(s0 + (e - e0), s1 - 1)

    return to_source


def joins(
    keeps: Sequence[tuple[float, float]], fps: float, total_edit: int, chunk_frames: int
) -> list[tuple[int, str]]:
    """Edit frames where the cut joins two keep ranges, and where a source render chunk ends."""
    to_source = edit_to_source(keeps, fps)
    out: list[tuple[int, str]] = [(e0, "cut") for e0, _, _ in edit_ranges(keeps, fps)[1:]]
    prev = to_source(0)
    for e in range(1, total_edit):
        s = to_source(e)
        if s // chunk_frames != prev // chunk_frames and s - prev == 1:  # a chunk boundary inside a keep
            out.append((e, "chunk join"))
        prev = s
    return sorted(set(out))


def _runs(idx: Sequence[int]) -> list[tuple[int, int]]:
    """Contiguous [start, end) runs of sorted unique frame numbers."""
    runs: list[tuple[int, int]] = []
    for i in sorted(set(idx)):
        if runs and runs[-1][1] == i:
            runs[-1] = (runs[-1][0], i + 1)
        else:
            runs.append((i, i + 1))
    return runs


FrameReader = Callable[[Path, int, int, int, int], list[np.ndarray]]  # (path, start, end, w, h)


def read_frames(path: Path, start: int, end: int, w: int, h: int) -> list[np.ndarray]:
    from shree_media.beauty.runner import _frames
    from shree_media.timebase import FrameRange

    return list(_frames(path, FrameRange(start, end), w, h, exact_color=True))


def continuity(
    final: Path, original: Path, keeps: Sequence[tuple[float, float]], fps: float, *, edit_frames: int,
    source_frames: int, size: tuple[int, int], source_size: tuple[int, int], chunk_frames: int,
    skip: Sequence[tuple[float, float]] = (), reader: FrameReader = read_frames,
) -> tuple[Check, list[dict[str, Any]]]:  # fmt: skip
    """Check every join; ``skip``: source spans (seconds) where the picture differs on purpose."""
    to_source = edit_to_source(keeps, fps)
    w, h = size
    ow, oh = source_size
    checked, skipped, rows = 0, 0, []
    for e0, kind in joins(keeps, fps, edit_frames, chunk_frames):
        lo, hi = max(0, e0 - RADIUS), min(edit_frames, e0 + RADIUS)
        src = {e: to_source(e) for e in range(lo, hi)}
        if any(a - SKIP_MARGIN_S <= s / fps <= b + SKIP_MARGIN_S for s in src.values() for a, b in skip):
            skipped += 1
            continue
        rendered = reader(final, lo, hi, w, h)
        if len(rendered) != hi - lo:
            rows.append(
                {"edit_frame": e0, "kind": kind, "error": f"decoded {len(rendered)} of {hi - lo} frames"}
            )
            continue
        need = [s + d for s in src.values() for d in range(-SEARCH, SEARCH + 1) if 0 <= s + d < source_frames]
        thumbs: dict[int, np.ndarray] = {}
        for a, b in _runs(need):
            for k, f in enumerate(reader(original, a, b, ow, oh)):
                thumbs[a + k] = thumb(f)
        bad = []
        for i, e in enumerate(range(lo, hi)):
            r = thumb(rendered[i])
            s = src[e]
            scores = {d: float(r @ thumbs[s + d]) for d in range(-SEARCH, SEARCH + 1) if s + d in thumbs}
            if 0 not in scores:
                continue
            best = max(scores, key=lambda d: scores[d])
            if best != 0 and scores[best] - scores[0] > MARGIN:
                bad.append({"edit_frame": e, "source_frame": s, "matches_source": s + best,
                            "c_own": round(scores[0], 5), "c_best": round(scores[best], 5)})  # fmt: skip
        checked += 1
        if bad:
            rows.append({"edit_frame": e0, "kind": kind, "frames": bad})
    status = "FAIL" if rows else ("PASS" if checked else "WARN")
    detail = (f"{checked} join(s) checked ({skipped} under B-roll/graphics/zoom skipped)"
              + (f"; {len(rows)} with a duplicated or dropped frame, first at edit frame {rows[0]['edit_frame']}" if rows else ""))  # fmt: skip
    return Check("no duplicated or dropped frames at joins", status, detail), rows


def encode_info(path: Path) -> dict[str, Any]:
    from shree_media.ffmpeg import run_tool

    out = run_tool(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                    "stream=codec_name,profile,bit_rate:format=size,duration,bit_rate", "-of", "json", str(path)])  # fmt: skip
    data = json.loads(out)
    st = (data.get("streams") or [{}])[0]
    fmt = data.get("format") or {}
    return {"codec": st.get("codec_name"), "profile": st.get("profile"),
            "video_bit_rate": int(st["bit_rate"]) if st.get("bit_rate") else None,
            "bit_rate": int(fmt["bit_rate"]) if fmt.get("bit_rate") else None,
            "size": int(fmt.get("size") or 0), "duration": float(fmt.get("duration") or 0)}  # fmt: skip


def encode_checks(info: dict[str, Any], width: int, height: int, fps: float) -> list[Check]:
    prof_ok = info.get("codec") == "h264" and info.get("profile") == "High"
    checks = [
        Check(
            "H.264 High profile", "PASS" if prof_ok else "FAIL", f"{info.get('codec')} {info.get('profile')}"
        )
    ]
    rate = info.get("video_bit_rate") or info.get("bit_rate")
    if not rate and info.get("duration"):
        rate = info["size"] * 8 / info["duration"]
    if not rate:
        checks.append(Check("bitrate above the floor", "WARN", "bitrate unknown"))
        return checks
    bpp = rate / (width * height * fps)
    status = "FAIL" if bpp < BPP_FAIL else "WARN" if bpp < BPP_WARN else "PASS"
    floor = BPP_FAIL * width * height * fps / 1e6
    checks.append(Check("bitrate above the floor", status,
                        f"{rate / 1e6:.2f} Mbit/s = {bpp:.3f} bit/pixel (floor {floor:.2f} Mbit/s at {width}x{height}@{fps:g})"))  # fmt: skip
    return checks
