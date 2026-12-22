"""Thin, testable wrapper around the ffmpeg/ffprobe binaries and the frame-exact cut graph."""

import functools
import re
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

from shree_media.timebase import SAMPLE_RATE, FrameRange

STDERR_TAIL = 4000


class FFmpegError(RuntimeError):
    def __init__(self, cmd: Sequence[str], code: int, stderr: str) -> None:
        self.cmd = list(cmd)
        self.code = code
        self.stderr = stderr
        super().__init__(f"{cmd[0]} exited {code}: {stderr[-STDERR_TAIL:]}")


def require_tools(*names: str) -> None:
    missing = [n for n in (names or ("ffmpeg", "ffprobe")) if shutil.which(n) is None]
    if missing:
        raise FileNotFoundError(f"not on PATH: {', '.join(missing)}")


def run_bytes(cmd: Sequence[str]) -> bytes:
    """Run ffmpeg/ffprobe and return stdout; raise FFmpegError with the tail of stderr on failure."""
    # An argument list, never a shell string: paths with spaces or quotes cannot inject commands.
    proc = subprocess.run(list(cmd), capture_output=True, check=False)  # noqa: S603
    if proc.returncode != 0:
        raise FFmpegError(cmd, proc.returncode, proc.stderr.decode("utf-8", "replace"))
    return proc.stdout


def run_stderr(cmd: Sequence[str]) -> str:
    """Run ffmpeg and return its stderr (where filters such as silencedetect report)."""
    proc = subprocess.run(list(cmd), capture_output=True, check=False)  # noqa: S603
    err = proc.stderr.decode("utf-8", "replace")
    if proc.returncode != 0:
        raise FFmpegError(cmd, proc.returncode, err)
    return err


def audio_align_filter(audio_offset: float, sample_rate: int = SAMPLE_RATE) -> str:
    """Filter prefix that puts an audio stream on the video clock (shift by its start offset)."""
    shift = round(audio_offset * sample_rate)
    if shift > 0:
        return f"adelay=delays={shift}S:all=1,"
    if shift < 0:
        return f"atrim=start_sample={-shift},"
    return ""


_VERSION_RE = re.compile(r"ffmpeg version n?(\d+)\.(\d+)")


def parse_major(version_line: str) -> int | None:
    """Major version from ``ffmpeg -version``'s first line; None for git builds (``N-118000-g…``,
    ``2026-05-06-git-…``), which are newer than any release."""
    m = _VERSION_RE.match(version_line.strip())
    return int(m.group(1)) if m else None


@functools.cache
def ffmpeg_major(binary: str = "ffmpeg") -> int | None:
    out = run_tool([binary, "-hide_banner", "-version"])
    return parse_major(out.splitlines()[0] if out else "")


def filter_complex_file_args(
    path: str | Path, *, major: int | None = None, binary: str = "ffmpeg"
) -> list[str]:
    """Arguments that read the complex filtergraph from ``path``, for the ffmpeg that will run it.

    FFmpeg 7.0 replaced ``-filter_complex_script FILE`` with the generic ``-/filter_complex FILE``
    and later releases (e.g. 9.0.2, the Windows build) removed the old option; Ubuntu 24.04 (CI)
    ships 6.1, which only knows the old one. A file is used rather than ``-filter_complex GRAPH``
    because render graphs are long enough to break Windows' 32 767-character command line.
    """
    if major is None:
        major = ffmpeg_major(binary)
    if major is not None and major < 7:
        return ["-filter_complex_script", str(path)]
    return ["-/filter_complex", str(path)]


def run_tool(cmd: Sequence[str]) -> str:
    """Like run_bytes, decoded as UTF-8 text."""
    return run_bytes(cmd).decode("utf-8", "replace")


def _fps_expr(fps: Fraction) -> str:
    return f"{fps.numerator}/{fps.denominator}"


def cut_filtergraph(
    ranges: Sequence[FrameRange],
    fps: Fraction,
    *,
    audio_offset: float = 0.0,
    video_in: str = "0:v",
    audio_in: str = "0:a",
    sample_rate: int = SAMPLE_RATE,
) -> str:
    """filter_complex that keeps ``ranges`` frame- and sample-exactly; outputs [vout][aout].

    * video: re-clocked by frame index (``setpts=N/(fps*TB)``) before trimming by frame number;
    * audio: resampled to ``sample_rate``, re-clocked by sample count, shifted by the stream
      start offset so it sits on the video clock, padded, then trimmed by sample number.
    """
    if not ranges:
        raise ValueError("nothing to keep")
    r = _fps_expr(fps)
    pre = audio_align_filter(audio_offset, sample_rate)
    n = len(ranges)
    parts = [
        f"[{video_in}]setpts=N/(({r})*TB)[vclk]",
        f"[{audio_in}]aresample={sample_rate},asetpts=N/SR/TB,{pre}asetpts=N/SR/TB,apad[aclk]",
        "[vclk]split=" + str(n) + "".join(f"[vs{i}]" for i in range(n)),
        "[aclk]asplit=" + str(n) + "".join(f"[as{i}]" for i in range(n)),
    ]
    cat = []
    for i, fr in enumerate(ranges):
        s0, s1 = fr.samples(fps, sample_rate)
        parts.append(f"[vs{i}]trim=start_frame={fr.start}:end_frame={fr.end},setpts=N/(({r})*TB)[vt{i}]")
        parts.append(f"[as{i}]atrim=start_sample={s0}:end_sample={s1},asetpts=PTS-STARTPTS[at{i}]")
        cat += [f"[vt{i}]", f"[at{i}]"]
    parts.append("".join(cat) + f"concat=n={n}:v=1:a=1[vout][aout]")
    return ";".join(parts)


@dataclass(frozen=True)
class Encode:
    """Output codecs. The default is the approved final-render setting."""

    video: Sequence[str] = field(
        default_factory=lambda: ["-c:v", "libx264", "-preset", "slow", "-crf", "16", "-pix_fmt", "yuv420p"]
    )
    audio: Sequence[str] = field(default_factory=lambda: ["-c:a", "aac", "-b:a", "256k"])
    extra: Sequence[str] = field(default_factory=lambda: ["-movflags", "+faststart"])


def cut(
    src: str | Path,
    out: str | Path,
    ranges: Sequence[FrameRange],
    fps: Fraction,
    *,
    audio_offset: float = 0.0,
    encode: Encode | None = None,
) -> None:
    """Write ``out`` = the kept frame ranges of ``src`` (never overwrites an existing file)."""
    out = Path(out)
    if out.exists():
        raise FileExistsError(out)
    enc = encode or Encode()
    graph = cut_filtergraph(ranges, fps, audio_offset=audio_offset)
    cmd = [
        "ffmpeg", "-v", "error", "-nostdin", "-n", "-i", str(src),
        "-filter_complex", graph, "-map", "[vout]", "-map", "[aout]",
        "-r", _fps_expr(fps), "-fps_mode", "cfr",
        *enc.video, *enc.audio, "-ar", str(SAMPLE_RATE), *enc.extra, str(out),
    ]  # fmt: skip
    run_tool(cmd)
