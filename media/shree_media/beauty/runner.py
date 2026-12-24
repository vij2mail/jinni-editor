"""Chunked, resumable Shimmer runner.

* The recording is cut into frame-exact chunks (default 60 s). Each chunk is decoded by FRAME
  NUMBER, never by timestamp spacing, so chunks join without drift: the keyframes' positions in
  presentation order are read once from the packet list (no decoding), the decoder starts at the
  last keyframe before the chunk and frames are picked by their number counted from there, and
  decoding stops as soon as the chunk is complete.
* Frames outside the ``only`` ranges (effect-free intro, cards, end card) pass through untouched.
* Every finished chunk is written to a temp name and renamed, with a sidecar JSON (preset hash,
  frame range, source): a stopped job redoes only missing chunks; chunks made with another preset
  or source are redone. Chunks can also run as parallel Cloud Run tasks (``run_chunk(i)``).
* ``concat`` joins the chunks and checks the total frame count.
Effects and tracking are the laptop engine's (``engine.py``), per frame exactly as before.
"""

import json
import logging
import os
import subprocess
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

import numpy as np

from shree_media.beauty.presets import needs_face, preset_hash
from shree_media.ffmpeg import FFmpegError, run_tool
from shree_media.probe import count_frames
from shree_media.timebase import FrameRange

log = logging.getLogger("shree_media.beauty")
CHUNK_S = 60.0


@dataclass(frozen=True)
class Chunk:
    index: int
    frames: FrameRange

    @property
    def name(self) -> str:
        return f"beauty_{self.index:04d}_{self.frames.start:06d}_{self.frames.end:06d}.mp4"


def plan_chunks(total_frames: int, fps: float, chunk_s: float = CHUNK_S) -> list[Chunk]:
    size = max(1, round(chunk_s * fps))
    return [
        Chunk(i, FrameRange(a, min(a + size, total_frames)))
        for i, a in enumerate(range(0, total_frames, size))
    ]


def _inside(n: int, only: Sequence[FrameRange] | None) -> bool:
    return only is None or any(r.start <= n < r.end for r in only)


@cache
def keyframes(src: str | Path) -> tuple[tuple[int, float], ...]:
    """(frame number in presentation order, pts seconds) of every keyframe, from the packet list."""
    entries = ["-show_entries", "packet=pts_time,flags", "-of", "csv=p=0"]
    out = run_tool(["ffprobe", "-v", "error", "-select_streams", "v:0", *entries, str(src)])
    pkts: list[tuple[float, bool]] = []
    for line in out.splitlines():
        pts, _, flags = line.partition(",")
        if pts in ("", "N/A"):
            return ()  # no timestamps: decode from the start
        pkts.append((float(pts), "K" in flags))
    order = sorted(range(len(pkts)), key=lambda k: pkts[k][0])
    return tuple((rank, pkts[k][0]) for rank, k in enumerate(order) if pkts[k][1])


def _start(src: str | Path, frame: int) -> tuple[int, list[str]]:
    """(frame number decoding starts at, ffmpeg input options to get there)."""
    best = (0, -1.0)
    for idx, pts in keyframes(src):
        if idx <= frame:
            best = (idx, pts)
    if best[1] <= 0:
        return 0, []
    return best[0], ["-ss", f"{best[1] - 0.0005:.6f}"]  # accurate seek lands on that keyframe


def _frames(
    src: str | Path, rng: FrameRange, w: int, h: int, exact_color: bool = False
) -> Iterator[np.ndarray]:
    """BGR frames of ``rng``. ``exact_color``: decode with the BT.709 matrix, TV range and accurate
    rounding (see shree_media.render.profile), not FFmpeg's defaults."""
    from shree_media.render.profile import DECODE_BGR

    first, seek = _start(src, rng.start)
    a, b = rng.start - first, rng.end - 1 - first
    vf = f"select='between(n\\,{a}\\,{b})'" + (f",{DECODE_BGR}" if exact_color else "")
    cmd = ["ffmpeg", "-v", "error", "-nostdin", *seek, "-i", str(src), "-map", "0:v:0",
           "-vf", vf, "-fps_mode", "passthrough", "-frames:v", str(len(rng)),
           "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]  # fmt: skip
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)  # noqa: S603
    assert proc.stdout is not None
    size = w * h * 3
    try:
        while len(buf := proc.stdout.read(size)) == size:
            yield np.frombuffer(buf, np.uint8).reshape(h, w, 3)
    finally:
        proc.stdout.close()
        err = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
        if (code := proc.wait()) not in (0, -15):
            raise FFmpegError(cmd, code, err)


@dataclass(frozen=True)
class Job:
    src: Path
    work_dir: Path
    cfg: dict[str, Any]
    model_path: Path
    width: int
    height: int
    fps: float
    total_frames: int
    only: tuple[FrameRange, ...] | None = None
    crf: int = 14
    x264_preset: str = "veryfast"
    pix_fmt: str = "yuv420p"  # intermediate chroma: yuv444p keeps full colour resolution between stages
    exact_color: bool = False  # BT.709 / TV range / accurate rounding on decode and encode (profile.HQ_1080)

    @property
    def key(self) -> dict[str, Any]:
        only = None if self.only is None else [[r.start, r.end] for r in self.only]
        key = {"preset": preset_hash(self.cfg), "src": self.src.name, "only": only, "crf": self.crf}
        if self.pix_fmt != "yuv420p":
            key["pix_fmt"] = self.pix_fmt
        if self.exact_color:
            key["exact_color"] = True
        return key


def _sidecar(path: Path) -> Path:
    return path.with_suffix(".json")


def chunk_done(job: Job, chunk: Chunk) -> bool:
    out = job.work_dir / chunk.name
    side = _sidecar(out)
    if not (out.exists() and side.exists()):
        return False
    meta = json.loads(side.read_text(encoding="utf-8"))
    return meta.get("key") == job.key and meta.get("frames") == len(chunk.frames)


def run_chunk(
    job: Job,
    chunk: Chunk,
    *,
    engine_factory: Callable[[dict[str, Any]], Any] | None = None,
    tracker_factory: Callable[[float, dict[str, Any], Path], Any] | None = None,
) -> Path:
    """Process one chunk (idempotent: returns at once if it is already done)."""
    from shree_media.render.profile import encode_args

    out = job.work_dir / chunk.name
    if chunk_done(job, chunk):
        return out
    if engine_factory is None or tracker_factory is None:
        from shree_media.beauty import engine as eng_mod  # needs opencv (+ mediapipe for faces)

        engine_factory = engine_factory or eng_mod.BeautyEngine
        tracker_factory = tracker_factory or eng_mod.FaceTracker
    engine = engine_factory(job.cfg)
    tracker = None
    if needs_face(job.cfg):
        tracker = tracker_factory(job.fps, job.cfg.get("tracking", {}), job.model_path)
        if chunk.frames.start > 0:
            tracker.presence = 0.75  # chunked runs: no fade-in at chunk joins (as on the laptop)
    job.work_dir.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.stem + ".part.mp4")
    tmp.unlink(missing_ok=True)
    enc_cmd = ["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24",
               "-s", f"{job.width}x{job.height}", "-r", f"{job.fps}", "-i", "-",
               *encode_args(job.exact_color),
               "-c:v", "libx264", "-preset", job.x264_preset, "-crf", str(job.crf), "-pix_fmt", job.pix_fmt,
               "-fps_mode", "cfr", str(tmp)]  # fmt: skip
    enc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)  # noqa: S603
    assert enc.stdin is not None
    n, misses, t0 = 0, 0, time.time()
    try:
        for frame in _frames(job.src, chunk.frames, job.width, job.height, job.exact_color):
            idx = chunk.frames.start + n
            if not _inside(idx, job.only):
                out_frame = frame  # effect-free: untouched
            else:
                try:
                    pts, conf = tracker.update(frame) if tracker else (None, 0.0)
                    misses += 1 if tracker is not None and tracker.missed else 0
                    out_frame = engine.apply(frame, pts, conf)
                except Exception as e:  # never fail the video because of one frame (as before)
                    log.warning("frame %d: %s - passing through", idx, e)
                    out_frame = frame
            enc.stdin.write(np.ascontiguousarray(out_frame).tobytes())
            n += 1
    finally:
        enc.stdin.close()
        err = enc.stderr.read().decode("utf-8", "replace") if enc.stderr else ""
        code = enc.wait()
        if tracker is not None and hasattr(tracker, "lm"):
            tracker.lm.close()
    if code != 0:
        raise FFmpegError(enc_cmd, code, err)
    if n != len(chunk.frames) or (got := count_frames(tmp)) != n:
        raise RuntimeError(
            f"chunk {chunk.index}: expected {len(chunk.frames)} frames, decoded {n}, wrote {got}"
        )
    os.replace(tmp, out)
    meta = {"key": job.key, "frames": n, "face_missing": misses, "seconds": round(time.time() - t0, 1)}
    _sidecar(out).write_text(json.dumps(meta), encoding="utf-8")
    log.info("chunk %d (%d frames) done in %.1f s", chunk.index, n, time.time() - t0)
    return out


def run(job: Job, chunk_s: float = CHUNK_S, **factories: Any) -> list[Path]:
    """All chunks in order, skipping the finished ones."""
    return [run_chunk(job, c, **factories) for c in plan_chunks(job.total_frames, job.fps, chunk_s)]


def concat(chunks: Sequence[Path], out: str | Path, *, expected_frames: int) -> Path:
    """Join chunks without re-encoding; refuse if the frame count is not exact."""
    out = Path(out)
    if out.exists():
        raise FileExistsError(out)
    lst = out.with_suffix(".txt")
    lst.write_text("".join(f"file '{Path(c).resolve()}'\n" for c in chunks), encoding="utf-8")
    try:
        run_tool(["ffmpeg", "-v", "error", "-nostdin", "-n", "-f", "concat", "-safe", "0", "-i", str(lst),
                  "-c", "copy", str(out)])  # fmt: skip
    finally:
        lst.unlink(missing_ok=True)
    if (got := count_frames(out)) != expected_frames:
        out.unlink()
        raise RuntimeError(f"concat has {got} frames, expected {expected_frames}")
    return out
