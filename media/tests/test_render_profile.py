# ruff: noqa: E501
"""shree_media.render.profile: colour-exact stage hand-offs and the framing policy."""

import json
import subprocess
from importlib import resources
from pathlib import Path

import numpy as np
from shree_media.beauty.runner import _frames
from shree_media.render import graph
from shree_media.render.pro_pass import ProPass
from shree_media.render.profile import BT709_TAGS, HQ_1080, LAPTOP, camera_allowed, encode_args, framing
from shree_media.timebase import FrameRange

W, H = 192, 108


def _preset() -> dict:
    return json.loads(
        resources.files("shree_media.data").joinpath("preset_pro.json").read_text(encoding="utf-8")
    )


def _source(path: Path) -> Path:
    """A colourful BT.709-tagged clip (skin-like and saturated patches)."""
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"smptehdbars=s={W}x{H}:r=30:d=0.2",
         "-vf", "scale=out_color_matrix=bt709:out_range=tv", "-c:v", "libx264", "-crf", "0",
         "-pix_fmt", "yuv444p", *BT709_TAGS, str(path)],
        check=True,
    )  # fmt: skip
    return path


def _round_trip(src: Path, dst: Path, exact: bool) -> Path:
    """One stage hand-off as the render does it: decode to BGR, encode BGR -> x264."""
    frames = list(_frames(src, FrameRange(0, 6), W, H, exact))
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{W}x{H}", "-r", "30",
           "-i", "-", *encode_args(exact), "-c:v", "libx264", "-crf", "0", "-pix_fmt", "yuv444p", str(dst)]  # fmt: skip
    subprocess.run(cmd, input=b"".join(f.tobytes() for f in frames), check=True)
    return dst


def _bgr(path: Path) -> np.ndarray:
    return next(iter(_frames(path, FrameRange(0, 1), W, H, True))).astype(float)


def test_colour_survives_three_stage_hand_offs(tmp_path: Path) -> None:
    """With FFmpeg's defaults this drifted 2-6 levels (version-dependent); exact: < 1 level."""
    cur = ref = _source(tmp_path / "src.mp4")
    for i in range(3):
        cur = _round_trip(cur, tmp_path / f"gen{i}.mp4", True)
    drift = np.abs(_bgr(cur) - _bgr(ref)).reshape(-1, 3).mean(0)
    assert drift.max() < 1.0, drift


def test_framing_never_upscales() -> None:
    p, note = framing(_preset(), 1920, 1080, delivery_h=1080)
    assert not p["camera"]["enabled"] and p["camera"]["target_share"]["A"] == 1.0
    assert not p["zoom"]["push_in"]["enabled"] and "original framing" in note
    p4, note4 = framing(_preset(), 3840, 2160, delivery_h=1080)  # 4K source, 1080p delivery: clean crops
    assert p4["camera"]["enabled"] and p4["camera"]["scales_4k"]["C"] == 1.25 and "on" in note4
    assert not framing(_preset(), 3840, 2160, delivery_h=2160)[0]["camera"]["enabled"]
    assert camera_allowed(2160, 1080, 2.0) and not camera_allowed(1080, 1080, 1.1)


def test_profiles() -> None:
    assert (LAPTOP.intermediate_pix_fmt, LAPTOP.intermediate_crf, LAPTOP.exact_color) == (
        "yuv420p",
        12,
        False,
    )
    assert (HQ_1080.intermediate_pix_fmt, HQ_1080.intermediate_crf, HQ_1080.exact_color) == (
        "yuv444p",
        8,
        True,
    )
    assert encode_args(False) == [] and "out_color_matrix=bt709" in encode_args(True)[1]


def test_graph_converts_overlays_exactly_only_when_asked() -> None:
    plan = {"broll": [], "graphics": [{"file": "a.webm", "source_start": 1.0, "x": 0, "y": 0}], "static_layers": [],
            "keepRanges": [{"start": 0, "end": 2}], "beauty": {"ranges": [[0, 2]]}}  # fmt: skip
    _, laptop = graph.build_graph(plan, 1920, 1080, 30, 2.0, [(0, 60)], 0.0)
    _, exact = graph.build_graph(plan, 1920, 1080, 30, 2.0, [(0, 60)], 0.0, exact_color=True)
    assert not any("bt709" in line for line in laptop)
    assert any("format=rgba,scale=out_color_matrix=bt709" in line for line in exact)
    assert exact[0] == laptop[0]  # the picture itself is never converted


def test_sharpen_amount_override() -> None:
    plan = {"width": 64, "height": 36, "pro": {"grade": {"params": {"sharpen": {"amount": 0.25}}}}}
    lut = np.arange(256, dtype=np.uint8).reshape(256, 1, 1).repeat(3, axis=2)
    assert ProPass(plan, 64, 36, 30.0, lut).sharp == 0.25
    assert ProPass(plan, 64, 36, 30.0, lut, sharpen_amount=0.12).sharp == 0.12
