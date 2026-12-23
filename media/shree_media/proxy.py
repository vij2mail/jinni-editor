"""Preview proxy: H.264 at most 1080 lines, every frame of the original kept.

Jinni normally uploads a proxy with the original; intake-job makes one only when the manifest has
none. The proxy is for previews only (the final render reads the ORIGINAL), but previews map frame
numbers onto it, so it must have exactly the original's frame count: frames are passed through, never
dropped or duplicated, and the count is checked afterwards.
"""

from pathlib import Path

from shree_media.ffmpeg import run_tool
from shree_media.probe import count_frames

MAX_HEIGHT = 1080
CRF = 23


class ProxyError(RuntimeError):
    pass


def proxy_command(src: Path, out: Path, *, has_audio: bool, preset: str = "veryfast") -> list[str]:
    cmd = ["ffmpeg", "-v", "error", "-nostdin", "-n", "-i", str(src), "-map", "0:v:0"]
    if has_audio:
        cmd += ["-map", "0:a:0"]
    cmd += [
        "-vf", f"scale=-2:'min({MAX_HEIGHT},ih)':flags=lanczos,format=yuv420p",
        "-fps_mode", "passthrough",
        "-c:v", "libx264", "-preset", preset, "-crf", str(CRF),
    ]  # fmt: skip
    if has_audio:
        cmd += ["-c:a", "aac", "-b:a", "128k"]
    cmd += ["-movflags", "+faststart", str(out)]
    return cmd


def make_proxy(src: str | Path, out: str | Path, *, has_audio: bool, frames: int | None = None) -> Path:
    """Encode the proxy (never overwrites ``out``); ``frames``: the original's count, to check against."""
    src, out = Path(src), Path(out)
    if out.exists():
        raise FileExistsError(out)
    run_tool(proxy_command(src, out, has_audio=has_audio))
    if frames is not None and (got := count_frames(out)) != frames:
        raise ProxyError(f"proxy has {got} frames, the original {frames}")
    return out
