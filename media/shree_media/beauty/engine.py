# ruff: noqa
# mypy: ignore-errors
"""Shimmer beauty engine: face tracking + full-frame looks + face effects.

Ported UNCHANGED from the laptop's tools/beauty/beauty_engine_v2.py (the approved Shimmer look);
only the model path is now passed in (shree-library) instead of being read next to the script.
Keep this file a faithful copy: tests compare it frame by frame with the original.
"""

import math

import cv2
import numpy as np

from shree_media.beauty.presets import EFFECTS, amt, hex2bgr

# ======================================================================
# Landmark regions (MediaPipe 478-point mesh)
# ======================================================================
R = dict(
    face_oval=[
        10,
        338,
        297,
        332,
        284,
        251,
        389,
        356,
        454,
        323,
        361,
        288,
        397,
        365,
        379,
        378,
        400,
        377,
        152,
        148,
        176,
        149,
        150,
        136,
        172,
        58,
        132,
        93,
        234,
        127,
        162,
        21,
        54,
        103,
        67,
        109,
    ],
    lips_out=[61, 146, 91, 181, 84, 17, 314, 405, 321, 375, 291, 409, 270, 269, 267, 0, 37, 39, 40, 185],
    lips_in=[78, 95, 88, 178, 87, 14, 317, 402, 318, 324, 308, 415, 310, 311, 312, 13, 82, 81, 80, 191],
    eye_r=[33, 7, 163, 144, 145, 153, 154, 155, 133, 173, 157, 158, 159, 160, 161, 246],
    eye_l=[263, 249, 390, 373, 374, 380, 381, 382, 362, 398, 384, 385, 386, 387, 388, 466],
    eye_r_upper=[33, 246, 161, 160, 159, 158, 157, 173, 133],
    eye_l_upper=[263, 466, 388, 387, 386, 385, 384, 398, 362],
    brow_r=[70, 63, 105, 66, 107, 55, 65, 52, 53, 46],
    brow_l=[300, 293, 334, 296, 336, 285, 295, 282, 283, 276],
    lid_pairs_r=([33, 160, 159, 158, 133], [46, 53, 52, 65, 55]),
    lid_pairs_l=([263, 387, 386, 385, 362], [276, 283, 282, 295, 285]),
    cheek_r=(50, 117),
    cheek_l=(280, 346),
    cheekbone_r=(116, 123),
    cheekbone_l=(345, 352),
    nose_bridge=[168, 6, 197, 195, 5],
    forehead=151,
    chin=(152, 199),
    lower_lip=(14, 17),
    iris_r=468,
    iris_l=473,
)


# ======================================================================
# Temporal filter
# ======================================================================
class OneEuro:
    def __init__(self, min_cutoff=1.0, beta=0.05, dcutoff=1.0, fps=30.0):
        self.mc, self.beta, self.dc, self.fps = min_cutoff, beta, dcutoff, fps
        self.x = None
        self.dx = None

    def _alpha(self, cut):
        tau = 1.0 / (2 * np.pi * cut)
        te = 1.0 / self.fps
        return 1.0 / (1.0 + tau / te)

    def __call__(self, x):
        if self.x is None:
            self.x = x.copy()
            self.dx = np.zeros_like(x)
            return x
        dx = (x - self.x) * self.fps
        ad = self._alpha(self.dc)
        self.dx = ad * dx + (1 - ad) * self.dx
        a = self._alpha(self.mc + self.beta * np.abs(self.dx))
        self.x = a * x + (1 - a) * self.x
        return self.x

    def reset(self):
        self.x = None


# ======================================================================
# Face tracking
# ======================================================================
class FaceTracker:
    """ROI-crop tracking: crops around the last face, upsamples, runs the
    landmarker, maps back, One-Euro smooths, holds through short dropouts and
    fades effects out when confidence stays low."""

    def __init__(self, fps, cfg, model_path):
        import mediapipe as mp
        from mediapipe.tasks import python as mpt
        from mediapipe.tasks.python import vision

        self.mp = mp
        conf = float(cfg.get("min_confidence", 0.4))
        delegate = mpt.BaseOptions.Delegate.CPU
        if cfg.get("gpu", False):
            try:
                delegate = mpt.BaseOptions.Delegate.GPU
            except Exception:
                pass
        opts = vision.FaceLandmarkerOptions(
            base_options=mpt.BaseOptions(model_asset_path=str(model_path), delegate=delegate),
            running_mode=vision.RunningMode.IMAGE,
            num_faces=1,
            output_facial_transformation_matrixes=True,
            min_face_detection_confidence=conf,
            min_face_presence_confidence=conf,
        )
        try:
            self.lm = vision.FaceLandmarker.create_from_options(opts)
        except Exception:
            opts.base_options.delegate = mpt.BaseOptions.Delegate.CPU  # CPU fallback
            self.lm = vision.FaceLandmarker.create_from_options(opts)
        s = max(0, min(100, cfg.get("smoothing", 70))) / 100.0
        self.filt = OneEuro(min_cutoff=3.0 - 2.6 * s, beta=0.4 - 0.3 * s, fps=fps)
        self.hold = int(cfg.get("hold_frames", 15))
        self.last = None
        self.missed = 0
        self.box = None
        self.presence = 0.0
        self.yaw = 0.0

    def _detect(self, img):
        r = self.lm.detect(
            self.mp.Image(image_format=self.mp.ImageFormat.SRGB, data=cv2.cvtColor(img, cv2.COLOR_BGR2RGB))
        )
        if not r.face_landmarks:
            return None, 0.0
        pts = np.array([[p.x, p.y] for p in r.face_landmarks[0]], np.float32)
        yaw = 0.0
        if r.facial_transformation_matrixes:
            m = np.array(r.facial_transformation_matrixes[0])
            yaw = math.degrees(math.atan2(-m[2, 0], math.hypot(m[2, 1], m[2, 2])))
        return pts, yaw

    def _crop_detect(self, frame, box, size=384):
        x0, y0, w = box
        pad = int(w)
        big = cv2.copyMakeBorder(frame, pad, pad, pad, pad, cv2.BORDER_REPLICATE)
        crop = big[int(y0) + pad : int(y0 + w) + pad, int(x0) + pad : int(x0 + w) + pad]
        if crop.size == 0:
            return None, 0.0
        pts, yaw = self._detect(cv2.resize(crop, (size, size), interpolation=cv2.INTER_CUBIC))
        if pts is None:
            return None, 0.0
        pts[:, 0] = x0 + pts[:, 0] * w
        pts[:, 1] = y0 + pts[:, 1] * w
        return pts, yaw

    def _full(self, frame):
        H, W = frame.shape[:2]
        sc = max(1.0, min(3.0, 1700.0 / max(H, W)))  # small faces in small frames
        img = (
            frame
            if sc == 1.0
            else cv2.resize(frame, (int(W * sc), int(H * sc)), interpolation=cv2.INTER_CUBIC)
        )
        pts, yaw = self._detect(img)
        if pts is None:
            return None, 0.0
        pts[:, 0] *= W
        pts[:, 1] *= H
        return pts, yaw

    def update(self, frame):
        pts = None
        if self.box is not None:
            pts, yaw = self._crop_detect(frame, self.box)
        if pts is None and (self.box is None or self.missed % 5 == 0):
            pts, yaw = self._full(frame)
        if pts is not None:
            self.missed = 0
            sm = self.filt(pts)
            self.last = sm
            self.yaw = yaw
            x0, y0 = sm[:, 0].min(), sm[:, 1].min()
            x1, y1 = sm[:, 0].max(), sm[:, 1].max()
            w = max(x1 - x0, y1 - y0) * 2.0
            self.box = ((x0 + x1) / 2 - w / 2, (y0 + y1) / 2 - w / 2, w)
            self.presence = min(1.0, self.presence + 0.25)
        else:
            self.missed += 1
            if self.missed > self.hold:
                self.presence = max(0.0, self.presence - 0.15)
                if self.presence == 0.0:
                    self.filt.reset()
                    self.box = None
        # reduce effects on strong head turns (profile view = less reliable mesh)
        turn = max(0.0, 1.0 - max(0.0, abs(self.yaw) - 30) / 25)
        return self.last, self.presence * turn


# ======================================================================
# Full-frame looks
# ======================================================================
def grade_lut(cfg):
    g = cfg.get("color_grade", {})
    a = amt(cfg, "color_grade")
    warmth = g.get("warmth", 50) / 100.0
    pink = g.get("pink", 50) / 100.0
    x = np.arange(256, dtype=np.float32) / 255.0
    mid = x * (1 - x) * 4
    r = x + a * (0.05 * warmth + 0.05 * pink) * mid
    gg = x + a * (-0.02 * pink + 0.01 * warmth) * mid
    b = x + a * (-0.05 * warmth + 0.03 * pink) * mid
    lift = a * 0.03 * (1 - x) ** 3
    lut = np.stack([np.clip(c + lift, 0, 1) * 255 for c in (b, gg, r)], 1).astype(np.uint8)
    lut[0] = 0
    return lut, 1.0 + a * 0.08


def soft_light(img, a):
    f = img.astype(np.float32) / 255.0
    l = f.mean(2, keepdims=True)
    hl = np.clip((l - 0.55) / 0.45, 0, 1) * f
    small = cv2.GaussianBlur(
        cv2.resize(hl, (img.shape[1] // 4, img.shape[0] // 4), interpolation=cv2.INTER_AREA), (0, 0), 4
    )
    bloom = cv2.resize(small, (img.shape[1], img.shape[0]))
    out = 1 - (1 - f) * (1 - bloom * 0.55 * a)
    out = out + 0.1 * a * out * (1 - out)
    out = np.where(img.max(2, keepdims=True) < 8, f, out)
    return np.clip(out * 255, 0, 255).astype(np.uint8)


def cinematic_grade(img, a):
    hsv0 = cv2.cvtColor(img, cv2.COLOR_BGR2HSV).astype(np.float32)
    h0, s0, v0 = hsv0[:, :, 0], hsv0[:, :, 1], hsv0[:, :, 2]
    hd = np.minimum(np.abs(h0 - 8), 180 - np.abs(h0 - 8))
    warm = np.clip(1 - (hd - 10) / 8, 0, 1) * np.clip((s0 - 30) / 40, 0, 1) * np.clip((v0 - 40) / 50, 0, 1)
    warm = cv2.GaussianBlur(warm, (0, 0), 2.0)[..., None]
    f = img.astype(np.float32) / 255.0
    f = f + 0.40 * a * (f * f * (3 - 2 * f) - f)
    l = (f[:, :, 0] * 0.114 + f[:, :, 1] * 0.587 + f[:, :, 2] * 0.299)[..., None]
    cool = a * (
        (1 - l) ** 2 * np.array([0.040, 0.020, -0.020], np.float32)
        + l**2 * np.array([-0.030, 0.010, 0.035], np.float32)
    )
    f = np.clip(f + cool * (1 - warm) + a * warm * np.array([-0.025, 0.004, 0.022], np.float32), 0, 1)
    hsv = cv2.cvtColor((f * 255).astype(np.uint8), cv2.COLOR_BGR2HSV).astype(np.float32)
    w2 = warm[:, :, 0]
    hsv[:, :, 1] = np.clip(hsv[:, :, 1] * (1 - 0.18 * a * (1 - w2)) * (1 + 0.06 * a * w2), 0, 255)
    f = cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2BGR).astype(np.float32) / 255.0
    f = f * (1 - 0.035 * a) + 0.035 * a
    f = np.where(img.max(2, keepdims=True) < 8, img.astype(np.float32) / 255.0, f)
    return np.clip(f * 255, 0, 255).astype(np.uint8)


def gb(img, ksize, sigma):
    """Gaussian blur; wide blurs are done on a downscaled copy (same look, much faster)."""
    if sigma < 3:
        return cv2.GaussianBlur(img, (0, 0), max(0.5, sigma))
    k = int(min(8, sigma / 1.5))
    h, w = img.shape[:2]
    sm = cv2.resize(img, (max(1, w // k), max(1, h // k)), interpolation=cv2.INTER_AREA)
    sm = cv2.GaussianBlur(sm, (0, 0), sigma / k)
    return cv2.resize(sm, (w, h), interpolation=cv2.INTER_LINEAR)


# ======================================================================
# Face effects
# ======================================================================
class BeautyEngine:
    S = 4  # face region is processed at 4x for clean masks on small faces

    def __init__(self, cfg):
        self.cfg = cfg
        self.lut, self.sat = grade_lut(cfg)
        self.t = 0
        self.mask_ema = None

    # ---------- full frame ----------
    def frame_looks(self, frame):
        out = frame
        if amt(self.cfg, "color_grade") > 0:
            out = np.dstack([cv2.LUT(out[:, :, i], self.lut[:, i]) for i in range(3)])
            if self.sat != 1.0:
                hsv = cv2.cvtColor(out, cv2.COLOR_BGR2HSV)
                hsv[:, :, 1] = cv2.convertScaleAbs(hsv[:, :, 1], alpha=self.sat)
                out = cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)
        a = amt(self.cfg, "cinematic")
        if a > 0:
            out = cinematic_grade(out, a)
        a = amt(self.cfg, "soft_light")
        if a > 0:
            out = soft_light(out, a)
        return out

    # ---------- masks ----------
    @staticmethod
    def _fill(m, P, idx, val=1.0):
        cv2.fillPoly(m, [np.round(P[idx]).astype(np.int32)], val, lineType=cv2.LINE_AA)

    def _blob(self, m, c, rx, ry, ang=0):
        cv2.ellipse(
            m, (int(c[0]), int(c[1])), (max(1, int(rx)), max(1, int(ry))), ang, 0, 360, 1.0, -1, cv2.LINE_AA
        )

    def masks(self, P, shape, fw):
        h, w = shape
        z = lambda: np.zeros((h, w), np.float32)
        blur = lambda m, r: gb(m, (0, 0), max(0.8, r * fw))
        M = {}
        oval = z()
        self._fill(oval, P, R["face_oval"])
        mouth = z()
        self._fill(mouth, P, R["lips_out"])
        lips = mouth.copy()
        self._fill(lips, P, R["lips_in"], 0.0)
        eyes = z()
        self._fill(eyes, P, R["eye_r"])
        self._fill(eyes, P, R["eye_l"])
        brows = z()
        self._fill(brows, P, R["brow_r"])
        self._fill(brows, P, R["brow_l"])
        excl = cv2.dilate(np.maximum(np.maximum(eyes, brows), mouth), None, iterations=max(1, int(fw * 0.02)))
        skin = np.clip(cv2.erode(oval, None, iterations=max(1, int(fw * 0.02))) - excl, 0, 1)
        M["oval"] = blur(oval, 0.05)
        M["skin"] = blur(skin, 0.03)
        M["lips"] = blur(lips, 0.008)
        M["eyes"] = blur(eyes, 0.006)
        M["brows"] = blur(brows, 0.01)
        # upper eyelids (eyeshadow zone): eye upper edge -> 55% towards brow
        lids = z()
        for key, upper in (("lid_pairs_r", "eye_r_upper"), ("lid_pairs_l", "eye_l_upper")):
            e_idx, b_idx = R[key]
            mid = P[e_idx] + 0.55 * (P[b_idx] - P[e_idx])
            poly = np.vstack([P[R[upper]], mid[::-1]])
            cv2.fillPoly(lids, [np.round(poly).astype(np.int32)], 1.0, lineType=cv2.LINE_AA)
        M["lids"] = blur(lids, 0.025) * (1 - M["eyes"])
        # eyeliner: thin line on upper lash line + small wing
        liner = z()
        th = max(1, int(fw * 0.012))
        for upper, outer, inner in (("eye_r_upper", 33, 133), ("eye_l_upper", 263, 362)):
            pts = P[R[upper]]
            cv2.polylines(liner, [np.round(pts).astype(np.int32)], False, 1.0, th, cv2.LINE_AA)
            d = P[outer] - P[inner]
            d = d / (np.linalg.norm(d) + 1e-6)
            wing = P[outer] + d * fw * 0.035 + np.array([0, -fw * 0.015])
            cv2.line(
                liner,
                tuple(np.round(P[outer]).astype(int)),
                tuple(np.round(wing).astype(int)),
                1.0,
                th,
                cv2.LINE_AA,
            )
        M["liner"] = blur(liner, 0.004)
        # blush
        bl = z()
        for c, cb in (R["cheek_r"], R["cheek_l"]):
            self._blob(bl, P[c] * 0.55 + P[cb] * 0.45, fw * 0.13, fw * 0.09)
        M["blush"] = blur(bl, 0.07) * M["oval"]
        # highlights: cheekbones, nose bridge, forehead centre, chin
        hl = z()
        for a_, b_ in (R["cheekbone_r"], R["cheekbone_l"]):
            c = P[a_] * 0.6 + P[b_] * 0.4
            self._blob(hl, c, fw * 0.09, fw * 0.035, -20 if a_ == 116 else 20)
        cv2.polylines(
            hl,
            [np.round(P[R["nose_bridge"]]).astype(np.int32)],
            False,
            1.0,
            max(1, int(fw * 0.035)),
            cv2.LINE_AA,
        )
        self._blob(hl, P[R["forehead"]] + np.array([0, fw * 0.03]), fw * 0.08, fw * 0.05)
        self._blob(hl, P[R["chin"][0]] * 0.5 + P[R["chin"][1]] * 0.5, fw * 0.05, fw * 0.03)
        M["highlights"] = blur(hl, 0.03) * M["skin"]
        # lower-lip gloss spot
        gl = z()
        c = P[R["lower_lip"][0]] * 0.45 + P[R["lower_lip"][1]] * 0.55
        self._blob(gl, c, fw * 0.07, fw * 0.018)
        M["gloss"] = blur(gl, 0.012) * M["lips"]
        # iris
        ir = z()
        if P.shape[0] > 473:
            rad = max(2, np.linalg.norm(P[469] - P[471]) / 2 * 1.05)
            for c in (R["iris_r"], R["iris_l"]):
                cv2.circle(ir, tuple(np.round(P[c]).astype(int)), int(rad), 1.0, -1, cv2.LINE_AA)
        M["iris"] = ir
        return M

    # ---------- main ----------
    def apply(self, frame, pts, conf):
        self.t += 1
        out = self.frame_looks(frame)
        if pts is None or conf <= 0.01:
            return out
        cfg = self.cfg
        H, W = frame.shape[:2]
        x0, y0 = pts[:, 0].min(), pts[:, 1].min()
        x1, y1 = pts[:, 0].max(), pts[:, 1].max()
        fw = x1 - x0
        m_ = fw * 0.35
        rx0, ry0 = int(max(0, x0 - m_)), int(max(0, y0 - m_))
        rx1, ry1 = int(min(W, x1 + m_)), int(min(H, y1 + m_))
        if rx1 - rx0 < 8 or ry1 - ry0 < 8:
            return out
        # big faces (1080p/4K close-ups) don't need upsampling
        S = float(np.clip(220.0 / max(fw, 1), 1.0, self.S))  # work so the face is ~220 px
        src = out[ry0:ry1, rx0:rx1]
        rh, rw = src.shape[:2]
        roi = (
            cv2.resize(src, (int(round(rw * S)), int(round(rh * S))), interpolation=cv2.INTER_CUBIC)
            if S > 1.01
            else src.copy()
        )
        if S <= 1.01:
            S = 1.0
        P = (pts - np.array([rx0, ry0], np.float32)) * S
        F = fw * S
        M = self.masks(P, roi.shape[:2], F)
        f = roi.astype(np.float32)
        base = f.copy()
        k = conf

        def mix(img, w):
            return img, np.clip(w, 0, 1)[..., None]

        # skin smoothing + texture preservation
        a = amt(cfg, "skin_smoothing") * k
        if a > 0:
            d = min(9, max(5, int(F * 0.03) | 1))
            sm = cv2.bilateralFilter(np.clip(f, 0, 255).astype(np.uint8), d, 30 + 40 * a, d * 0.8).astype(
                np.float32
            )
            tp = amt(cfg, "texture_preservation")
            fine = f - gb(f, (0, 0), max(1.0, F * 0.006))
            sm = sm + fine * (0.15 + 0.6 * tp)
            w = M["skin"][..., None] * a * 0.9
            f = f * (1 - w) + sm * w
        # skin-tone correction: even out blotchy redness toward the face mean
        a = amt(cfg, "skin_tone") * k
        if a > 0:
            lab = cv2.cvtColor(np.clip(f, 0, 255).astype(np.uint8), cv2.COLOR_BGR2LAB).astype(np.float32)
            sk = M["skin"] > 0.5
            if sk.sum() > 50:
                mean_ab = lab[:, :, 1:][sk].mean(0)
                low = gb(lab[:, :, 1:], (0, 0), F * 0.02)
                lab[:, :, 1:] = lab[:, :, 1:] + (mean_ab - low) * 0.5 * a * M["skin"][..., None]
                f = cv2.cvtColor(np.clip(lab, 0, 255).astype(np.uint8), cv2.COLOR_LAB2BGR).astype(np.float32)
        # face brightness
        a = amt(cfg, "face_brightness") * k
        if a > 0:
            w = M["oval"][..., None] * a
            f = f + w * (18 + 0.08 * f) * (1 - f / 300)
        # glow
        a = amt(cfg, "glow") * k
        if a > 0:
            bl = gb(f, (0, 0), F * 0.05)
            scr = 255 - (255 - f) * (255 - bl) / 255
            w = M["oval"][..., None] * a * 0.5
            f = f * (1 - w) + scr * w
        # highlights (cheekbones, nose bridge, forehead, chin)
        a = amt(cfg, "highlights") * k
        if a > 0:
            col = hex2bgr(cfg["highlights"].get("color", "#FFF1E6"))
            w = M["highlights"][..., None] * a * 0.45
            f = f + w * (col - f) * 0.6
        # blush
        a = amt(cfg, "blush") * k
        if a > 0:
            col = hex2bgr(cfg["blush"].get("color", "#E8939B"))
            tint = f * (col / 255.0) * 1.15
            w = M["blush"][..., None] * a * 0.6
            f = f * (1 - w) + tint * w
        # eyeshadow
        a = amt(cfg, "eyeshadow") * k
        if a > 0:
            col = hex2bgr(cfg["eyeshadow"].get("color", "#B07A6A"))
            tint = f * (col / 255.0) * 1.1
            w = M["lids"][..., None] * a * 0.65
            f = f * (1 - w) + tint * w
        # shimmer: soft, slowly drifting sparkle on lids + highlight zones
        a = amt(cfg, "shimmer") * k
        if a > 0:
            h_, w_ = f.shape[:2]
            rng = np.random.default_rng(1234)
            if not hasattr(self, "_noise") or self._noise.shape != (h_, w_):
                n = rng.random((max(2, h_ // 3), max(2, w_ // 3))).astype(np.float32)
                self._noise = cv2.resize(n, (w_, h_), interpolation=cv2.INTER_CUBIC)
            ph = self.t * 0.08
            sp = np.clip((self._noise - 0.80 + 0.05 * math.sin(ph)) * 6, 0, 1)
            sp = gb(sp, (0, 0), max(0.8, F * 0.003))
            zone = np.clip(M["lids"] * 1.0 + M["highlights"] * 0.6, 0, 1)
            col = hex2bgr(cfg["shimmer"].get("color", "#FFE7C7"))
            w = (sp * zone)[..., None] * a * 0.55
            f = f + w * (col - f) * 0.7
            f = f + (zone * a * 6)[..., None]  # subtle satin sheen
        # lipstick (protect teeth/tongue/hands by lip-colour gating)
        a = amt(cfg, "lipstick") * k
        if a > 0:
            col = hex2bgr(cfg["lipstick"].get("color", "#C76B7E"))
            lab = cv2.cvtColor(np.clip(f, 0, 255).astype(np.uint8), cv2.COLOR_BGR2LAB).astype(np.float32)
            tl = cv2.cvtColor(col.reshape(1, 1, 3).astype(np.uint8), cv2.COLOR_BGR2LAB).astype(np.float32)[
                0, 0
            ]
            redness = gb(np.clip((lab[:, :, 1] - 135) / 20, 0, 1), (0, 0), 2)
            lm = M["lips"] * (0.35 + 0.65 * redness)
            new = lab.copy()
            new[:, :, 1:] = lab[:, :, 1:] + (tl[1:] - lab[:, :, 1:]) * 0.85
            new[:, :, 0] = lab[:, :, 0] + (tl[0] - lab[:, :, 0]) * 0.25
            nb = cv2.cvtColor(np.clip(new, 0, 255).astype(np.uint8), cv2.COLOR_LAB2BGR).astype(np.float32)
            w = lm[..., None] * a
            f = f * (1 - w) + nb * w
        # lip gloss
        a = amt(cfg, "lip_gloss") * k
        if a > 0:
            lum = f.mean(2)
            spec = np.clip(
                (lum - np.percentile(lum[M["lips"] > 0.5], 60) if (M["lips"] > 0.5).any() else lum) / 40, 0, 1
            )
            w = (M["lips"] * spec * 0.6 + M["gloss"])[..., None] * a * 0.5
            f = f + w * (255 - f) * 0.5
        # eyeliner
        a = amt(cfg, "eyeliner") * k
        if a > 0:
            col = hex2bgr(cfg["eyeliner"].get("color", "#1A1010"))
            w = M["liner"][..., None] * a * 0.8
            f = f * (1 - w) + col * w
        # eyes: brighten whites, define iris & lashes
        a = amt(cfg, "eyes") * k
        if a > 0:
            whites = np.clip(M["eyes"] - M["iris"], 0, 1)
            f = f + (whites * a * 14)[..., None]
            sharp = f + (f - gb(f, (0, 0), max(1.0, F * 0.008))) * 1.2
            w = gb(M["eyes"], (0, 0), F * 0.01)[..., None] * a
            f = f * (1 - w) + sharp * w
        # eyebrows
        a = amt(cfg, "eyebrows") * k
        if a > 0:
            dark = f * (1 - 0.22 * a)
            dark = dark + (dark - gb(dark, (0, 0), max(1.0, F * 0.008))) * 0.8
            w = M["brows"][..., None] * a
            f = f * (1 - w) + dark * w

        f = np.clip(f, 0, 255)
        reg = np.maximum(np.clip(M["oval"] * 1.4, 0, 1), M["blush"])
        reg = gb(reg, (0, 0), F * 0.03)[..., None]
        res = (base * (1 - reg) + f * reg).astype(np.uint8)
        small = cv2.resize(res, (rw, rh), interpolation=cv2.INTER_AREA) if S > 1 else res
        out = out.copy()
        out[ry0:ry1, rx0:rx1] = small
        return out
