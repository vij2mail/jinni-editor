# ruff: noqa: E501, N806
"""Picture metrics for the final QC (#25 part 2): the delivered frame against the ORIGINAL at the same
source frame, measured per region.

Reference = the original passed through the plan's own full-frame looks (Shimmer's colour grade, and the
pro grade LUT when the plan has one): what the render should be outside the face, where Shimmer's local
effects (smoothing, make-up, glow) are judged on their own. Regions come from face landmarks on the
original (MediaPipe, the model render-job uses); without a face only the fixed regions are measured.

Thresholds (``THRESHOLDS``) are the ones agreed in #25; where #25 gave no number the value is marked
``proposed``. A check reports its measured values; until the thresholds are confirmed on the approved
references (``enforce=False``) a value past its limit is reported as WARN "would FAIL", never FAIL.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from shree_jobs.compare import Check

#: name -> (limit, comparison, agreed in #25?)
THRESHOLDS: dict[str, tuple[float, str, bool]] = {
    "effect_free_psnr_db": (45.0, ">=", True),  # used only when the encode baseline cannot be measured
    # calibration (Dec 2026, Virgo + Leo HQ_1080): the agreed encodes alone (yuv444p CRF 8, then CRF 16
    # yuv420p) reach 40.7-43.8 dB on the effect-free frames; renders sit 0.07-0.26 dB below that. 45 dB
    # is not reachable at CRF 16, so a defect is measured against what the encodes alone cost: proposed
    "effect_free_psnr_vs_baseline_db": (-0.5, ">=", False),
    "effect_free_shift": (0.5, "<=", True),
    "reading_channel_shift": (1.5, "<=", True),
    # vs the Shimmer look; #25 gives no number. HQ_1080 renders measure <= +0.10 L* (Virgo, Leo), the old
    # laptop pipeline +1.36/+1.44: proposed 1.5 (tighter than the first proposal, 3.0)
    "skin_dL": (1.5, "<=", False),
    "skin_hue_deg": (3.0, "<=", True),
    "overlay_dE": (3.0, "<=", True),
    "detail_min": (0.90, ">=", True),
    "detail_max": (1.15, "<=", True),
    "hf_ratio": (0.85, ">=", True),
    "halo_excess": (0.10, "<=", False),  # #25: "original's + a small margin": proposed +10 %
    "blockiness": (0.05, "<=", True),
    "banding_excess": (0.05, "<=", False),  # #25: banding check (no number): proposed, as blockiness
    "ssim": (0.97, ">=", True),
    "flicker": (1.0, "<=", True),
}

# MediaPipe face mesh (478 points) index sets
LIPS = [61, 146, 91, 181, 84, 17, 314, 405, 321, 375, 291, 409, 270, 269, 267, 0, 37, 39, 40, 185]
LEFT_EYE = [33, 7, 163, 144, 145, 153, 154, 155, 133, 173, 157, 158, 159, 160, 161, 246]
RIGHT_EYE = [263, 249, 390, 373, 374, 380, 381, 382, 362, 398, 384, 385, 386, 387, 388, 466]
LEFT_BROW = [70, 63, 105, 66, 107, 55, 65, 52, 53, 46]
RIGHT_BROW = [300, 293, 334, 296, 336, 285, 295, 282, 283, 276]


def passes(name: str, value: float) -> bool:
    limit, op, _ = THRESHOLDS[name]
    return value >= limit if op == ">=" else value <= limit


# ---- regions ---------------------------------------------------------------------------------------


@dataclass
class Regions:
    """Boolean masks (H x W) for one frame; ``face`` is None when no face was found."""

    face: np.ndarray | None
    skin: np.ndarray | None
    eyes: np.ndarray | None
    hair: np.ndarray
    hands: np.ndarray
    background: np.ndarray  # neither face, hair nor overlays: SSIM / colour / banding


def regions(shape: tuple[int, ...], pts: np.ndarray | None, overlay: np.ndarray | None = None) -> Regions:
    import cv2

    H, W = shape[:2]
    over = overlay if overlay is not None else np.zeros((H, W), bool)

    def box(x0: float, y0: float, x1: float, y1: float) -> np.ndarray:
        m = np.zeros((H, W), bool)
        m[max(0, int(y0)) : min(H, int(y1)), max(0, int(x0)) : min(W, int(x1))] = True
        return m

    if pts is None:
        hair = box(W / 4, 0, 3 * W / 4, H / 4) & ~over
        hands = box(W / 5, H / 2, 4 * W / 5, H) & ~over
        return Regions(None, None, None, hair, hands, ~(hair | hands | over))
    face = np.zeros((H, W), np.uint8)
    cv2.fillConvexPoly(face, cv2.convexHull(np.round(pts).astype(np.int32)), 1)
    x0, y0 = pts.min(0)
    x1, y1 = pts.max(0)
    fw, fh = x1 - x0, y1 - y0
    holes = np.zeros((H, W), np.uint8)
    for idx in (LIPS, LEFT_EYE, RIGHT_EYE, LEFT_BROW, RIGHT_BROW):
        cv2.fillConvexPoly(holes, cv2.convexHull(np.round(pts[idx]).astype(np.int32)), 1)
    k = max(3, int(fw * 0.04)) | 1
    holes = cv2.dilate(holes, np.ones((k, k), np.uint8))
    skin = cv2.erode(face, np.ones((k, k), np.uint8)).astype(bool) & ~holes.astype(bool) & ~over
    eyes = np.zeros((H, W), bool)
    for idx in (LEFT_EYE, RIGHT_EYE):
        ex0, ey0 = pts[idx].min(0)
        ex1, ey1 = pts[idx].max(0)
        cx, cy, hw, hh = (ex0 + ex1) / 2, (ey0 + ey1) / 2, (ex1 - ex0) * 0.8, (ey1 - ey0) * 1.6
        eyes |= box(cx - hw, cy - hh, cx + hw, cy + hh)
    eyes &= ~over
    hair = box(x0 - 0.25 * fw, y0 - 0.55 * fh, x1 + 0.25 * fw, y0 + 0.05 * fh) & ~face.astype(bool) & ~over
    hands = box(W / 5, min(H - 2, y1 + 0.35 * fh), 4 * W / 5, H) & ~over
    near_face = box(x0 - 0.6 * fw, y0 - 0.7 * fh, x1 + 0.6 * fw, y1 + 0.3 * fh)
    return Regions(face.astype(bool), skin, eyes & ~skin, hair, hands, ~(near_face | hands | over))


def face_points(model: Path | None) -> Callable[[np.ndarray], np.ndarray | None]:
    """A function: BGR frame -> 478 face points in pixels (None if no face / no model)."""
    if model is None or not Path(model).exists():
        return lambda img: None
    from shree_media.beauty.engine import FaceTracker

    tracker = FaceTracker(30.0, {"min_confidence": 0.4}, model)

    def find(img: np.ndarray) -> np.ndarray | None:
        pts, _ = tracker._full(np.ascontiguousarray(img.astype(np.uint8)))
        return pts

    return find


# ---- reference ---------------------------------------------------------------------------------------


def looks(eff: dict[str, Any], pro_lut: np.ndarray | None = None) -> Callable[[np.ndarray], np.ndarray]:
    """The plan's full-frame looks: Shimmer's colour grade (``BeautyEngine.frame_looks``) on the reading,
    then the pro grade LUT if any. Local face effects are not applied (they are judged separately)."""
    import cv2

    beauty = eff.get("beauty") or {}
    engine = None
    if beauty.get("enabled"):
        from shree_media.beauty.engine import BeautyEngine
        from shree_media.beauty.presets import EFFECTS

        cfg = {k: {"enabled": False, "strength": 0} for k in EFFECTS} | dict(beauty.get("parameters") or {})
        engine = BeautyEngine(cfg)

    def apply(img: np.ndarray) -> np.ndarray:
        if engine is None and pro_lut is None:
            return img.astype(np.float32)
        out = np.clip(np.round(img), 0, 255).astype(np.uint8)
        if engine is not None:
            out = engine.frame_looks(out)
        if pro_lut is not None:
            out = cv2.LUT(out, pro_lut)
        return out.astype(np.float32)

    return apply


def shimmer(
    eff: dict[str, Any], pro_lut: np.ndarray | None = None
) -> Callable[[np.ndarray, np.ndarray], np.ndarray] | None:
    """The plan's full Shimmer look on one frame (``BeautyEngine.apply`` with this frame's landmarks, full
    confidence), then the pro LUT: what the face should look like. Skin, face detail and eyes are judged
    against it, so Shimmer's intended lift and smoothing are not counted as a defect, and only what the
    pipeline adds on top is. None when the plan has no Shimmer."""
    import cv2

    beauty = eff.get("beauty") or {}
    if not beauty.get("enabled"):
        return None
    from shree_media.beauty.engine import BeautyEngine
    from shree_media.beauty.presets import EFFECTS

    cfg = {k: {"enabled": False, "strength": 0} for k in EFFECTS} | dict(beauty.get("parameters") or {})

    def apply(img: np.ndarray, pts: np.ndarray) -> np.ndarray:
        out = BeautyEngine(cfg).apply(np.clip(np.round(img), 0, 255).astype(np.uint8), pts, 1.0)
        if pro_lut is not None:
            out = cv2.LUT(out, pro_lut)
        return out.astype(np.float32)

    return apply


# ---- metrics ----------------------------------------------------------------------------------------


def psnr(a: np.ndarray, b: np.ndarray) -> float:
    mse = float(np.mean((a.astype(np.float64) - b.astype(np.float64)) ** 2))
    return 99.0 if mse < 1e-10 else 10 * np.log10(255.0**2 / mse)


def channel_shift(f: np.ndarray, o: np.ndarray, mask: np.ndarray | None = None) -> list[float]:
    if mask is not None and mask.any():
        return (f[mask].mean(0) - o[mask].mean(0)).round(3).tolist()
    return (f.reshape(-1, 3).mean(0) - o.reshape(-1, 3).mean(0)).round(3).tolist()


def _gray(x: np.ndarray) -> np.ndarray:
    import cv2

    return cv2.cvtColor(np.clip(x, 0, 255).astype(np.uint8), cv2.COLOR_BGR2GRAY).astype(np.float32)


def _lab(x: np.ndarray) -> np.ndarray:
    import cv2

    return cv2.cvtColor(np.clip(x, 0, 255).astype(np.float32) / 255.0, cv2.COLOR_BGR2Lab)


def skin_change(f: np.ndarray, o: np.ndarray, mask: np.ndarray) -> tuple[float, float]:
    """(L* rise, hue shift in degrees) of the render's skin against the original's."""
    lf, lo = _lab(f)[mask], _lab(o)[mask]
    dL = float(lf[:, 0].mean() - lo[:, 0].mean())
    hf = np.degrees(np.arctan2(lf[:, 2].mean(), lf[:, 1].mean()))
    ho = np.degrees(np.arctan2(lo[:, 2].mean(), lo[:, 1].mean()))
    return dL, float(abs((hf - ho + 180) % 360 - 180))


def delta_e(f: np.ndarray, expected: np.ndarray, mask: np.ndarray) -> float:
    """Mean CIE76 ΔE over ``mask``."""
    d = _lab(f)[mask] - _lab(expected)[mask]
    return float(np.sqrt((d**2).sum(1)).mean())


def highpass(x: np.ndarray, mask: np.ndarray) -> float:
    import cv2

    y = _gray(x)
    return float((y - cv2.GaussianBlur(y, (0, 0), 1.5))[mask].std())


def detail_ratio(f: np.ndarray, o: np.ndarray, mask: np.ndarray) -> float:
    return highpass(f, mask) / max(highpass(o, mask), 1e-6)


def hf_energy(x: np.ndarray, mask: np.ndarray) -> float:
    """Spectral energy above half Nyquist in the mask's bounding box (windowed FFT of luma)."""
    ys, xs = np.nonzero(mask)
    if len(ys) < 256:
        return 0.0
    y = _gray(x)[ys.min() : ys.max() + 1, xs.min() : xs.max() + 1]
    y = (y - y.mean()) * np.outer(np.hanning(y.shape[0]), np.hanning(y.shape[1]))
    p = np.abs(np.fft.fftshift(np.fft.fft2(y))) ** 2
    fy = np.fft.fftshift(np.fft.fftfreq(y.shape[0]))[:, None]
    fx = np.fft.fftshift(np.fft.fftfreq(y.shape[1]))[None, :]
    return float(p[np.hypot(fx, fy) > 0.25].sum())


def hf_ratio(f: np.ndarray, o: np.ndarray, mask: np.ndarray) -> float:
    return hf_energy(f, mask) / max(hf_energy(o, mask), 1e-6)


def halo(x: np.ndarray, edges: np.ndarray) -> float:
    """Ringing next to strong edges: mean |LoG| in a band 2-5 px from the edge (overshoot shows there)."""
    import cv2

    y = _gray(x)
    log = np.abs(cv2.Laplacian(cv2.GaussianBlur(y, (0, 0), 1.0), cv2.CV_32F))
    near = cv2.dilate(edges.astype(np.uint8), np.ones((11, 11), np.uint8)).astype(bool)
    core = cv2.dilate(edges.astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool)
    band = near & ~core
    return float(log[band].mean()) if band.any() else 0.0


def strong_edges(o: np.ndarray, mask: np.ndarray) -> np.ndarray:
    import cv2

    return cv2.Canny(_gray(o).astype(np.uint8), 80, 160).astype(bool) & mask


def blockiness(x: np.ndarray) -> float:
    d = np.abs(np.diff(_gray(x), axis=1))
    return float(d[:, 7::8].mean() / max(d.mean(), 1e-6))


def banding(x: np.ndarray, flat: np.ndarray) -> float:
    """False contours on smooth gradients: share of flat-area pixels whose luma step to the right is
    exactly one code value, among those that change at all (smooth = many 1-steps in a staircase)."""
    y = np.round(_gray(x)).astype(np.int16)
    d = np.abs(np.diff(y, axis=1))
    m = flat[:, 1:] & flat[:, :-1]
    ch = d[m] > 0
    return float((d[m] == 1).sum() / max(ch.sum(), 1)) if m.any() else 0.0


def flat_areas(o: np.ndarray, mask: np.ndarray) -> np.ndarray:
    import cv2

    y = _gray(o)
    var = cv2.blur(y * y, (15, 15)) - cv2.blur(y, (15, 15)) ** 2
    return (var < 4.0) & mask


def ssim(a: np.ndarray, b: np.ndarray, mask: np.ndarray) -> float:
    """Mean SSIM of luma over ``mask`` (Gaussian window, sigma 1.5)."""
    import cv2

    x, y = _gray(a).astype(np.float64), _gray(b).astype(np.float64)
    c1, c2 = (0.01 * 255) ** 2, (0.03 * 255) ** 2

    def g(z: np.ndarray) -> np.ndarray:
        return cv2.GaussianBlur(z, (0, 0), 1.5)

    mx, my = g(x), g(y)
    vx, vy, cxy = g(x * x) - mx * mx, g(y * y) - my * my, g(x * y) - mx * my
    s = ((2 * mx * my + c1) * (2 * cxy + c2)) / ((mx * mx + my * my + c1) * (vx + vy + c2))
    return float(s[mask].mean()) if mask.any() else 1.0


# ---- collecting -------------------------------------------------------------------------------------


@dataclass
class Collector:
    """Per-sample measurements in, checks out."""

    enforce: bool = False
    values: dict[str, list[float]] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def add(self, name: str, value: float | None) -> None:
        if value is not None and np.isfinite(value):
            self.values.setdefault(name, []).append(round(float(value), 4))

    def check(self, title: str, name: str, worst: str, unit: str = "", extra: str = "") -> Check:
        vals = self.values.get(name, [])
        limit, op, agreed = THRESHOLDS[name]
        if not vals:
            return Check(title, "WARN", f"not measured{extra}")
        w = (min if worst == "min" else max)(vals)
        ok = passes(name, w)
        status = "PASS" if ok else ("FAIL" if self.enforce else "WARN")
        tag = "" if agreed else " (threshold proposed)"
        note = (
            ""
            if ok or self.enforce
            else " — would FAIL (thresholds not enforced until confirmed on the approved references)"
        )
        return Check(title, status, f"worst {w:.3f}{unit} (limit {op} {limit:g}{unit}{tag}); "
                                    f"{len(vals)} sample(s), median {float(np.median(vals)):.3f}{unit}{extra}{note}")  # fmt: skip

    def summary(self) -> dict[str, Any]:
        return {
            k: {"min": min(v), "median": float(np.median(v)), "max": max(v), "n": len(v)}
            for k, v in self.values.items()
        }
