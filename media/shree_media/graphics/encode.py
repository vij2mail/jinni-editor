"""Write overlay animations as VP9 WebM with alpha, and stills as PNG (never overwriting)."""

import subprocess
from collections.abc import Iterable
from pathlib import Path

from PIL import Image

from shree_media.ffmpeg import FFmpegError
from shree_media.graphics.style import FPS


def write_webm(frames: Iterable[Image.Image], out: str | Path, *, fps: int = FPS, crf: int = 18) -> int:
    """VP9 + alpha (yuva420p) WebM; returns the number of frames written."""
    out = Path(out)
    if out.exists():
        raise FileExistsError(out)
    it = iter(frames)
    first = next(it)
    w, h = first.size
    src = ["-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{w}x{h}", "-r", str(fps), "-i", "-"]
    vp9 = ["-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p", "-b:v", "0", "-crf", str(crf), "-row-mt", "1"]
    cmd = ["ffmpeg", "-v", "error", "-nostdin", "-n", *src, *vp9, "-auto-alt-ref", "0", str(out)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)  # noqa: S603
    assert proc.stdin is not None
    n = 0
    try:
        for fr in _chain(first, it):
            if fr.size != (w, h):
                raise ValueError(f"frame {n} is {fr.size}, expected {(w, h)}")
            proc.stdin.write(fr.convert("RGBA").tobytes())
            n += 1
    finally:
        proc.stdin.close()
        err = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
        code = proc.wait()
    if code != 0:
        raise FFmpegError(cmd, code, err)
    return n


def _chain(first: Image.Image, rest: Iterable[Image.Image]) -> Iterable[Image.Image]:
    yield first
    yield from rest


def write_png(image: Image.Image, out: str | Path) -> Path:
    out = Path(out)
    if out.exists():
        raise FileExistsError(out)
    image.save(out, format="PNG")
    return out
