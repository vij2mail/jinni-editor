"""Render-quality knobs (DEV investigation): defaults keep today's behaviour exactly."""

import numpy as np
import pytest
from shree_media.beauty.runner import Job
from shree_media.render import pro_pass

GRADE = {"params": {"contrast": 1.06, "highlight_rolloff": True, "white_balance": {}, "exposure": {}}}


def test_luts_from_recorded_gains_equal_the_measured_build() -> None:
    m = np.array([0.42, 0.45, 0.5])
    neutral = np.array([0.5, 0.52, 0.55])
    g = {
        "params": {
            **GRADE["params"],
            "white_balance": {"auto": True, "strength": 0.6, "max_shift": 0.06},
            "exposure": {"auto": True, "target_mean": 0.48, "deadband": 0.03, "max_gamma_change": 0.08},
        }
    }
    lut, info = pro_pass.build_luts(g, (m, neutral))
    # the sidecar records gains/gamma to 4 decimals: the rebuilt LUT is within 1 code value
    rebuilt = pro_pass.luts_from(g, info["wb_gains_bgr"], info["gamma"])
    assert np.abs(rebuilt.astype(int) - lut.astype(int)).max() <= 1


def test_beauty_job_key_unchanged_for_the_default_format() -> None:
    from pathlib import Path

    base = dict(
        src=Path("a.mov"),
        work_dir=Path("w"),
        cfg={},
        model_path=Path("m"),
        width=8,
        height=8,
        fps=30.0,
        total_frames=10,
    )
    assert "pix_fmt" not in Job(**base).key  # existing chunks stay valid
    assert Job(**base, pix_fmt="yuv444p").key["pix_fmt"] == "yuv444p"  # never mixed with 4:2:0 chunks


def test_camera_interpolation_and_sharpen_order() -> None:
    cv2 = pytest.importorskip("cv2")
    rng = np.random.default_rng(3)
    f = rng.integers(0, 255, (120, 160, 3), dtype=np.uint8)
    plan = {
        "width": 160,
        "height": 120,
        "pro": {
            "camera": {
                "enabled": True,
                "anchor": {"x": 80, "y": 50},
                "shots": [
                    {"start": 0, "end": 10, "camera": "C", "zoom_from": 1.18, "zoom_to": 1.18, "ease": "none"}
                ],
            },
            "grade": {"enabled": True, "range": [0, 10], "params": {"sharpen": {"amount": 0.25}}},
        },
    }
    lut = np.arange(256, dtype=np.uint8).reshape(256, 1, 1).repeat(3, axis=2)
    cubic = pro_pass.ProPass(plan, 160, 120, 30.0, lut).apply(f, 0)
    lanczos = pro_pass.ProPass(plan, 160, 120, 30.0, lut, interpolation="lanczos").apply(f, 0)
    late = pro_pass.ProPass(
        plan, 160, 120, 30.0, lut, interpolation="lanczos", sharpen_after_zoom=True
    ).apply(f, 0)
    assert not np.array_equal(cubic, lanczos) and not np.array_equal(lanczos, late)
    # default = the laptop's order: sharpen, then bicubic warp
    warp = np.float32([[1.18, 0, 80 * (1 - 1.18)], [0, 1.18, 50 * (1 - 1.18)]])
    bl = cv2.GaussianBlur(f, (0, 0), 1.1)
    expect = cv2.warpAffine(
        cv2.addWeighted(f, 1.25, bl, -0.25, 0),
        warp,
        (160, 120),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_REFLECT,
    )
    assert np.array_equal(cubic, expect)
