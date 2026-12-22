import importlib.util
import json
import shutil
from itertools import pairwise
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from shree_evals import golden as gold
from shree_media.beauty import Job, chunk_done, concat, load_preset, needs_face, plan_chunks, preset_hash, run
from shree_media.beauty.runner import _frames
from shree_media.ffmpeg import run_tool
from shree_media.timebase import FrameRange

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
W, H, N = 64, 36, 60
RAMP = f"color=c=black:s={W}x{H}:r=30:d=2,format=gray,geq=lum='12+N*3'"
CHUNK_S = 20 / 30  # 3 chunks of 20 frames


# ---------------------------------------------------------------- presets


def write_presets(d: Path) -> Path:
    soft = {
        "name": "Soft",
        "glow": {"enabled": True, "strength": 30},
        "color_grade": {"enabled": True, "strength": 10},
    }
    (d / "Soft.json").write_text(json.dumps(soft), encoding="utf-8")
    (d / "Shimmer.json").write_text(
        json.dumps({"name": "Shimmer", "extends": "Soft", "glow": {"strength": 65}}), encoding="utf-8"
    )
    (d / "Loop.json").write_text(json.dumps({"name": "Loop", "extends": "Loop"}), encoding="utf-8")
    return d


def test_preset_extends_and_overrides(tmp_path: Path) -> None:
    d = write_presets(tmp_path)
    cfg = load_preset("Shimmer", d, ["lipstick.strength=30", "blush.color=#E8939B"])
    assert cfg["glow"] == {"enabled": True, "strength": 65}  # merged over Soft
    assert cfg["color_grade"]["strength"] == 10 and cfg["lipstick"] == {"enabled": True, "strength": 30}
    assert cfg["blush"]["color"] == "#E8939B" and cfg["tracking"]["hold_frames"] == 15
    assert needs_face(cfg) and preset_hash(cfg) == preset_hash(
        load_preset("Shimmer", d, ["lipstick.strength=30", "blush.color=#E8939B"])
    )
    assert preset_hash(cfg) != preset_hash(load_preset("Shimmer", d))
    with pytest.raises(ValueError, match="loop"):
        load_preset("Loop", d)
    with pytest.raises(FileNotFoundError):
        load_preset("Nope", d)


def test_chunks_tile_the_recording() -> None:
    chunks = plan_chunks(25652, 30.0)
    assert len(chunks) == 15 and chunks[0].frames == FrameRange(0, 1800) and chunks[-1].frames.end == 25652
    assert all(a.frames.end == b.frames.start for a, b in pairwise(chunks))


# ---------------------------------------------------------------- runner (fake engine)


@pytest.fixture
def clip(tmp_path: Path) -> Path:
    """60 grey frames whose brightness is 12 + 3 x their frame number: a one-frame slip shows as 3 levels."""
    p = tmp_path / "src.mkv"
    run_tool(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", RAMP,
              "-c:v", "ffv1", "-pix_fmt", "gray", str(p)])  # fmt: skip
    return p


class AddHundred:
    calls = 0

    def __init__(self, cfg: dict[str, Any]) -> None:
        pass

    def apply(self, frame: np.ndarray, pts: Any, conf: float) -> np.ndarray:
        AddHundred.calls += 1
        return np.clip(frame.astype(int) + 60, 0, 255).astype(np.uint8)


def job(clip: Path, work: Path, **kw: Any) -> Job:
    cfg = {"name": "Test", "color_grade": {"enabled": True, "strength": 10}}  # frame look only: no tracker
    args: dict[str, Any] = {"src": clip, "work_dir": work, "cfg": cfg, "model_path": Path("none")}
    args |= {"width": W, "height": H, "fps": 30.0, "total_frames": N, "only": (FrameRange(10, 45),), "crf": 0}
    return Job(**{**args, **kw})


def grey(path: Path) -> list[float]:
    return [float(f.mean()) for f in _frames(path, FrameRange(0, 10_000), W, H)]


FAKE = {"engine_factory": AddHundred, "tracker_factory": lambda *a: None}


@needs_ffmpeg
def test_chunks_are_frame_exact_and_only_touch_the_reading(clip: Path, tmp_path: Path) -> None:
    j = job(clip, tmp_path / "work")
    AddHundred.calls = 0
    parts = run(j, chunk_s=CHUNK_S, **FAKE)
    assert len(parts) == 3 and AddHundred.calls == 35
    out = concat(parts, tmp_path / "beauty.mp4", expected_frames=N)
    src = grey(clip)
    want = [v + (60 if 10 <= n < 45 else 0) for n, v in enumerate(src)]  # the fake adds 60 grey levels
    got = grey(out)
    err = np.array(got) - np.array(want)
    # a constant ~3-level bias comes from the RGB->YUV range conversion; a slipped frame would add 3
    assert len(got) == N and np.abs(err - np.median(err)).max() <= 1.5


@needs_ffmpeg
def test_resume_redoes_only_missing_chunks(clip: Path, tmp_path: Path) -> None:
    j = job(clip, tmp_path / "work")
    parts = run(j, chunk_s=CHUNK_S, **FAKE)
    parts[1].unlink()
    AddHundred.calls = 0
    run(j, chunk_s=CHUNK_S, **FAKE)
    assert AddHundred.calls == 20  # only chunk 1 (frames 20-39, all inside the reading) again
    other = job(clip, tmp_path / "work", crf=1)  # other settings: nothing reused
    assert not any(chunk_done(other, c) for c in plan_chunks(N, 30.0, CHUNK_S))


@needs_ffmpeg
def test_concat_refuses_wrong_count_and_overwrite(clip: Path, tmp_path: Path) -> None:
    parts = run(job(clip, tmp_path / "work"), chunk_s=CHUNK_S, **FAKE)
    with pytest.raises(RuntimeError, match="expected 61"):
        concat(parts, tmp_path / "a.mp4", expected_frames=61)
    concat(parts, tmp_path / "b.mp4", expected_frames=N)
    with pytest.raises(FileExistsError):
        concat(parts, tmp_path / "b.mp4", expected_frames=N)


# ---------------------------------------------------------------- the real engine (golden)


@pytest.mark.golden
@pytest.mark.skipif(gold.root() is None, reason="SHREE_GOLDEN_ROOT not set")
def test_port_is_identical_to_the_laptop_engine() -> None:
    """The golden package carries the laptop's tools/beauty (engine, presets, face model)."""
    pytest.importorskip("mediapipe", reason="needs the beauty extra")
    from shree_media.beauty import engine as port

    beauty = gold.golden_file("beauty", "beauty_engine_v2.py").parent
    BEAUTY = str(beauty)  # noqa: N806

    spec = importlib.util.spec_from_file_location("orig_beauty", f"{BEAUTY}/beauty_engine_v2.py")
    assert spec and spec.loader
    orig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(orig)
    cfg = load_preset("Shimmer", f"{BEAUTY}/presets")
    assert cfg == orig.load_preset("Shimmer")
    src = gold.golden_proxy(gold.GEMINI)
    t_o, e_o = orig.FaceTracker(30.0, cfg["tracking"]), orig.BeautyEngine(cfg)
    t_p, e_p = (
        port.FaceTracker(30.0, cfg["tracking"], f"{BEAUTY}/models/face_landmarker.task"),
        port.BeautyEngine(cfg),
    )
    for f in _frames(src, FrameRange(1500, 1530), 1920, 1080):
        a = e_o.apply(f, *t_o.update(f))
        b = e_p.apply(f, *t_p.update(f))
        assert np.array_equal(a, b)
    t_o.lm.close()
    t_p.lm.close()


@needs_ffmpeg
def test_seeking_by_keyframe_stays_frame_exact(tmp_path: Path) -> None:
    """H.264 with B-frames and a keyframe every 12 frames: any range starting mid-GOP must come
    out exactly (frame k has brightness 12 + 3 k)."""
    src = tmp_path / "gop.mp4"
    run_tool(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", RAMP,
              "-c:v", "libx264", "-qp", "0", "-g", "12", "-bf", "2", "-pix_fmt", "yuv420p",
              str(src)])  # fmt: skip
    ref = grey(src)  # decoded from the start
    assert len(ref) == N
    for a, b in [(0, 7), (5, 30), (13, 14), (24, 60), (37, 51)]:
        got = [float(f.mean()) for f in _frames(src, FrameRange(a, b), W, H)]
        assert got == ref[a:b], (a, b)
