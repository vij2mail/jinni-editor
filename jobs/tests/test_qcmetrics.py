# ruff: noqa: E501
"""qcmetrics: each picture metric reacts to the defect it is for, and stays quiet on a faithful copy."""

from __future__ import annotations

import cv2
import numpy as np
import pytest
from shree_jobs import qcmetrics as qm

H, W = 360, 640


def scene(seed: int = 3) -> np.ndarray:
    """Textured 'hair' top, smooth gradient backdrop, sharp-edged 'cards' bottom, a skin-coloured oval."""
    rng = np.random.default_rng(seed)
    img = np.zeros((H, W, 3), np.float32)
    img[:] = np.linspace(60, 120, W, dtype=np.float32)[None, :, None]  # gentle backdrop gradient
    tex = cv2.GaussianBlur(rng.normal(0, 40, (H // 3, W)).astype(np.float32), (0, 0), 1.0)
    img[: H // 3] = np.clip(70 + tex[..., None], 0, 255)
    for x in range(80, W - 80, 120):
        cv2.rectangle(img, (x, 2 * H // 3), (x + 80, H - 20), (40, 60, 200), -1)
        cv2.rectangle(img, (x + 10, 2 * H // 3 + 10), (x + 70, H - 30), (230, 230, 240), -1)
    cv2.ellipse(img, (W // 2, H // 2), (60, 80), 0, 0, 360, (120, 150, 200), -1)
    return img


def masks() -> qm.Regions:
    return qm.regions((H, W, 3), None)


def test_a_faithful_copy_passes_everything() -> None:
    o = scene()
    r = masks()
    assert qm.psnr(o, o) == 99.0 and qm.channel_shift(o, o) == [0.0, 0.0, 0.0]
    assert qm.ssim(o, o, r.background | r.hands) == pytest.approx(1.0)
    assert qm.detail_ratio(o, o, r.hair) == pytest.approx(1.0) and qm.hf_ratio(o, o, r.hair) == pytest.approx(
        1.0
    )
    e = qm.strong_edges(o, r.hands)
    assert e.any() and qm.halo(o, e) > 0


def test_blur_is_soft_and_loses_high_frequencies() -> None:
    o = scene()
    f = cv2.GaussianBlur(o, (0, 0), 1.2)
    r = masks()
    assert qm.detail_ratio(f, o, r.hair) < 0.90
    assert qm.hf_ratio(f, o, r.hair) < 0.85
    assert qm.ssim(f, o, r.hands) < 0.97


def test_oversharpening_is_caught_and_rings() -> None:
    o = scene()
    f = np.clip(cv2.addWeighted(o, 2.2, cv2.GaussianBlur(o, (0, 0), 1.5), -1.2, 0), 0, 255)
    r = masks()
    assert qm.detail_ratio(f, o, r.hair) > 1.15
    e = qm.strong_edges(o, r.hands)
    assert qm.halo(f, e) / qm.halo(o, e) - 1 > 0.10


def test_tint_and_skin_changes() -> None:
    o = scene()
    tinted = o + np.array([3.0, 0, -1.0], np.float32)  # blue +3, red -1 levels
    shift = qm.channel_shift(tinted, o, masks().background)
    assert max(abs(v) for v in shift) == pytest.approx(3.0, abs=0.01)
    skin = np.zeros((H, W), bool)
    cv2.ellipse(skin.view(np.uint8), (W // 2, H // 2), (40, 60), 0, 0, 360, 1, -1)
    paler = o.copy()
    paler[skin] = np.clip(paler[skin] * 1.12 + 6, 0, 255)
    assert qm.skin_change(paler, o, skin)[0] > 3.0
    hsv = cv2.cvtColor(o.astype(np.uint8), cv2.COLOR_BGR2HSV)
    hsv[..., 0] = (hsv[..., 0].astype(int) + 4) % 180  # 8 degrees of hue
    rotated = cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR).astype(np.float32)
    assert qm.skin_change(rotated, o, skin)[1] > 3.0
    assert qm.skin_change(o, o, skin) == (0.0, 0.0)


def test_banding_from_quantised_gradients() -> None:
    o = np.zeros((H, W, 3), np.float32)
    o[:] = np.linspace(90, 110, W, dtype=np.float32)[None, :, None] + np.random.default_rng(1).normal(
        0, 0.6, (H, W, 1)
    )
    f = np.round(o / 4) * 4  # posterised: flat steps
    flat = qm.flat_areas(o, np.ones((H, W), bool))
    assert flat.mean() > 0.5
    assert qm.banding(f, flat) - qm.banding(o, flat) != 0


def test_delta_e_on_an_overlay() -> None:
    o = scene()
    mask = np.zeros((H, W), bool)
    mask[250:300, 100:150] = True
    assert qm.delta_e(o, o, mask) == pytest.approx(0.0, abs=1e-6)
    off = o.copy()
    off[mask] += np.array([0, 0, 12.0], np.float32)
    assert qm.delta_e(off, o, mask) > 3.0


def test_collector_reports_and_only_fails_when_enforced() -> None:
    c = qm.Collector(enforce=False)
    for v in (0.99, 0.95):
        c.add("ssim", v)
    chk = c.check("SSIM", "ssim", "min")
    assert chk.status == "WARN" and "would FAIL" in chk.detail and "worst 0.950" in chk.detail
    c.enforce = True
    assert c.check("SSIM", "ssim", "min").status == "FAIL"
    c.add("halo_excess", 0.02)
    assert c.check("halo", "halo_excess", "max").status == "PASS"
    assert "threshold proposed" in c.check("halo", "halo_excess", "max").detail
    assert c.check("skin", "skin_dL", "max").detail == "not measured"
    assert c.summary()["ssim"]["n"] == 2


def test_regions_from_face_points() -> None:
    rng = np.random.default_rng(0)
    pts = np.stack([W / 2 + rng.uniform(-50, 50, 478), H / 3 + rng.uniform(-60, 60, 478)], 1).astype(
        np.float32
    )
    for idx, (cx, cy) in ((qm.LEFT_EYE, (W / 2 - 25, H / 3 - 20)), (qm.RIGHT_EYE, (W / 2 + 25, H / 3 - 20)),
                          (qm.LIPS, (W / 2, H / 3 + 35))):  # fmt: skip
        pts[idx] = np.stack([cx + rng.uniform(-10, 10, len(idx)), cy + rng.uniform(-4, 4, len(idx))], 1)
    over = np.zeros((H, W), bool)
    over[:40, -100:] = True  # a logo
    r = qm.regions((H, W, 3), pts, over)
    assert r.face is not None and r.skin is not None and r.eyes is not None
    assert r.skin.sum() > 1000 and r.eyes.sum() > 100
    assert not (r.skin & r.eyes).any() and not (r.background & r.face).any()
    assert not any((m & over).any() for m in (r.skin, r.eyes, r.hair, r.hands, r.background))


def test_looks_apply_the_plans_full_frame_grade_only() -> None:
    o = np.round(scene())  # decoded frames hold whole code values
    assert np.array_equal(qm.looks({"beauty": {"enabled": False}})(o), o)
    params = {"color_grade": {"enabled": True, "strength": 15, "warmth": 50, "pink": 50},
              "skin_smoothing": {"enabled": True, "strength": 40}}  # fmt: skip
    graded = qm.looks({"beauty": {"enabled": True, "parameters": params}})(o)
    assert graded.shape == o.shape and not np.array_equal(graded, o)
    from shree_media.beauty.engine import BeautyEngine
    from shree_media.beauty.presets import EFFECTS

    cfg = {k: {"enabled": False, "strength": 0} for k in EFFECTS} | params
    assert np.array_equal(graded, BeautyEngine(cfg).frame_looks(o.astype(np.uint8)).astype(np.float32))


def test_shimmer_reference_applies_the_face_effects_on_top_of_the_looks() -> None:
    o = np.round(scene())
    assert qm.shimmer({"beauty": {"enabled": False}}) is None
    params = {"color_grade": {"enabled": True, "strength": 15, "warmth": 50, "pink": 50},
              "face_brightness": {"enabled": True, "strength": 35},
              "skin_smoothing": {"enabled": True, "strength": 40}}  # fmt: skip
    eff = {"beauty": {"enabled": True, "parameters": params}}
    rng = np.random.default_rng(0)
    pts = np.stack([W / 2 + rng.uniform(-55, 55, 478), H / 2 + rng.uniform(-75, 75, 478)], 1).astype(
        np.float32
    )
    look = qm.shimmer(eff)
    assert look is not None
    shimmered = look(o, pts)
    graded = qm.looks(eff)(o)
    assert shimmered.shape == o.shape
    # outside the face only the full-frame looks apply; inside it the face effects change the picture
    assert np.array_equal(shimmered[:20, :20], graded[:20, :20])
    assert not np.array_equal(shimmered[H // 2 - 30 : H // 2 + 30, W // 2 - 30 : W // 2 + 30],
                              graded[H // 2 - 30 : H // 2 + 30, W // 2 - 30 : W // 2 + 30])  # fmt: skip


def test_pro_grade_comes_from_the_render_sidecar_when_recorded() -> None:
    from pathlib import Path

    from shree_jobs.finalqc import _pro_lut
    from shree_media.render import pro_pass

    assert _pro_lut(Path("unused"), {"pro": {"grade": {"enabled": False}}}, 64, 36)[0] is None
    grd = {"enabled": True, "range": [10.0, 50.0],
           "params": {"contrast": 1.04, "highlight_rolloff": True, "white_balance": {"auto": True}, "exposure": {"auto": False}}}  # fmt: skip
    lut, src = _pro_lut(
        Path("unused"), {"pro": {"grade": grd}}, 64, 36, {"wb_gains_bgr": [1.02, 1.0, 0.97], "gamma": 1.0}
    )
    assert src["source"] == "render sidecar" and np.array_equal(
        lut, pro_pass.luts_from(grd, [1.02, 1.0, 0.97], 1.0)
    )


def test_effect_free_psnr_is_judged_against_the_encode_baseline() -> None:
    from shree_jobs.finalqc import _psnr_check

    c = qm.Collector(enforce=True)
    c.add("effect_free_psnr_db", 40.48)
    assert _psnr_check(c).status == "FAIL"  # no baseline: the absolute 45 dB
    c.add("effect_free_encode_baseline_psnr_db", 40.74)
    c.add("effect_free_psnr_vs_baseline_db", -0.26)  # Virgo's end card: compression only
    ok = _psnr_check(c)
    assert ok.status == "PASS" and "40.48 dB" in ok.detail and "40.74 dB" in ok.detail
    c.add("effect_free_psnr_vs_baseline_db", -1.8)  # 1.8 dB worse than the encodes alone: a defect
    assert _psnr_check(c).status == "FAIL"
