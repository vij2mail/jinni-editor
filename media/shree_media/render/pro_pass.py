# ruff: noqa: E501, N803, N806
"""Pro pass: colour grade + virtual cameras, frame-exact, on the Shimmer intermediate.

The per-frame maths (``measure``, ``build_luts``, ``ease`` and the grade/zoom in ``ProPass.apply``)
is the laptop's tools/pro/pro_pass.py unchanged. New here: the pass can run on any frame range
(``run(..., frames=FrameRange(a, b))``), decoding by frame number like the beauty runner, so a long
video can be split into parallel chunks that each stay well under the 1 h task limit. The grade is
measured once on the whole reading (``prepare``) and handed to every chunk, so chunks match.

* Frame n is at n / fps (decode order), so it can never drift against the audio.
* Grade only inside ``pro.grade.range`` (the reading); intro / welcome / DISCLAIMER / THANK YOU
  frames are copied untouched.
* Cameras: zoom about the eye point (sub-pixel affine warp, bicubic); push-ins ease across the shot.
"""

import bisect
import json
import math
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from shree_media.beauty.runner import _frames
from shree_media.ffmpeg import FFmpegError
from shree_media.probe import count_frames, probe
from shree_media.render.profile import Profile, encode_args
from shree_media.timebase import FrameRange


def measure(path: str | Path, t0: float, t1: float, W: int, H: int) -> tuple[np.ndarray, np.ndarray | None]:
    import cv2

    cap = cv2.VideoCapture(str(path))
    ms = []
    for t in np.linspace(t0 + 3, t1 - 3, 20):
        cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
        ok, f = cap.read()
        if ok:
            c = f[H // 8 : H * 7 // 8, W // 8 : W * 7 // 8].reshape(-1, 3).astype(np.float32) / 255
            mx, mn = c.max(axis=1), c.min(axis=1)
            neutral = (
                (mx - mn < 0.08) & (mx > 0.2) & (mx < 0.92)
            )  # grey-ish pixels only (not skin, not decor)
            ms.append(
                (
                    c.mean(axis=0),
                    c[neutral].mean(axis=0) if neutral.mean() > 0.02 else None,
                    float(neutral.mean()),
                )
            )
    cap.release()
    m = np.median(np.array([x[0] for x in ms]), axis=0)  # B, G, R (exposure)
    nz = [x[1] for x in ms if x[1] is not None]
    n = np.median(np.array(nz), axis=0) if len(nz) >= 5 else None  # neutral reference (white balance)
    return m, n


def luts_from(g: dict[str, Any], gains_bgr: list[float], gamma: float) -> np.ndarray:
    """The grade LUT from recorded white-balance gains and gamma (a render's sidecar ``grade``), so a
    window of the video can be graded exactly like the full render without measuring again."""
    p = g["params"]
    k = p["contrast"]
    x = np.arange(256) / 255.0
    luts = []
    for c in range(3):
        y = np.clip(x * gains_bgr[c], 0, 1) ** gamma
        y = y + (k - 1) * (y - 0.5) * np.sin(np.pi * y)
        if p.get("highlight_rolloff"):
            kn = 0.86
            y = np.where(y > kn, kn + (y - kn) * 0.8, y)
        luts.append(np.clip(y * 255 + 0.5, 0, 255).astype(np.uint8))
    return np.stack(luts, axis=1).reshape(256, 1, 3)


def build_luts(
    g: dict[str, Any], mn: tuple[np.ndarray, np.ndarray | None]
) -> tuple[np.ndarray, dict[str, Any]]:
    m, neu = mn
    p = g["params"]
    wb = p["white_balance"]
    ex = p["exposure"]
    gains = np.ones(3)
    wb_note = "no neutral reference found - white balance left as recorded"
    if wb.get("auto") and neu is not None:
        raw = neu.mean() / np.maximum(neu, 1e-3)  # make grey pixels grey (skin is never used)
        gains = 1 + np.clip((raw - 1) * wb["strength"], -wb["max_shift"], wb["max_shift"])
        wb_note = "from neutral (grey) pixels"
    gamma = 1.0
    luma = float(0.114 * m[0] + 0.587 * m[1] + 0.299 * m[2])
    if ex.get("auto") and abs(luma - ex["target_mean"]) > ex.get("deadband", 0.06) and 0.05 < luma < 0.95:
        tgt = ex["target_mean"] + math.copysign(ex.get("deadband", 0.06), luma - ex["target_mean"])
        gamma = math.log(tgt) / math.log(luma)
        gamma = float(np.clip(gamma, 1 - ex["max_gamma_change"], 1 + ex["max_gamma_change"]))
    k = p["contrast"]
    x = np.arange(256) / 255.0
    luts = []
    for c in range(3):
        y = np.clip(x * gains[c], 0, 1) ** gamma
        y = y + (k - 1) * (y - 0.5) * np.sin(np.pi * y)  # S-curve, black & white points fixed
        if p.get("highlight_rolloff"):
            kn = 0.86
            y = np.where(y > kn, kn + (y - kn) * 0.8, y)  # soft highlight shoulder (max 0.972)
        luts.append(np.clip(y * 255 + 0.5, 0, 255).astype(np.uint8))
    return np.stack(luts, axis=1).reshape(256, 1, 3), {
        "wb_gains_bgr": [round(float(v), 4) for v in gains],
        "gamma": round(gamma, 4),
        "measured_bgr": [round(float(v), 4) for v in m],
        "white_balance": wb_note,
        "mean_luma": round(luma, 3),
    }


def ease(u: float, kind: str) -> float:
    u = min(1.0, max(0.0, u))
    return 0.5 - 0.5 * math.cos(math.pi * u) if kind != "none" else 0.0


@dataclass
class ProPass:
    """Grade + camera for one video; ``apply(frame, n)`` is the laptop's per-frame step."""

    plan: dict[str, Any]
    W: int
    H: int
    fps: float
    lut: np.ndarray | None = None
    grade_info: dict[str, Any] = field(default_factory=dict)
    camera_frames: dict[str, int] = field(default_factory=dict)
    interpolation: str = "cubic"  # camera warp: "cubic" (laptop) or "lanczos" (sharper, less blocky)
    sharpen_after_zoom: bool = False  # True: the grade's sharpen runs on the final framing, not before it
    sharpen_amount: float | None = None  # overrides the plan's grade sharpen amount (profile.HQ_1080: 0.12)

    def __post_init__(self) -> None:
        pro = self.plan.get("pro") or {}
        cam = pro.get("camera", {})
        self.grd = pro.get("grade", {})
        self.shots = cam.get("shots", []) if cam.get("enabled") else []
        ax, ay = cam.get("anchor", {}).get("x", self.W / 2), cam.get("anchor", {}).get("y", self.H / 2)
        sx, sy = self.W / self.plan["width"], self.H / self.plan["height"]
        self.ax, self.ay = ax * sx, ay * sy
        self.sat = self.grd.get("params", {}).get("saturation", 1.0) if self.lut is not None else 1.0
        planned = self.grd.get("params", {}).get("sharpen", {}).get("amount", 0)
        amount = planned if self.sharpen_amount is None or not planned else self.sharpen_amount
        self.sharp = amount if self.lut is not None else 0
        self.starts = [s["start"] for s in self.shots]

    @property
    def active(self) -> bool:
        return bool(self.shots) or self.lut is not None

    def apply(self, f: np.ndarray, n: int) -> np.ndarray:
        import cv2

        t = n / self.fps
        grd, shots = self.grd, self.shots
        if self.lut is not None and grd["range"][0] <= t < grd["range"][1]:
            f = cv2.LUT(f, self.lut)
            if abs(self.sat - 1) > 1e-3:
                gr = cv2.cvtColor(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), cv2.COLOR_GRAY2BGR)
                f = cv2.addWeighted(f, self.sat, gr, 1 - self.sat, 0)
            if self.sharp > 0 and not self.sharpen_after_zoom:
                f = self._sharpen(f)
        i = bisect.bisect_right(self.starts, t) - 1
        if 0 <= i < len(shots) and t < shots[i]["end"]:
            s = shots[i]
            u = (t - s["start"]) / max(1e-6, s["end"] - s["start"])
            z = s["zoom_from"] + (s["zoom_to"] - s["zoom_from"]) * ease(u, s["ease"])
            if z > 1.0005:
                M = np.float32([[z, 0, self.ax * (1 - z)], [0, z, self.ay * (1 - z)]])
                flags = cv2.INTER_LANCZOS4 if self.interpolation == "lanczos" else cv2.INTER_CUBIC
                f = cv2.warpAffine(f, M, (self.W, self.H), flags=flags, borderMode=cv2.BORDER_REFLECT)
            self.camera_frames[s["camera"]] = self.camera_frames.get(s["camera"], 0) + 1
        if self.sharp > 0 and self.sharpen_after_zoom and grd["range"][0] <= t < grd["range"][1]:
            f = self._sharpen(f)
        return f

    def _sharpen(self, f: np.ndarray) -> np.ndarray:
        import cv2

        bl = cv2.GaussianBlur(f, (0, 0), 1.1)
        return cv2.addWeighted(f, 1 + self.sharp, bl, -self.sharp, 0)


def prepare(src: str | Path, plan: dict[str, Any], profile: Profile | None = None) -> ProPass:
    """Probe the intermediate and measure the grade once on the whole reading. ``profile``: its camera
    interpolation and sharpening (None: the laptop's)."""
    info = probe(src)
    W, H, fps = info.width, info.height, float(info.fps)
    grd = (plan.get("pro") or {}).get("grade", {})
    lut, ginfo = None, {}
    if grd.get("enabled"):
        g0, g1 = grd["range"]
        lut, ginfo = build_luts(grd, measure(src, g0, g1, W, H))
    if profile is None:
        return ProPass(plan, W, H, fps, lut, ginfo)
    return ProPass(plan, W, H, fps, lut, ginfo, interpolation=profile.interpolation,
                   sharpen_after_zoom=profile.sharpen_after_zoom, sharpen_amount=profile.sharpen_amount)  # fmt: skip


def run(
    src: str | Path,
    dst: str | Path,
    pp: ProPass,
    *,
    frames: FrameRange | None = None,
    crf: int = 12,
    x264_preset: str = "slow",
    pix_fmt: str = "yuv420p",
    frame_offset: int = 0,
    exact_color: bool = False,
) -> dict[str, Any]:
    """Write ``frames`` (default: all) of ``src`` through the pass to ``dst`` (never overwritten)."""
    dst = Path(dst)
    if dst.exists():
        raise FileExistsError(dst)
    total = count_frames(src)
    rng = frames or FrameRange(0, total)
    tmp = dst.with_name(dst.stem + ".part" + dst.suffix)
    tmp.unlink(missing_ok=True)
    enc_cmd = ["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{pp.W}x{pp.H}",
               "-r", f"{pp.fps}", "-i", "-", *encode_args(exact_color),
               "-c:v", "libx264", "-preset", x264_preset, "-crf", str(crf),
               "-pix_fmt", pix_fmt, "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
               str(tmp)]  # fmt: skip
    enc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)  # noqa: S603
    assert enc.stdin is not None
    n = 0
    try:
        for f in _frames(src, rng, pp.W, pp.H, exact_color):
            enc.stdin.write(np.ascontiguousarray(pp.apply(f, frame_offset + rng.start + n)).tobytes())
            n += 1
    finally:
        enc.stdin.close()
        err = enc.stderr.read().decode("utf-8", "replace") if enc.stderr else ""
        code = enc.wait()
    if code != 0:
        raise FFmpegError(enc_cmd, code, err)
    if n != len(rng) or (got := count_frames(tmp)) != n:
        raise RuntimeError(f"pro pass: expected {len(rng)} frames, decoded {n}, wrote {got}")
    os.replace(tmp, dst)
    rep = {
        "frames": n,
        "range": [rng.start, rng.end],
        "grade": pp.grade_info,
        "camera_frames": dict(pp.camera_frames),
        "anchor": [pp.ax, pp.ay],
    }
    dst.with_suffix(".json").write_text(json.dumps(rep, indent=1), encoding="utf-8")
    return rep
