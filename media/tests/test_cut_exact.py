"""End-to-end: cut a synthetic clip and prove the result is frame- and sample-exact.

Every video frame's brightness is its frame index, and every audio sample holds the index of
the frame it belongs to, so after a cut each output frame and sample says where it came from.
"""

import shutil
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest
from shree_media import Encode, FFmpegError, FrameRange, cut, probe
from shree_media.ffmpeg import run_bytes, run_tool

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")

FPS = Fraction(30)
N = 90  # 3 s
LOSSLESS = Encode(video=["-c:v", "ffv1", "-pix_fmt", "gray"], audio=["-c:a", "pcm_f32le"], extra=[])


def make_source(path: Path, audio_delay: float = 0.0) -> None:
    run_tool([
        "ffmpeg", "-v", "error", "-nostdin",
        "-f", "lavfi", "-i", f"color=c=black:s=64x36:r=30:d={N / 30},format=gray,geq=lum='N*2'",
        "-f", "lavfi", "-i", f"aevalsrc='floor(t*30)/1000':s=48000:d={N / 30}",
        "-af", f"adelay={int(audio_delay * 1000)}:all=1" if audio_delay else "anull",
        "-c:v", "ffv1", "-c:a", "pcm_f32le", str(path),
    ])  # fmt: skip


def frame_ids(path: Path) -> list[int]:
    raw = run_bytes(["ffmpeg", "-v", "error", "-i", str(path), "-f", "rawvideo", "-pix_fmt", "gray", "-"])
    frames = np.frombuffer(raw, np.uint8).reshape(-1, 36 * 64)
    return [round(f.mean() / 2) for f in frames]


def sample_ids(path: Path) -> np.ndarray:
    raw = run_bytes(["ffmpeg", "-v", "error", "-i", str(path), "-vn", "-f", "f32le", "-ac", "1", "-"])
    return np.rint(np.frombuffer(raw, np.float32) * 1000).astype(int)


@pytest.fixture
def src(tmp_path: Path) -> Path:
    p = tmp_path / "src.mkv"
    make_source(p)
    return p


def test_probe_synthetic(src: Path) -> None:
    m = probe(src)
    assert (m.width, m.height, m.fps, m.total_frames) == (64, 36, FPS, N)
    assert m.has_audio and m.sample_rate == 48000


def test_cut_is_frame_and_sample_exact(src: Path, tmp_path: Path) -> None:
    keep = [FrameRange(0, 20), FrameRange(31, 47), FrameRange(60, 90)]
    out = tmp_path / "cut.mkv"
    cut(src, out, keep, FPS, encode=LOSSLESS)

    want = [i for r in keep for i in range(r.start, r.end)]
    assert frame_ids(out) == want

    samples = sample_ids(out)
    assert len(samples) == len(want) * 1600
    # sample block k (1600 samples) carries the same source frame as output frame k: 0 ms A/V lag
    assert (samples.reshape(-1, 1600) == np.array(want)[:, None]).all()


def test_audio_offset_is_corrected(tmp_path: Path) -> None:
    # the audio content runs 100 ms (3 frames) behind the picture; an offset of -0.1 s trims it back
    src = tmp_path / "late.mkv"
    make_source(src, audio_delay=0.1)
    out = tmp_path / "cut.mkv"
    cut(src, out, [FrameRange(30, 60)], FPS, audio_offset=-0.1, encode=LOSSLESS)
    samples = sample_ids(out).reshape(-1, 1600)
    assert (samples == np.arange(30, 60)[:, None]).all()


def test_never_overwrites(src: Path, tmp_path: Path) -> None:
    out = tmp_path / "exists.mkv"
    out.write_bytes(b"approved output")
    with pytest.raises(FileExistsError):
        cut(src, out, [FrameRange(0, 10)], FPS, encode=LOSSLESS)
    assert out.read_bytes() == b"approved output"


def test_ffmpeg_error_has_stderr(tmp_path: Path) -> None:
    with pytest.raises(FFmpegError, match="No such file"):
        run_tool(["ffmpeg", "-v", "error", "-i", str(tmp_path / "missing.mov"), "-f", "null", "-"])
