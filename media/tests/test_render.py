# ruff: noqa: E501  (long ffmpeg argument lists and plan literals)
"""Renderer + verify (M1-10).

* The filter graph is byte-identical to the laptop scripts' for the approved Gemini plans: the v3
  plan (render_edit_v3.py, no pro section) and the pro plan (render_edit_pro.py). Reference graphs
  were produced by running the laptop scripts' own functions (fixtures/gemini_render_graphs.json).
* A real render of a small synthetic recording goes through every step and its verify report
  passes; verify catches a one-frame slip; the safety rules refuse a wrong SHA-256, an existing
  output and a plan that puts effects on an effect-free section.
"""

import json
import shutil
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from shree_media.ffmpeg import run_tool
from shree_media.hashing import sha256_file
from shree_media.render import (
    Options,
    PlanError,
    RenderError,
    asset_resolver,
    beauty_frames,
    build_graph,
    frame_ranges,
    render,
    validate,
)
from shree_media.render import verify as vfy
from shree_media.render.pro_pass import ProPass, build_luts, ease
from shree_media.timebase import FrameRange

ROOT = Path(__file__).parents[2]
FIX = ROOT / "contracts/tests/fixtures/fd8bc9bdad744be4b90b29f5220e784a"
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


# ---------------------------------------------------------------- graph identical to the laptop


@pytest.mark.parametrize(("key", "plan_file", "voice"), [("v3", "effects-plan_v3.json", ()),
                                                        ("pro", "effects-plan_pro.json", (3.21, 1200))])  # fmt: skip
def test_graph_identical_to_laptop_scripts(key: str, plan_file: str, voice: tuple[float, int]) -> None:
    ref = json.loads((ROOT / "media/tests/fixtures/gemini_render_graphs.json").read_text(encoding="utf-8"))[
        key
    ]
    plan = json.loads((FIX / plan_file).read_text(encoding="utf-8"))
    fr = frame_ranges(plan, 30.0, 25652)
    inputs, fc = build_graph(
        plan, 1920, 1080, 30.0, 855.066667, fr, -0.0213, *voice, P=asset_resolver("/ASSETS")
    )
    assert [list(x) for x in fr] == ref["franges"]
    assert inputs == ref["inputs"]
    assert fc == ref["graph"]


def test_beauty_ranges_match_the_laptop_engine() -> None:
    # engine: a <= n/fps <= b, both inclusive
    assert beauty_frames([[15.8333, 853.0]], 30.0) == (FrameRange(475, 25591),)
    assert beauty_frames([[1.0, 2.0]], 30.0) == (FrameRange(30, 61),)


def test_validate_refuses_effects_on_effect_free_sections() -> None:
    plan = json.loads((FIX / "effects-plan_v3.json").read_text(encoding="utf-8"))
    validate(plan, 30.0)
    bad = json.loads(json.dumps(plan))
    bad["beauty"]["ranges"] = [[10.0, 853.0]]  # Shimmer over the welcome card
    with pytest.raises(PlanError, match="Shimmer range"):
        validate(bad, 30.0)
    bad = json.loads(json.dumps(plan))
    bad["keepRanges"][0]["end"] = 5.0  # intro not kept in full
    with pytest.raises(PlanError, match="not kept in full"):
        validate(bad, 30.0)


# ---------------------------------------------------------------- pro pass maths


def test_pro_pass_zoom_and_grade_range() -> None:
    plan = {"width": 64, "height": 36, "pro": {
        "camera": {"enabled": True, "anchor": {"x": 32, "y": 18},
                   "shots": [{"start": 0.0, "end": 1.0, "camera": "A", "zoom_from": 1.0, "zoom_to": 1.0, "ease": "none"},
                             {"start": 1.0, "end": 2.0, "camera": "C", "zoom_from": 1.18, "zoom_to": 1.18, "ease": "none"}]},
        "grade": {"enabled": False}}}  # fmt: skip
    pytest.importorskip("cv2")
    pp = ProPass(plan, 64, 36, 30.0)
    f = np.zeros((36, 64, 3), np.uint8)
    f[:, 32:] = 200  # left half dark, right half bright
    assert np.array_equal(pp.apply(f, 10), f)  # camera A: untouched
    z = pp.apply(f, 40)  # camera C: zoom about the centre keeps the edge at the centre
    assert z[18, 30].max() < 60 and z[18, 34].min() > 140
    assert pp.camera_frames == {"A": 1, "C": 1}
    assert ease(0.5, "inOutSine") == pytest.approx(0.5) and ease(0.5, "none") == 0.0


def test_grade_lut_keeps_black_and_white_points_and_never_pales_skin() -> None:
    g = {"params": {"white_balance": {"auto": True, "strength": 0.6, "max_shift": 0.04},
                    "exposure": {"auto": True, "target_mean": 0.45, "deadband": 0.06, "max_gamma_change": 0.08},
                    "contrast": 1.06, "highlight_rolloff": True}}  # fmt: skip
    lut, info = build_luts(g, (np.array([0.45, 0.45, 0.45]), np.array([0.5, 0.5, 0.5])))
    assert lut[0].tolist() == [[0, 0, 0]] and info["gamma"] == 1.0 and info["wb_gains_bgr"] == [1.0, 1.0, 1.0]
    assert lut[255, 0].max() <= 248  # highlight shoulder


# ---------------------------------------------------------------- real render, synthetic recording

W, H, FPS, DUR = 640, 360, 30, 30.0


def _make_media(d: Path) -> dict[str, Path]:
    src = d / "proxy.mp4"
    run_tool(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s={W}x{H}:r={FPS}:d={DUR}",
              "-f", "lavfi", "-i", f"anoisesrc=d={DUR}:c=pink:r=48000:a=0.2:seed=3",
              "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-g", "30", "-pix_fmt", "yuv420p",
              "-c:a", "aac", "-b:a", "192k", "-shortest", str(src)])  # fmt: skip
    assets = d / "assets"
    assets.mkdir()
    run_tool(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=320x180:r=30:d=4",
              "-c:v", "libx264", "-pix_fmt", "yuv420p", str(assets / "broll.mp4")])  # fmt: skip
    run_tool(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=white@0.0:s=1920x1080,format=rgba",
              "-frames:v", "1", str(assets / "static.png")])  # fmt: skip
    run_tool(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=yellow:s=200x80,format=rgba",
              "-frames:v", "1", str(assets / "kw.png")])  # fmt: skip
    return {"src": src, "assets": assets}


def _plan(src_sha: str) -> dict[str, Any]:
    return {
        "videoId": "0" * 32, "sourceFile": "rec.mov", "sourceSha256": "f" * 64, "proxySha256": src_sha,
        "fps": FPS, "width": 1920, "height": 1080,
        "keepRanges": [{"start": 0.0, "end": 12.0}, {"start": 12.5, "end": 30.0}],
        "effects_free_sections": [{"start": 0.0, "end": 2.0, "label": "intro"},
                                  {"start": 28.0, "end": 30.0, "label": "THANK YOU end card"}],
        "beauty": {"ranges": [[2.0, 27.9667]]},
        "broll": [{"id": "broll_01", "file": "assets/broll.mp4", "source_start": 20.0, "source_end": 23.0,
                   "duration": 3.0, "fade": 0.5}],
        "graphics": [],
        "static_layers": [{"id": "branding", "file": "assets/static.png", "ranges": [[2.0, 27.9667]]}],
        "pro": {
            "camera": {"enabled": False, "range": [2.0, 28.0]},
            "grade": {"enabled": False},
            "keyword_text": {"enabled": True, "animation": {"fade_in_s": 0.3, "fade_out_s": 0.3, "slide_px": 40},
                             "items": [{"id": "kw_01", "file": "assets/kw.png", "source_start": 5.0,
                                        "source_end": 7.6, "x": 120, "y": 820}]},
            "transitions": {"enabled": True, "audio_micro_crossfade_ms": 6, "dissolves": []},
            "audio": {"enabled": True, "params": json.loads(
                (ROOT / "media/shree_media/data/preset_pro.json").read_text(encoding="utf-8"))["audio"]},
        },
    }  # fmt: skip


@pytest.fixture(scope="module")
def media(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not installed")
    d = tmp_path_factory.mktemp("render")
    m: dict[str, Any] = _make_media(d)
    plan = _plan(sha256_file(m["src"]))
    m["plan"] = d / "effects-plan.json"
    m["plan"].write_text(json.dumps(plan), encoding="utf-8")
    m["dir"] = d
    return m


def _opts(m: dict[str, Any], **kw: Any) -> Options:
    base: dict[str, Any] = {"beauty_cfg": {"name": "none"}, "face_model": Path("none"),
                            "reference_from_proxy": True, "reference_intermediate": m["src"]}  # fmt: skip
    return Options(**{**base, **kw})


@needs_ffmpeg
def test_render_end_to_end_passes_verify(media: dict[str, Any]) -> None:
    out = media["dir"] / "out" / "rec_reference_test.mp4"
    rep = render(media["plan"], media["src"], out, asset_root=media["dir"], opts=_opts(media))
    assert rep["passed"], rep
    assert rep["expected_frames"] == 885 and rep["nb_frames"] == 885
    assert rep["audio_sync_checks"] and all(abs(x["lag_ms"]) <= 1000 / FPS for x in rep["audio_sync_checks"])
    assert all(
        x["diff_prev_same_next"][1] <= min(x["diff_prev_same_next"]) + 0.5
        for x in rep["video_alignment_checks"]
    )
    assert out.exists() and out.with_name("rec_reference_test_render_report.json").exists()
    # never overwrites
    with pytest.raises(FileExistsError):
        render(media["plan"], media["src"], out, asset_root=media["dir"], opts=_opts(media))


@needs_ffmpeg
def test_verify_catches_a_one_frame_slip(media: dict[str, Any]) -> None:
    out = next((media["dir"] / "out").glob("*.mp4"))
    plan = json.loads(media["plan"].read_text(encoding="utf-8"))
    info = vfy.probe(str(media["src"]))
    franges = [(0, 360), (376, 900)]  # the second range one frame late
    rep = vfy.verify(str(out), str(media["src"]), str(media["src"]), plan, franges, FPS, 0.0, 0.0)
    assert not rep["passed"] and "error_video_alignment" in rep
    assert info["fps"] == FPS


@needs_ffmpeg
def test_safety_rules(media: dict[str, Any]) -> None:
    out = media["dir"] / "x" / "rec_reference.mp4"
    with pytest.raises(RenderError, match="SHA-256 mismatch"):
        render(
            media["plan"],
            media["src"],
            out,
            asset_root=media["dir"],
            opts=_opts(media, reference_from_proxy=False),
        )
    with pytest.raises(RenderError, match="reference"):
        render(media["plan"], media["src"], media["dir"] / "x" / "rec_edited_v1.mp4", asset_root=media["dir"],
               opts=_opts(media))  # fmt: skip
    with pytest.raises(RenderError, match="Completed"):
        render(media["plan"], media["src"], media["dir"] / "Completed" / "rec_reference.mp4",
               asset_root=media["dir"], opts=_opts(media))  # fmt: skip
    assert not (media["dir"] / "x").exists()
